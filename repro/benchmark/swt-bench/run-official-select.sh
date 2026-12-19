#!/bin/bash
# 官方评测：预测已由 select_probes.py 生成，这里只起评测。
# 生产机上还会并行跑镜像清理、容器回收和悬挂镜像守护，复现不需要。
set -u
bench="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export DOCKER_HOST="${DOCKER_HOST:-unix:///var/run/docker.sock}"
export SWT_CONTAINER_NETWORK="${SWT_CONTAINER_NETWORK:-host}"
export SWT_SKIP_GOLD="${SWT_SKIP_GOLD:-1}"
run_id="${SWT_RUN_ID:-select-official}"
pred="${SWT_PREDICTIONS:-$bench/work/predictions.jsonl}"

cd "$bench/work/upstream"
PYTHONPATH="$PWD/src" exec "${PYTHON:-python3}" -m src.main   --dataset_name "$bench/work/official-verified-eval.json"   --is_swt False   --split test   --predictions_path "$pred"   --patch_types vanilla   --exec_mode unit_test   --compute_coverage True   --max_workers "${SWT_EVAL_WORKERS:-8}"   --timeout "${SWT_EVAL_TIMEOUT:-1800}"   --run_id "$run_id"
