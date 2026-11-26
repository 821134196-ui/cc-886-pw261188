"""本地磁盘后端。

磁盘布局（root 下）：

    uploads/<upload_id>/meta.json         上传元数据与状态机
    uploads/<upload_id>/parts/N.part      分段暂存（重传覆盖，提交/中止后删除）
    uploads/<upload_id>.lock              每上传一把 flock（与目录生命周期解耦）
    objects/ab/<full sha256>              内容寻址、不可变的对象数据
    manifests/<key 转义>.json             对象清单：固定每段摘要
    sweep-events.jsonl                    后台清理审计日志

提交状态机： OPEN -> COMMITTING -> COMMITTED。
清理线程只处理 OPEN 且超时的上传；COMMITTING/COMMITTED 一律保留，
且删除前用非阻塞 flock 再确认一次，提交进行中的上传绝不会被误删。
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

# 上传状态
OPEN = "OPEN"
COMMITTING = "COMMITTING"
COMMITTED = "COMMITTED"
ABORTED = "ABORTED"

MAX_PART_NUMBER = 10000
_DIGEST_RE = re.compile(r"^sha256=:([0-9a-f]{64}):$")
_KEY_SAFE_RE = re.compile(r"^[A-Za-z0-9._/-]{1,512}$")
_SWEEP_EVENTS_MAX = 1000


class StorageError(Exception):
    """存储层错误基类，message 可直接返回给客户端。"""

    http_status = 400


class NotFound(StorageError):
    http_status = 404


class Conflict(StorageError):
    http_status = 409


class BadDigest(StorageError):
    http_status = 422


class BadUploadState(Conflict):
    """上传当前状态不允许该操作。"""


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
def now_ts() -> float:
    return time.time()


def validate_key(key: str) -> str:
    if not key or not _KEY_SAFE_RE.match(key) or "//" in key or ".." in key.split("/"):
        raise StorageError("对象 key 非法：仅允许字母数字、点、下划线、短横与单斜杠，最长 512")
    return key


def parse_digest_header(header: str | None) -> str | None:
    """解析 RFC 9530 风格 Content-Digest: sha256=:<hex>:，返回 hex 或 None。"""
    if not header:
        return None
    match = _DIGEST_RE.match(header.strip())
    if not match:
        raise StorageError("Content-Digest 头格式应为 sha256=:<64位十六进制>:")
    return match.group(1)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def _atomic_write_json(path: Path, payload: dict) -> None:
    _atomic_write_bytes(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def _read_json(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _stream_to_temp(dest_dir: Path, reader: BinaryIO) -> tuple[Path, int, str]:
    """流式读取 reader 到临时文件，返回 (临时路径, 字节数, sha256 hex)。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".part-", dir=dest_dir)
    hasher = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = reader.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        return Path(tmp), size, hasher.hexdigest()
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _escape_key(key: str) -> str:
    # 仅保留安全字符，其余做百分号转义，保证可直接映射成文件名
    return "".join(ch if re.match(r"[A-Za-z0-9._-]", ch) else f"%{ord(ch):02X}" for ch in key)


# --------------------------------------------------------------------------- #
# 每上传互斥锁（flock，跨线程/跨进程）
# --------------------------------------------------------------------------- #
class UploadLock:
    def __init__(self, lock_path: Path, *, blocking: bool = True):
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(lock_path, "a+b")
        self._locked = False
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(self._fh.fileno(), flags)
            self._locked = True
        except BlockingIOError:
            self._fh.close()
            raise

    def release(self) -> None:
        if self._locked:
            with contextlib.suppress(OSError):
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._locked = False
        self._fh.close()

    def __enter__(self) -> "UploadLock":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


# --------------------------------------------------------------------------- #
# 主存储
# --------------------------------------------------------------------------- #
@dataclass
class UploadInfo:
    upload_id: str
    key: str
    state: str
    created_at: float
    updated_at: float
    parts: list[dict]
    commit: dict | None


class LocalObjectStore:
    def __init__(self, root: Path, upload_ttl_seconds: float):
        self.root = Path(root)
        self.uploads_dir = self.root / "uploads"
        self.objects_dir = self.root / "objects"
        self.manifests_dir = self.root / "manifests"
        self.sweep_log = self.root / "sweep-events.jsonl"
        self.upload_ttl_seconds = upload_ttl_seconds
        for d in (self.uploads_dir, self.objects_dir, self.manifests_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._recent_sweeps: deque[dict] = deque(maxlen=_SWEEP_EVENTS_MAX)
        self._load_sweep_history()

    # ----- 路径 ----------------------------------------------------------- #
    def _upload_dir(self, upload_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", upload_id):
            raise StorageError("upload_id 非法")
        return self.uploads_dir / upload_id

    def _meta_path(self, upload_id: str) -> Path:
        return self._upload_dir(upload_id) / "meta.json"

    def _parts_dir(self, upload_id: str) -> Path:
        return self._upload_dir(upload_id) / "parts"

    def _lock_path(self, upload_id: str) -> Path:
        # 锁文件放在目录外：删除暂存目录后仍可被新操作安全重建
        return self.uploads_dir / f"{upload_id}.lock"

    def _manifest_path(self, key: str) -> Path:
        return self.manifests_dir / f"{_escape_key(key)}.json"

    def lock_upload(self, upload_id: str, *, blocking: bool = True) -> UploadLock:
        return UploadLock(self._lock_path(upload_id), blocking=blocking)

    # ----- 元数据 --------------------------------------------------------- #
    def _load_meta(self, upload_id: str) -> dict:
        path = self._meta_path(upload_id)
        if not path.exists():
            raise NotFound(f"上传 {upload_id} 不存在或已被清理")
        return _read_json(path)

    def _save_meta(self, upload_id: str, meta: dict) -> None:
        _atomic_write_json(self._meta_path(upload_id), meta)

    def get_upload(self, upload_id: str) -> UploadInfo:
        meta = self._load_meta(upload_id)
        return UploadInfo(
            upload_id=meta["upload_id"],
            key=meta["key"],
            state=meta["state"],
            created_at=meta["created_at"],
            updated_at=meta["updated_at"],
            parts=list(meta.get("parts", {}).values()),
            commit=meta.get("commit"),
        )

    # ----- 上传生命周期 --------------------------------------------------- #
    def create_upload(self, key: str) -> dict:
        validate_key(key)
        upload_id = uuid.uuid4().hex
        ts = now_ts()
        meta = {
            "upload_id": upload_id,
            "key": key,
            "state": OPEN,
            "created_at": ts,
            "updated_at": ts,
            "expires_at": ts + self.upload_ttl_seconds,
            "parts": {},
            "commit": None,
        }
        self._parts_dir(upload_id).mkdir(parents=True, exist_ok=True)
        self._save_meta(upload_id, meta)
        return meta

    def abort_upload(self, upload_id: str) -> dict:
        with self.lock_upload(upload_id):
            meta = self._load_meta(upload_id)
            if meta["state"] == COMMITTED:
                raise BadUploadState("上传已提交，不能中止")
            meta["state"] = ABORTED
            meta["updated_at"] = now_ts()
            self._save_meta(upload_id, meta)
            # 仅删分段数据，meta 保留为 ABORTED 记录（过期后由清理线程回收）
            self._remove_parts(upload_id, reason="aborted")
            return meta

    # ----- 分段 ----------------------------------------------------------- #
    def put_part(
        self,
        upload_id: str,
        part_number: int,
        reader: BinaryIO,
        expected_digest: str | None,
    ) -> dict:
        if not (1 <= part_number <= MAX_PART_NUMBER):
            raise StorageError(f"part_number 必须在 1..{MAX_PART_NUMBER} 之间")
        with self.lock_upload(upload_id):
            meta = self._load_meta(upload_id)
            if meta["state"] != OPEN:
                raise BadUploadState(f"上传处于 {meta['state']} 状态，不能写入分段")

            parts_dir = self._parts_dir(upload_id)
            tmp_path, size, actual_digest = _stream_to_temp(parts_dir, reader)
            if expected_digest is not None and expected_digest != actual_digest:
                tmp_path.unlink(missing_ok=True)
                raise BadDigest(
                    f"分段 {part_number} 摘要不匹配：期望 {expected_digest}，实际 {actual_digest}"
                )

            part_path = parts_dir / f"{part_number}.part"
            os.replace(tmp_path, part_path)

            previous = meta["parts"].get(str(part_number))
            ts = now_ts()
            meta["parts"][str(part_number)] = {
                "part_number": part_number,
                "size": size,
                "digest": actual_digest,
                "etag": actual_digest[:16],
                "updated_at": ts,
                "retransmitted": bool(previous),
            }
            # 每收到一个分段（含重传）即刷新存活时间
            meta["updated_at"] = ts
            meta["expires_at"] = ts + self.upload_ttl_seconds
            self._save_meta(upload_id, meta)
            return {
                "part_number": part_number,
                "size": size,
                "digest": actual_digest,
                "etag": actual_digest[:16],
                "retransmitted": bool(previous),
            }

    def list_parts(self, upload_id: str) -> list[dict]:
        meta = self._load_meta(upload_id)
        return sorted(meta.get("parts", {}).values(), key=lambda p: p["part_number"])

    # ----- 提交 ----------------------------------------------------------- #
    def commit(
        self,
        upload_id: str,
        client_parts: list[dict],
        *,
        hold_seconds: float = 0.0,
    ) -> dict:
        """最终提交：固定每段摘要，组装内容寻址对象，写清单。

        幂等：对已 COMMITTED 的上传重复提交时，校验请求体与首次提交一致后
        原样返回首次结果（replay=True），用于提交响应丢失后的重试识别。
        """
        with self.lock_upload(upload_id):
            meta = self._load_meta(upload_id)
            state = meta["state"]

            if state == COMMITTED:
                return self._replay_or_conflict(meta, client_parts)
            if state != OPEN:
                raise BadUploadState(f"上传处于 {state} 状态，不能提交")
            if not client_parts:
                raise StorageError("提交必须至少包含一个分段")

            requested: dict[int, str] = {}
            for item in client_parts:
                try:
                    number = int(item["part_number"])
                    digest = str(item["digest"]).strip().lower()
                except (KeyError, TypeError, ValueError) as exc:
                    raise StorageError("parts 数组每项需要 part_number 与 digest 字段") from exc
                if not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise StorageError(f"分段 {number} 的 digest 必须为 sha256 hex")
                if number in requested:
                    raise StorageError(f"分段 {number} 在提交中重复")
                requested[number] = digest

            stored = meta.get("parts", {})
            missing = sorted(n for n in requested if str(n) not in stored)
            if missing:
                raise StorageError(f"以下分段尚未上传: {missing}")
            mismatched = sorted(
                n for n, digest in requested.items() if stored[str(n)]["digest"] != digest
            )
            if mismatched:
                raise BadDigest(f"以下分段的提交摘要与服务端复核摘要不一致: {mismatched}")

            # 进入 COMMITTING：清理线程看到该状态会跳过，分段受到保护
            meta["state"] = COMMITTING
            meta["updated_at"] = now_ts()
            self._save_meta(upload_id, meta)

            # 测试/演示钩子：模拟组装耗时，验证清理期间 COMMITTING 分段不被误删
            if hold_seconds > 0:
                time.sleep(hold_seconds)

            try:
                object_digest, total_size, pinned_parts = self._assemble(upload_id, requested, stored)
                manifest = {
                    "key": meta["key"],
                    "upload_id": upload_id,
                    "object_digest": object_digest,
                    "size": total_size,
                    "part_count": len(pinned_parts),
                    "parts": pinned_parts,
                    "created_at": now_ts(),
                }
                _atomic_write_json(self._manifest_path(meta["key"]), manifest)
            except BaseException:
                # 组装失败回滚到 OPEN，客户端修正后可重新提交
                with contextlib.suppress(Exception):
                    meta["state"] = OPEN
                    self._save_meta(upload_id, meta)
                raise

            meta["state"] = COMMITTED
            meta["updated_at"] = now_ts()
            meta["commit"] = {
                "key": meta["key"],
                "object_digest": object_digest,
                "size": total_size,
                "manifest": manifest,
            }
            self._save_meta(upload_id, meta)

            # 对象与清单已持久化，暂存分段不再被任何对象引用，立即删除；
            # meta.json 保留（COMMITTED 记录），保证提交响应丢失后重试仍可幂等识别
            self._remove_parts(upload_id, reason="committed")
            return {"replay": False, **meta["commit"]}

    def _replay_or_conflict(self, meta: dict, client_parts: list[dict]) -> dict:
        committed_parts = meta["commit"]["manifest"]["parts"]
        same = (
            len(client_parts) == len(committed_parts)
            and [int(p["part_number"]) for p in client_parts]
            == [p["part_number"] for p in committed_parts]
            and [str(p["digest"]).strip().lower() for p in client_parts]
            == [p["digest"] for p in committed_parts]
        )
        if not same:
            raise Conflict("该上传已用不同的分段集合提交，不能更改")
        return {"replay": True, **meta["commit"]}

    def _assemble(
        self, upload_id: str, requested: dict[int, str], stored: dict
    ) -> tuple[str, int, list[dict]]:
        parts_dir = self._parts_dir(upload_id)
        fd, tmp = tempfile.mkstemp(prefix=".assemble-", dir=self.objects_dir)
        hasher = hashlib.sha256()
        total = 0
        pinned: list[dict] = []
        try:
            with os.fdopen(fd, "wb") as out:
                for number in sorted(requested):
                    part_path = parts_dir / f"{number}.part"
                    part_meta = stored[str(number)]
                    # 组装时再次复核磁盘上的实际分段，固定下来的摘要一定可信
                    actual = _sha256_file(part_path)
                    if actual != requested[number] or actual != part_meta["digest"]:
                        raise BadDigest(f"分段 {number} 组装时复核失败")
                    with open(part_path, "rb") as src:
                        for chunk in iter(lambda: src.read(1024 * 1024), b""):
                            hasher.update(chunk)
                            total += len(chunk)
                            out.write(chunk)
                    pinned.append(
                        {
                            "part_number": number,
                            "size": part_meta["size"],
                            "digest": actual,
                        }
                    )
                out.flush()
                os.fsync(out.fileno())
            object_digest = hasher.hexdigest()
            object_path = self._object_path(object_digest)
            if object_path.exists():
                # 内容寻址：相同对象已存在，丢弃临时副本即可
                os.unlink(tmp)
            else:
                object_path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp, object_path)
            return object_digest, total, pinned
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise

    def _object_path(self, digest: str) -> Path:
        return self.objects_dir / digest[:2] / digest

    # ----- 对象读取 ------------------------------------------------------- #
    def get_object(self, key: str) -> tuple[Path, dict]:
        validate_key(key)
        manifest_path = self._manifest_path(key)
        if not manifest_path.exists():
            raise NotFound(f"对象 {key} 不存在")
        manifest = _read_json(manifest_path)
        object_path = self._object_path(manifest["object_digest"])
        if not object_path.exists():
            raise NotFound(f"对象 {key} 的数据缺失，请联系管理员")
        return object_path, manifest

    def list_objects(self) -> list[dict]:
        result = []
        for path in sorted(self.manifests_dir.glob("*.json")):
            manifest = _read_json(path)
            result.append(
                {
                    "key": manifest["key"],
                    "size": manifest["size"],
                    "object_digest": manifest["object_digest"],
                    "part_count": manifest["part_count"],
                    "created_at": manifest["created_at"],
                }
            )
        return result

    # ----- 清理 ----------------------------------------------------------- #
    def _remove_parts(self, upload_id: str, *, reason: str) -> None:
        parts_dir = self._parts_dir(upload_id)
        if parts_dir.exists():
            shutil.rmtree(parts_dir)
        self._record_sweep(
            {
                "ts": now_ts(),
                "upload_id": upload_id,
                "reason": reason,
                "action": "parts_removed",
            }
        )

    def sweep_expired(self) -> list[dict]:
        """扫描并清理超时上传。返回本次清理事件列表。

        保护规则：
        1. 只回收状态为 OPEN / ABORTED 且 expires_at 已过的上传记录；
           COMMITTING（提交中）与 COMMITTED（幂等重放依赖其 meta）一律跳过，
           因此正被提交引用的分段绝不会被误删。
        2. 删除前尝试非阻塞加锁；拿不到锁说明提交/写段正在进行，跳过。
        3. 拿到锁后重新读取 meta 二次确认状态与过期时间，防止竞态。
        """
        events: list[dict] = []
        for entry in sorted(self.uploads_dir.iterdir()):
            if not entry.is_dir():
                continue
            upload_id = entry.name
            meta_path = entry / "meta.json"
            if not meta_path.exists():
                continue
            try:
                meta = _read_json(meta_path)
            except (OSError, json.JSONDecodeError):
                continue

            if meta.get("state") not in (OPEN, ABORTED):
                # COMMITTING / COMMITTED：提交引用或幂等记录，绝不能删
                continue
            if float(meta.get("expires_at", 0)) > now_ts():
                continue

            try:
                with self.lock_upload(upload_id, blocking=False):
                    recheck = _read_json(meta_path)
                    if recheck.get("state") not in (OPEN, ABORTED):
                        continue
                    if float(recheck.get("expires_at", 0)) > now_ts():
                        continue
                    shutil.rmtree(entry)
                    # 已在锁内且确认无其他持有者，锁文件可一并回收
                    with contextlib.suppress(FileNotFoundError):
                        self._lock_path(upload_id).unlink()
                    event = {
                        "ts": now_ts(),
                        "upload_id": upload_id,
                        "key": recheck.get("key"),
                        "state": recheck.get("state"),
                        "reason": "ttl_expired",
                        "action": "upload_removed",
                        "expires_at": recheck.get("expires_at"),
                    }
                    events.append(event)
                    self._record_sweep(event)
            except BlockingIOError:
                # 提交正在进行（持锁），本轮跳过
                continue
        return events

    def list_uploads(self) -> list[dict]:
        out = []
        for entry in sorted(self.uploads_dir.iterdir()):
            if not entry.is_dir():
                continue
            meta_path = entry / "meta.json"
            if meta_path.exists():
                with contextlib.suppress(OSError, json.JSONDecodeError):
                    meta = _read_json(meta_path)
                    out.append(
                        {
                            "upload_id": meta["upload_id"],
                            "key": meta["key"],
                            "state": meta["state"],
                            "created_at": meta["created_at"],
                            "updated_at": meta["updated_at"],
                            "expires_at": meta.get("expires_at"),
                            "part_count": len(meta.get("parts", {})),
                        }
                    )
        return out

    # ----- 清理审计 ------------------------------------------------------- #
    def _record_sweep(self, event: dict) -> None:
        self._recent_sweeps.append(event)
        with open(self.sweep_log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    def _load_sweep_history(self) -> None:
        if not self.sweep_log.exists():
            return
        with contextlib.suppress(OSError):
            with open(self.sweep_log, "r", encoding="utf-8") as fh:
                lines = fh.readlines()[-_SWEEP_EVENTS_MAX:]
            for line in lines:
                with contextlib.suppress(json.JSONDecodeError):
                    self._recent_sweeps.append(json.loads(line))

    def recent_sweeps(self) -> list[dict]:
        return list(self._recent_sweeps)
