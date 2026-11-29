#!/usr/bin/env bash
# 一条命令出全套数字：读 / 拒答 / 写 三类题跑一遍，落 benchmarks/<日期>-eval。
# 默认 APP_ENV=local（真模型 + bge-m3 + pgvector，容器 sales-pg 需在跑）。
set -euo pipefail
cd "$(dirname "$0")/.."
APP_ENV="${APP_ENV:-local}" .venv/bin/python -m app.eval.run "$@"
