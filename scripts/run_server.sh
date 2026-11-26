#!/usr/bin/env bash
# 启动多段对象服务（演示参数：TTL 15s，清理间隔 3s）
set -euo pipefail
cd "$(dirname "$0")/.."

export HOST="${HOST:-127.0.0.1}"
export PORT="${PORT:-8000}"
export OBJECT_STORE_ROOT="${OBJECT_STORE_ROOT:-./data}"
export UPLOAD_TTL_SECONDS="${UPLOAD_TTL_SECONDS:-15}"
export SWEEP_INTERVAL_SECONDS="${SWEEP_INTERVAL_SECONDS:-3}"

# 服务端是项目自身代码（非外部不可信数据），普通模式运行即可
exec python3 -m app
