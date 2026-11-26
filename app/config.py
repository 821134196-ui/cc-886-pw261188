"""运行配置，全部可通过环境变量覆盖。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise SystemExit(f"环境变量 {name} 不是合法数字: {raw!r}") from exc
    if value <= 0:
        raise SystemExit(f"环境变量 {name} 必须为正数")
    return value


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    root: Path
    upload_ttl_seconds: float
    sweep_interval_seconds: float

    @classmethod
    def from_env(cls) -> "Config":
        root = Path(os.environ.get("OBJECT_STORE_ROOT", "./data")).resolve()
        return cls(
            host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", "8000")),
            root=root,
            upload_ttl_seconds=_env_float("UPLOAD_TTL_SECONDS", 3600.0),
            sweep_interval_seconds=_env_float("SWEEP_INTERVAL_SECONDS", 60.0),
        )
