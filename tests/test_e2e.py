#!/usr/bin/env python3
"""端到端测试：真实 HTTP 服务 + 真实磁盘后端，仅用标准库。

运行：python3 tests/test_e2e.py
覆盖：
  1. 多段上传（含 Content-Digest 校验）与损坏分段拒绝、分段重传覆盖
  2. 提交固定每段摘要（错摘要 422、缺段 400、重复提交幂等重放、冲突重放 409）
  3. 下载对象并核对整体 sha256、清单中的每段摘要
  4. 超时清理：过期 OPEN/ABORTED 被回收；TTL 内、COMMITTING、COMMITTED 受保护
  5. 后台 sweeper 线程自动清理
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Config  # noqa: E402
from app.server import build_server  # noqa: E402


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Client:
    def __init__(self, host: str, port: int):
        self.host, self.port = host, port

    def request(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        payload = json.loads(raw.decode()) if raw else None
        return resp.status, payload

    def json(self, method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        return self.request(method, path, data, headers)

    def put_part(self, upload_id: str, n: int, data: bytes, digest: str | None):
        headers = {"Content-Length": str(len(data))}
        if digest is not None:
            headers["Content-Digest"] = f"sha256=:{digest}:"
        return self.request("PUT", f"/api/uploads/{upload_id}/parts/{n}", data, headers)

    def commit(self, upload_id: str, parts, hold: float | None = None):
        headers = {"Content-Type": "application/json"}
        if hold is not None:
            headers["X-Test-Hold-Seconds"] = str(hold)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=15)
        conn.request(
            "POST", f"/api/uploads/{upload_id}/commit",
            body=json.dumps({"parts": parts}).encode(), headers=headers,
        )
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode())
        conn.close()
        return resp.status, payload

    def download(self, key: str):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        conn.request("GET", f"/download/{key}")
        resp = conn.getresponse()
        data = resp.read()
        digest_header = resp.getheader("Content-Digest")
        conn.close()
        return resp.status, data, digest_header


class MultipartE2E(unittest.TestCase):
    TTL = 2.0
    SWEEP_INTERVAL = 0.5

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="objstore-e2e-"))
        cfg = Config(
            host="127.0.0.1", port=0, root=cls.tmp,
            upload_ttl_seconds=cls.TTL, sweep_interval_seconds=cls.SWEEP_INTERVAL,
        )
        cls.httpd, cls.store, cls.sweeper = build_server(cfg)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.httpd.server_address[1]
        cls.client = Client("127.0.0.1", cls.port)
        cls.sweeper.start()

    @classmethod
    def tearDownClass(cls):
        cls.sweeper.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # 每个用例独立 key，避免相互干扰
        self.key = f"test/{self.id().split('.')[-1]}/obj.bin"

    # ------------------------------------------------------------ helpers
    def create_upload(self, key=None):
        status, payload = self.client.json("POST", "/api/uploads", {"key": key or self.key})
        self.assertEqual(status, 201, payload)
        return payload["upload_id"]

    def upload_parts(self, upload_id, chunks):
        pinned = []
        for i, chunk in enumerate(chunks, start=1):
            digest = sha256_hex(chunk)
            status, payload = self.client.put_part(upload_id, i, chunk, digest)
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["digest"], digest)
            pinned.append({"part_number": i, "digest": digest})
        return pinned

    # ------------------------------------------------------------ 1. 分段
    def test_01_part_digest_check_and_retransmit(self):
        uid = self.create_upload()
        chunk = b"hello multipart " * 100

        # 错误摘要必须被拒绝（422），且不会留下分段
        bad = "0" * 64
        status, payload = self.client.put_part(uid, 1, chunk, bad)
        self.assertEqual(status, 422, payload)
        status, payload = self.client.json("GET", f"/api/uploads/{uid}/parts")
        self.assertEqual(status, 200)
        self.assertEqual(payload["parts"], [])

        # 不带摘要头也能上传，服务端自行复核并返回摘要
        status, payload = self.client.put_part(uid, 1, chunk, None)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["digest"], sha256_hex(chunk))
        self.assertFalse(payload["retransmitted"])

        # 重传同一段：覆盖成功并标记 retransmitted，摘要一致
        status, payload = self.client.put_part(uid, 1, chunk, sha256_hex(chunk))
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["retransmitted"])
        self.assertEqual(payload["digest"], sha256_hex(chunk))

        # 重传不同内容：新摘要生效，提交时以最新分段为准
        changed = chunk + b"-changed"
        status, payload = self.client.put_part(uid, 1, changed, sha256_hex(changed))
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["retransmitted"])

        pinned = [{"part_number": 1, "digest": sha256_hex(changed)}]
        status, payload = self.client.commit(uid, pinned)
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["replay"])
        self.assertEqual(payload["object_digest"], sha256_hex(changed))

    def test_02_bad_part_number_and_key(self):
        status, payload = self.client.json("POST", "/api/uploads", {"key": "../escape.bin"})
        self.assertEqual(status, 400, payload)

        uid = self.create_upload()
        status, payload = self.client.put_part(uid, 0, b"x", None)
        self.assertEqual(status, 400, payload)
        status, payload = self.client.put_part(uid, 10001, b"x", None)
        self.assertEqual(status, 400, payload)

        # 格式错误的 digest 头
        status, payload = self.client.put_part(uid, 1, b"x", "not-a-digest")
        self.assertEqual(status, 400, payload)

    # ------------------------------------------------------------ 2. 提交
    def test_03_commit_pins_digests_and_idempotent_replay(self):
        uid = self.create_upload()
        chunks = [os.urandom(2000), os.urandom(999), os.urandom(7)]
        pinned = self.upload_parts(uid, chunks)
        whole = b"".join(chunks)

        # 引用从未上传的段号 -> 400
        ghost = [{"part_number": 99, "digest": sha256_hex(b"ghost")}]
        status, payload = self.client.commit(uid, ghost)
        self.assertEqual(status, 400, payload)

        # 允许只提交已上传分段的子集（S3 语义），但这里先继续完整提交流程
        # 篡改某段摘要 -> 422
        tampered = [dict(p) for p in pinned]
        tampered[1]["digest"] = "f" * 64
        status, payload = self.client.commit(uid, tampered)
        self.assertEqual(status, 422, payload)

        # 正确提交
        status, first = self.client.commit(uid, pinned)
        self.assertEqual(status, 200, first)
        self.assertFalse(first["replay"])
        self.assertEqual(first["object_digest"], sha256_hex(whole))
        self.assertEqual(first["size"], len(whole))

        # 清单固定了每段摘要
        status, manifest = self.client.request("GET", f"/api/objects/{self.key}")
        self.assertEqual(status, 200)
        self.assertEqual(
            [(p["part_number"], p["digest"]) for p in manifest["parts"]],
            [(p["part_number"], p["digest"]) for p in pinned],
        )

        # 模拟提交响应丢失：原样重试 -> replay=true，结果完全一致
        status, replay = self.client.commit(uid, pinned)
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay["replay"])
        self.assertEqual(replay["object_digest"], first["object_digest"])
        self.assertEqual(replay["manifest"]["parts"], first["manifest"]["parts"])

        # 用不同分段集合重放 -> 409
        status, payload = self.client.commit(uid, pinned[:-1])
        self.assertEqual(status, 409, payload)

        # 提交后不能再写分段
        status, payload = self.client.put_part(uid, 1, chunks[0], sha256_hex(chunks[0]))
        self.assertEqual(status, 409, payload)

    def test_04_commit_requires_parts_and_ordering(self):
        uid = self.create_upload()
        status, payload = self.client.commit(uid, [])
        self.assertEqual(status, 400, payload)

        chunks = [b"aaaa", b"bbbb"]
        self.upload_parts(uid, chunks)
        # 顺序打乱的分段号也应按号排序组装
        pinned = [
            {"part_number": 2, "digest": sha256_hex(chunks[1])},
            {"part_number": 1, "digest": sha256_hex(chunks[0])},
        ]
        status, payload = self.client.commit(uid, pinned)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["object_digest"], sha256_hex(b"aaaabbbb"))

    # ------------------------------------------------------------ 3. 下载
    def test_05_download_digest_matches(self):
        uid = self.create_upload()
        chunks = [os.urandom(5000), os.urandom(3333), os.urandom(1)]
        pinned = self.upload_parts(uid, chunks)
        whole = b"".join(chunks)
        status, committed = self.client.commit(uid, pinned)
        self.assertEqual(status, 200)

        status, data, digest_header = self.client.download(self.key)
        self.assertEqual(status, 200)
        self.assertEqual(data, whole)
        self.assertEqual(digest_header, f"sha256=:{sha256_hex(whole)}:")
        self.assertEqual(committed["object_digest"], sha256_hex(whole))

        # 不存在的对象 -> 404
        status, _ = self.client.request("GET", "/download/no/such/object")
        self.assertEqual(status, 404)

    # ------------------------------------------------------------ 4. 清理
    def test_06_sweep_protects_committing_and_committed(self):
        # 4a. COMMITTING 期间触发清理：持锁 + 状态双重保护，提交必须成功
        uid_hold = self.create_upload(key=f"{self.key}.hold")
        chunk = b"x" * 500
        digest = sha256_hex(chunk)
        status, _ = self.client.put_part(uid_hold, 1, chunk, digest)
        self.assertEqual(status, 200)

        done = threading.Event()
        commit_result = {}

        def do_commit():
            commit_result["status"], commit_result["body"] = self.client.commit(
                uid_hold, [{"part_number": 1, "digest": digest}], hold=2.0
            )
            done.set()

        t = threading.Thread(target=do_commit)
        t.start()
        time.sleep(0.7)  # 等服务端进入 COMMITTING 并持锁

        status, sweep = self.client.json("POST", "/api/admin/sweep", {})
        self.assertEqual(status, 200)
        self.assertFalse(any(e["upload_id"] == uid_hold for e in sweep["events"]),
                         "清理不得删除提交中的上传")
        # 上传仍在，状态为 COMMITTING，分段文件仍存在
        status, info = self.client.json("GET", f"/api/uploads/{uid_hold}")
        self.assertEqual(info["state"], "COMMITTING")
        self.assertTrue((self.store._parts_dir(uid_hold) / "1.part").exists())

        self.assertTrue(done.wait(10))
        self.assertEqual(commit_result["status"], 200, commit_result)
        t.join()

        # 4b. 提交完成后，COMMITTED 记录与对象在清理中始终保留（幂等重放依赖）
        status, sweep = self.client.json("POST", "/api/admin/sweep", {})
        self.assertEqual(status, 200)
        self.assertFalse(any(e["upload_id"] == uid_hold for e in sweep["events"]))
        status, replay = self.client.commit(uid_hold, [{"part_number": 1, "digest": digest}])
        self.assertEqual(status, 200)
        self.assertTrue(replay["replay"])
        status, data, _ = self.client.download(f"{self.key}.hold")
        self.assertEqual(status, 200)
        self.assertEqual(data, chunk)

        # 4c. TTL 内的 OPEN 上传不会被清理
        uid_fresh = self.create_upload(key=f"{self.key}.fresh")
        status, _ = self.client.put_part(uid_fresh, 1, b"fresh", sha256_hex(b"fresh"))
        self.assertEqual(status, 200)
        status, sweep = self.client.json("POST", "/api/admin/sweep", {})
        self.assertFalse(any(e["upload_id"] == uid_fresh for e in sweep["events"]))

        # 4d. 过期的 OPEN 上传会被清理（手动或后台线程均可），分段一并删除
        uid_expired = self.create_upload(key=f"{self.key}.expired")
        status, _ = self.client.put_part(uid_expired, 1, b"old", sha256_hex(b"old"))
        self.assertEqual(status, 200)
        part_path = self.store._parts_dir(uid_expired) / "1.part"
        self.assertTrue(part_path.exists())

        # 等待期间重传 fresh 的分段：分段活动刷新 TTL，因此 fresh 不会随 expired 一起过期
        time.sleep(self.TTL * 0.6)
        status, fresh_payload = self.client.put_part(uid_fresh, 1, b"fresh-v2", sha256_hex(b"fresh-v2"))
        self.assertEqual(status, 200)
        self.assertTrue(fresh_payload["retransmitted"])

        deadline = time.time() + self.TTL + self.SWEEP_INTERVAL * 4
        while time.time() < deadline and self.store._upload_dir(uid_expired).exists():
            self.client.json("POST", "/api/admin/sweep", {})
            time.sleep(0.1)
        self.assertFalse(self.store._upload_dir(uid_expired).exists())
        self.assertFalse(part_path.exists())
        # TTL 被重传刷新：fresh 仍然存活
        self.assertTrue(self.store._upload_dir(uid_fresh).exists())

        # 4e. 已中止的上传过期后同样被回收
        status, _ = self.client.json("DELETE", f"/api/uploads/{uid_fresh}")
        self.assertEqual(status, 200)
        deadline = time.time() + self.TTL + self.SWEEP_INTERVAL * 4
        while time.time() < deadline and self.store._upload_dir(uid_fresh).exists():
            self.client.json("POST", "/api/admin/sweep", {})
            time.sleep(0.1)
        self.assertFalse(self.store._upload_dir(uid_fresh).exists())

        # 审计日志落盘
        self.assertTrue((self.tmp / "sweep-events.jsonl").exists())

    def test_07_background_sweeper_runs_automatically(self):
        uid = self.create_upload(key=f"{self.key}.bg")
        status, _ = self.client.put_part(uid, 1, b"bg", sha256_hex(b"bg"))
        self.assertEqual(status, 200)
        deadline = time.time() + self.TTL + self.SWEEP_INTERVAL * 4
        while time.time() < deadline and self.store._upload_dir(uid).exists():
            time.sleep(0.1)
        self.assertFalse(self.store._upload_dir(uid).exists(), "后台线程应自动清理过期上传")
        status, payload = self.client.json("GET", "/api/admin/sweeps")
        self.assertTrue(any(e["upload_id"] == uid for e in payload["events"]))

    def test_08_content_addressed_dedup_and_static_page(self):
        # 两个不同 key 提交相同内容 -> 共享同一个对象 blob
        body = b"same content " * 100
        results = []
        for suffix in ("a", "b"):
            uid = self.create_upload(key=f"dedup/{suffix}.bin")
            digest = sha256_hex(body)
            status, _ = self.client.put_part(uid, 1, body, digest)
            self.assertEqual(status, 200)
            status, committed = self.client.commit(uid, [{"part_number": 1, "digest": digest}])
            self.assertEqual(status, 200)
            results.append(committed)
        self.assertEqual(results[0]["object_digest"], results[1]["object_digest"])
        blob = self.store._object_path(results[0]["object_digest"])
        self.assertTrue(blob.exists())
        status, objects = self.client.json("GET", "/api/objects")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(objects["objects"]), 2)

        # 页面与静态资源可访问
        for path, ctype in (("/", "text/html"), ("/static/app.js", "application/javascript"),
                            ("/static/style.css", "text/css")):
            conn = http.client.HTTPConnection(self.client.host, self.client.port)
            conn.request("GET", path)
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertTrue(resp.getheader("Content-Type").startswith(ctype))
            resp.read()
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
