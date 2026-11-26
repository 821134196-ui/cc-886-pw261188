"""HTTP API 与静态页面服务（仅标准库）。

API 一览：
  POST   /api/uploads                      初始化多段上传
  GET    /api/uploads                      列出上传
  GET    /api/uploads/<id>                 查询上传状态
  DELETE /api/uploads/<id>                 中止上传
  PUT    /api/uploads/<id>/parts/<n>       上传/重传分段（Content-Digest 可选）
  GET    /api/uploads/<id>/parts           列出已传分段
  POST   /api/uploads/<id>/commit          最终提交（固定每段摘要，幂等）
  GET    /api/objects                      列出对象
  GET    /api/objects/<key>               对象清单（含固定的每段摘要）
  GET    /download/<key>                   下载对象
  POST   /api/admin/sweep                  立即触发一次清理
  GET    /api/admin/sweeps                 清理审计事件
  GET    /                                演示页面
"""
from __future__ import annotations

import json
import logging
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from .config import Config
from .storage import (
    BadDigest,
    Conflict,
    LocalObjectStore,
    NotFound,
    StorageError,
    parse_digest_header,
    validate_key,
)
from .sweeper import Sweeper

log = logging.getLogger("multipart.server")
STATIC_DIR = Path(__file__).resolve().parent / "static"


class Handler(BaseHTTPRequestHandler):
    server_version = "MultipartObjectStore/1.0"
    protocol_version = "HTTP/1.1"

    # 由 ThreadingHTTPServer 注入
    store: LocalObjectStore = None  # type: ignore[assignment]
    cfg: Config = None  # type: ignore[assignment]

    # ------------------------------------------------------------------ #
    # 基础工具
    # ------------------------------------------------------------------ #
    def log_message(self, fmt: str, *args) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)

    def _json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, exc: StorageError) -> None:
        self._json(
            {"error": type(exc).__name__, "message": str(exc)},
            status=exc.http_status,
        )

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            raise StorageError("请求体为空或缺少 Content-Length")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StorageError("请求体不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise StorageError("请求体必须是 JSON 对象")
        return payload

    def _body_stream(self):
        if not self.headers.get("Content-Length"):
            raise StorageError("分段上传必须带 Content-Length")
        return self.rfile, int(self.headers["Content-Length"])

    # ------------------------------------------------------------------ #
    # 路由
    # ------------------------------------------------------------------ #
    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path == "/":
                self._serve_static("index.html", "text/html; charset=utf-8")
            elif path == "/static/app.js":
                self._serve_static("app.js", "application/javascript; charset=utf-8")
            elif path == "/static/style.css":
                self._serve_static("style.css", "text/css; charset=utf-8")
            elif path == "/api/uploads":
                self._json({"uploads": self.store.list_uploads()})
            elif path == "/api/objects":
                self._json({"objects": self.store.list_objects()})
            elif path == "/api/admin/sweeps":
                self._json({"events": self.store.recent_sweeps()})
            elif (m := re.fullmatch(r"/api/uploads/([0-9a-f]{32})", path)):
                info = self.store.get_upload(m.group(1))
                self._json(self._upload_public(info))
            elif (m := re.fullmatch(r"/api/uploads/([0-9a-f]{32})/parts", path)):
                self._json({"parts": self.store.list_parts(m.group(1))})
            elif (m := re.fullmatch(r"/api/objects/(.+)", path)):
                _, manifest = self.store.get_object(unquote(m.group(1)))
                self._json(manifest)
            elif (m := re.fullmatch(r"/download/(.+)", path)):
                self._download(unquote(m.group(1)))
            else:
                self._json({"error": "NotFound", "message": f"无此路径: {path}"}, 404)
        except StorageError as exc:
            self._error(exc)
        except Exception:
            log.exception("GET %s 处理失败", path)
            self._json({"error": "Internal", "message": "服务器内部错误"}, 500)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path == "/api/uploads":
                body = self._read_json_body()
                key = str(body.get("key") or "").strip()
                meta = self.store.create_upload(key)
                self._json(
                    {
                        "upload_id": meta["upload_id"],
                        "key": meta["key"],
                        "state": meta["state"],
                        "expires_at": meta["expires_at"],
                    },
                    201,
                )
            elif (m := re.fullmatch(r"/api/uploads/([0-9a-f]{32})/commit", path)):
                body = self._read_json_body()
                parts = body.get("parts")
                if not isinstance(parts, list):
                    raise StorageError("commit 请求体需要 parts 数组")
                hold = float(self.headers.get("X-Test-Hold-Seconds") or 0.0)
                if hold < 0:
                    raise StorageError("X-Test-Hold-Seconds 不能为负")
                result = self.store.commit(m.group(1), parts, hold_seconds=hold)
                self._json(result, 200)
            elif path == "/api/admin/sweep":
                events = self.store.sweep_expired()
                self._json({"removed": len(events), "events": events})
            else:
                self._json({"error": "NotFound", "message": f"无此路径: {path}"}, 404)
        except StorageError as exc:
            self._error(exc)
        except Exception:
            log.exception("POST %s 处理失败", path)
            self._json({"error": "Internal", "message": "服务器内部错误"}, 500)

    def do_PUT(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            m = re.fullmatch(r"/api/uploads/([0-9a-f]{32})/parts/(\d+)", path)
            if not m:
                self._json({"error": "NotFound", "message": f"无此路径: {path}"}, 404)
                return
            upload_id, part_number = m.group(1), int(m.group(2))
            expected = parse_digest_header(self.headers.get("Content-Digest"))
            stream, length = self._body_stream()

            class _Limited:
                def __init__(self, fh, limit: int):
                    self._fh, self._left = fh, limit

                def read(self, n: int = -1):
                    if self._left <= 0:
                        return b""
                    take = self._left if n is None or n < 0 else min(n, self._left)
                    data = self._fh.read(take)
                    self._left -= len(data)
                    return data

            result = self.store.put_part(upload_id, part_number, _Limited(stream, length), expected)
            self._json(result, 200)
        except StorageError as exc:
            self._error(exc)
        except Exception:
            log.exception("PUT %s 处理失败", path)
            self._json({"error": "Internal", "message": "服务器内部错误"}, 500)

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if (m := re.fullmatch(r"/api/uploads/([0-9a-f]{32})", path)):
                meta = self.store.abort_upload(m.group(1))
                self._json({"upload_id": meta["upload_id"], "state": meta["state"]})
            else:
                self._json({"error": "NotFound", "message": f"无此路径: {path}"}, 404)
        except StorageError as exc:
            self._error(exc)
        except Exception:
            log.exception("DELETE %s 处理失败", path)
            self._json({"error": "Internal", "message": "服务器内部错误"}, 500)

    # ------------------------------------------------------------------ #
    # 页面与下载
    # ------------------------------------------------------------------ #
    def _serve_static(self, name: str, content_type: str) -> None:
        target = (STATIC_DIR / name).resolve()
        if STATIC_DIR not in target.parents or not target.is_file():
            self._json({"error": "NotFound", "message": "静态资源不存在"}, 404)
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _download(self, key: str) -> None:
        validate_key(key)
        object_path, manifest = self.store.get_object(key)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{_rfc5987(key)}",
        )
        self.send_header("Content-Length", str(manifest["size"]))
        # 与上传相同的 RFC 9530 摘要头，浏览器 fetch 可直接复核
        self.send_header("Content-Digest", f"sha256=:{manifest['object_digest']}:")
        self.send_header("X-Object-Digest", manifest["object_digest"])
        self.end_headers()
        with open(object_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                self.wfile.write(chunk)

    @staticmethod
    def _upload_public(info) -> dict:
        return {
            "upload_id": info.upload_id,
            "key": info.key,
            "state": info.state,
            "created_at": info.created_at,
            "updated_at": info.updated_at,
            "parts": sorted(info.parts, key=lambda p: p["part_number"]),
            "commit": info.commit,
        }


def _rfc5987(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def build_server(cfg: Config) -> tuple[ThreadingHTTPServer, LocalObjectStore, Sweeper]:
    store = LocalObjectStore(cfg.root, cfg.upload_ttl_seconds)
    sweeper = Sweeper(store, cfg.sweep_interval_seconds)

    handler = Handler
    handler.store = store
    handler.cfg = cfg
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), handler)
    return httpd, store, sweeper
