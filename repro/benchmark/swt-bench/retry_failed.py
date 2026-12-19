#!/usr/bin/env python3
"""重跑评测里没产出测试日志的实例。

镜像构建偶尔会失败（vfs 下并发构建时找不到中间层），这些实例没有 pred 日志，
整轮结束时会被记成「补丁未应用」。这里删掉它们的 report.json，再用同一个 run_id
单独送评测，pred 缓存和 base 缓存都照常复用。
"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
UPSTREAM = WORK / "upstream"
PYTHON = WORK / ".venv" / "bin" / "python"
DATASET = WORK / "official-verified-eval.json"
LOG_ROOT = UPSTREAM / "run_instance_swt_logs"


def read_predictions(path):
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def pending(rows, run_id):
    """返回两侧 pred 日志不齐的实例。"""
    need = []
    for row in rows:
        model = row["model_name_or_path"].replace("/", "__")
        pre = LOG_ROOT / run_id / f"pred_pre__{model}" / row["instance_id"] / "test_output.txt"
        post = LOG_ROOT / run_id / f"pred_post__{model}" / row["instance_id"] / "test_output.txt"
        if pre.exists() and post.exists():
            continue
        need.append(row["instance_id"])
    return need


def clear_reports(rows, run_id):
    """删掉待重跑实例的 report.json，官方入口才会把它们当成未评测。"""
    for row in rows:
        model = row["model_name_or_path"].replace("/", "__")
        report = LOG_ROOT / run_id / model / row["instance_id"] / "report.json"
        if report.exists():
            report.unlink()


def launch(ids, predictions, run_id, workers, timeout, log_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{UPSTREAM / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    env.setdefault("DOCKER_HOST", "unix:///var/run/docker.sock")
    env.setdefault("SWT_CONTAINER_NETWORK", "host")
    env.setdefault("SWT_SKIP_GOLD", "1")
    command = [
        str(PYTHON), "-m", "src.main",
        "--dataset_name", str(DATASET),
        "--is_swt", "False",
        "--split", "test",
        "--predictions_path", str(predictions),
        "--instance_ids", *ids,
        "--patch_types", "vanilla",
        "--exec_mode", "unit_test",
        "--compute_coverage", "True",
        "--max_workers", str(workers),
        "--timeout", str(timeout),
        "--run_id", run_id,
    ]
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n=== {time.strftime('%F %T')} 重跑 {len(ids)} 题：{' '.join(ids)}\n")
        log.flush()
        return subprocess.run(command, cwd=UPSTREAM, env=env, stdout=log,
                              stderr=subprocess.STDOUT).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()

    predictions = Path(args.predictions).resolve()
    rows = read_predictions(predictions)
    log_path = predictions.with_name(predictions.stem + ".retry.log")
    for round_index in range(1, args.rounds + 1):
        need = pending(rows, args.run_id)
        if not need:
            print(f"第 {round_index} 轮：没有待重跑的实例", flush=True)
            break
        print(f"第 {round_index} 轮：重跑 {len(need)} 题 {' '.join(need)}", flush=True)
        clear_reports([row for row in rows if row["instance_id"] in set(need)], args.run_id)
        code = launch(need, predictions, args.run_id, args.max_workers, args.timeout, log_path)
        print(f"第 {round_index} 轮退出码 {code}", flush=True)
    left = pending(rows, args.run_id)
    print(f"仍缺日志的实例 {len(left)}：{' '.join(left)}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
