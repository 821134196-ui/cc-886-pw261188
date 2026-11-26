#!/usr/bin/env python3
"""命令行冒烟脚本：用 HTTP API 完整演示多段上传/重传/幂等提交/下载核对/清理。

用法：
  python3 -I scripts/smoke_demo.py [base_url]
"""
from __future__ import annotations

import hashlib
import http.client
import json
import sys
import time
from urllib.parse import quote

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
HOST_PORT = BASE.replace("http://", "").replace("https://", "")


def call(method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection(HOST_PORT, timeout=15)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    payload = json.loads(raw.decode()) if raw else None
    return resp.status, payload


def j(method, path, obj=None):
    data = json.dumps(obj).encode() if obj is not None else None
    return call(method, path, data, {"Content-Type": "application/json"} if data else {})


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    key = f"smoke/demo-{int(time.time())}.bin"
    print(f"== 1. 初始化上传  key={key}")
    status, created = j("POST", "/api/uploads", {"key": key})
    assert status == 201, created
    uid = created["upload_id"]
    print(f"   upload_id={uid}  expires_at={time.strftime('%H:%M:%S', time.localtime(created['expires_at']))}")

    chunks = [b"part-A-" * 100, b"part-B-" * 50, os_random := __import__("os").urandom(300)]
    pinned = []
    print("== 2. 分段上传（带 Content-Digest 校验头）")
    for i, chunk in enumerate(chunks, 1):
        digest = sha(chunk)
        status, payload = call(
            "PUT", f"/api/uploads/{uid}/parts/{i}", chunk,
            {"Content-Length": str(len(chunk)), "Content-Digest": f"sha256=:{digest}:"},
        )
        assert status == 200, payload
        pinned.append({"part_number": i, "digest": digest})
        print(f"   part {i}: {len(chunk)}B sha256={digest[:16]}… retransmitted={payload['retransmitted']}")

    print("== 3. 损坏重传（错误摘要）必须被拒绝")
    corrupted = bytearray(chunks[0]); corrupted[0] ^= 0xFF
    status, payload = call(
        "PUT", f"/api/uploads/{uid}/parts/1", bytes(corrupted),
        {"Content-Length": str(len(corrupted)), "Content-Digest": f"sha256=:{pinned[0]['digest']}:"},
    )
    assert status == 422, payload
    print(f"   HTTP {status} 被拒绝: {payload['message'][:60]}…")

    print("== 4. 正常重传第 1 段（覆盖）")
    status, payload = call(
        "PUT", f"/api/uploads/{uid}/parts/1", chunks[0],
        {"Content-Length": str(len(chunks[0])), "Content-Digest": f"sha256=:{pinned[0]['digest']}:"},
    )
    assert status == 200 and payload["retransmitted"] is True
    print(f"   retransmitted={payload['retransmitted']}，摘要保持 {payload['digest'][:16]}…")

    print("== 5. 最终提交（固定每段摘要）")
    status, committed = j("POST", f"/api/uploads/{uid}/commit", {"parts": pinned})
    assert status == 200 and committed["replay"] is False
    whole = b"".join(chunks)
    assert committed["object_digest"] == sha(whole)
    print(f"   object_digest={committed['object_digest']}")
    print(f"   清单固定 {committed['manifest']['part_count']} 段:")
    for p in committed["manifest"]["parts"]:
        print(f"     #{p['part_number']} {p['size']}B {p['digest'][:16]}…")

    print("== 6. 模拟提交响应丢失：原样重试，应识别 replay=true")
    status, replay = j("POST", f"/api/uploads/{uid}/commit", {"parts": pinned})
    assert status == 200 and replay["replay"] is True
    assert replay["object_digest"] == committed["object_digest"]
    print(f"   replay={replay['replay']}，对象摘要与首次完全一致")

    print("== 7. 下载并核对摘要")
    conn = http.client.HTTPConnection(HOST_PORT, timeout=15)
    conn.request("GET", f"/download/{quote(key)}")
    resp = conn.getresponse()
    downloaded = resp.read()
    header_digest = resp.getheader("Content-Digest")
    conn.close()
    assert resp.status == 200
    assert downloaded == whole
    assert header_digest == f"sha256=:{sha(whole)}:"
    print(f"   下载 {len(downloaded)}B，内容/响应头/清单三者摘要一致 ✓")

    print("== 8. 造一个永不提交的废弃上传，等待 TTL 后被后台清理")
    _, orphan = j("POST", "/api/uploads", {"key": f"smoke/orphan-{int(time.time())}.bin"})
    call("PUT", f"/api/uploads/{orphan['upload_id']}/parts/1", b"orphan",
         {"Content-Length": "6", "Content-Digest": f"sha256=:{sha(b'orphan')}:"})
    print(f"   废弃上传 {orphan['upload_id'][:8]}… 已创建，等待后台清理（约 20s）")
    deadline = time.time() + 25
    removed = False
    while time.time() < deadline:
        time.sleep(2)
        status, payload = j("GET", "/api/admin/sweeps")
        if any(e.get("upload_id") == orphan["upload_id"] for e in payload["events"]):
            removed = True
            break
    assert removed, "废弃上传未被后台清理"
    print("   后台清理事件已记录，废弃上传及其分段已删除 ✓")

    print("== 9. 已提交对象在清理后仍可下载（COMMITTED 受保护）")
    status, payload = j("GET", f"/api/objects/{quote(key)}")
    assert status == 200
    conn = http.client.HTTPConnection(HOST_PORT, timeout=15)
    conn.request("GET", f"/download/{quote(key)}")
    resp = conn.getresponse()
    assert resp.status == 200 and resp.read() == whole
    conn.close()
    print("   对象完好 ✓")

    print("\n全部冒烟检查通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
