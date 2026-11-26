"""服务入口：python -m app"""
from __future__ import annotations

import logging
import signal
import sys

from .config import Config
from .server import build_server


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    cfg = Config.from_env()
    httpd, store, sweeper = build_server(cfg)

    def _shutdown(*_):
        logging.getLogger("multipart").info("正在停止服务……")
        sweeper.stop()
        httpd.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    sweeper.start()
    logging.getLogger("multipart").info(
        "多段对象服务已启动: http://%s:%s  数据目录=%s  TTL=%.0fs  清理间隔=%.0fs",
        cfg.host,
        cfg.port,
        cfg.root,
        cfg.upload_ttl_seconds,
        cfg.sweep_interval_seconds,
    )
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
