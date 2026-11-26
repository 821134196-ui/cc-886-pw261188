"""后台超时清理线程。"""
from __future__ import annotations

import logging
import threading

from .storage import LocalObjectStore

log = logging.getLogger("multipart.sweeper")


class Sweeper(threading.Thread):
    """周期性清理超时 OPEN 上传的守护线程。

    清理的安全保证在 LocalObjectStore.sweep_expired 内实现：
    非 OPEN 状态跳过、非阻塞 flock 跳过、锁内二次确认。
    """

    def __init__(self, store: LocalObjectStore, interval_seconds: float):
        super().__init__(name="upload-sweeper", daemon=True)
        self.store = store
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()

    def run(self) -> None:
        log.info(
            "清理线程已启动，间隔 %.1fs，上传 TTL %.1fs",
            self.interval_seconds,
            self.store.upload_ttl_seconds,
        )
        while not self._stop.wait(self.interval_seconds):
            try:
                events = self.store.sweep_expired()
                for event in events:
                    log.warning("已清理超时上传 %s（key=%s）", event["upload_id"], event.get("key"))
            except Exception:  # 守护线程不能因单次异常退出
                log.exception("清理周期执行失败")

    def stop(self) -> None:
        self._stop.set()
