#!/bin/bash
# 补跑缺预测的实例：产物落在 work/<run> 下，由 stream_eval.py 增量送评测。
set -u
bench="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export DOCKER_HOST="${DOCKER_HOST:-unix:///var/run/docker.sock}"
export SWT_CONTAINER_NETWORK="${SWT_CONTAINER_NETWORK:-host}"
export CODEBUDDY_API_KEY="${CODEBUDDY_API_KEY:?请先导出 CODEBUDDY_API_KEY}"
export SWT_CASE_ROOT="${SWT_CASE_ROOT:-$bench/work/run}"
export SWT_RUN_NAME="${SWT_RUN_NAME:-run}"
export SWT_GEN_MODEL="${SWT_GEN_MODEL:?请设置 SWT_GEN_MODEL}"
export SWT_WORKERS="${SWT_WORKERS:-4}"
cd "$bench"
exec "${PYTHON:-python3}" runner.py
