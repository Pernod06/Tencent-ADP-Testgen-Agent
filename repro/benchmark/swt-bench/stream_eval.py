#!/usr/bin/env python3
"""增量评测：生成产物一落盘，就把新预测送进官方评测器。

官方入口一次读完整份预测文件再跑全部实例。全量生成要跑很久，等生成完再评测会把
两段耗时串起来。这里盯住生成目录里的 prediction.jsonl，攒够一批新实例就用
--instance_ids 单独起一次官方评测，同一 run_id 下已完成的输出会被复用。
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


def read_jsonl(path):
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def write_jsonl(path, rows):
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    pending.replace(path)


def collect_case_predictions(case_root):
    """读取生成目录里已经落盘的预测，按实例 ID 取最新一份。"""
    found = {}
    for path in sorted(case_root.glob("*/prediction.jsonl")):
        for row in read_jsonl(path):
            if row.get("model_patch"):
                found[row["instance_id"]] = row
    return found


def merge_predictions(combined_path, case_rows):
    """把新预测并入合并文件，返回新增或更新的实例 ID。"""
    existing = {row["instance_id"]: row for row in read_jsonl(combined_path)}
    changed = [iid for iid, row in case_rows.items() if existing.get(iid, {}).get("model_patch") != row["model_patch"]]
    if not changed:
        return []
    existing.update(case_rows)
    write_jsonl(combined_path, [existing[iid] for iid in sorted(existing)])
    return changed


def report_path(run_id, model, instance_id):
    return LOG_ROOT / run_id / model.replace("/", "__") / instance_id / "report.json"


def read_report(run_id, model, instance_id):
    path = report_path(run_id, model, instance_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text()).get(instance_id)
    except Exception:
        return None


def launch(ids, combined_path, run_id, max_workers, timeout, log_path):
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
        "--predictions_path", str(combined_path),
        "--instance_ids", *ids,
        "--patch_types", "vanilla",
        "--exec_mode", "unit_test",
        "--compute_coverage", "True",
        "--max_workers", str(max_workers),
        "--timeout", str(timeout),
        "--run_id", run_id,
    ]
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n=== {time.strftime('%F %T')} launch {len(ids)} ids: {' '.join(ids)}\n")
        log.flush()
        return subprocess.run(command, cwd=UPSTREAM, env=env, stdout=log, stderr=subprocess.STDOUT).returncode


def summarize(report):
    if not report:
        return {"status": "error", "resolved": False}
    pred = report.get("tests_pred") or {}
    base = report.get("tests_base") or {}
    return {
        "status": "resolved" if report.get("resolved") else "unresolved",
        "resolved": bool(report.get("resolved")),
        "patch_applied": bool(report.get("patch_successfully_applied")),
        "added_f2p": report.get("added_f2p"),
        "pred_f2p": len(pred.get("FAIL_TO_PASS", [])),
        "base_f2p": len(base.get("FAIL_TO_PASS", [])),
        "pred_p2f": len(pred.get("PASS_TO_FAIL", [])),
        "base_p2f": len(base.get("PASS_TO_FAIL", [])),
        "pred_f2f": len(pred.get("FAIL_TO_FAIL", [])),
        "base_f2f": len(base.get("FAIL_TO_FAIL", [])),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-root", required=True, help="生成运行目录，监听其中的 prediction.jsonl")
    parser.add_argument("--predictions", required=True, help="合并后的预测文件，同时作为最终提交文件")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--state", help="状态文件，默认写在预测文件旁边")
    parser.add_argument("--batch", type=int, default=8, help="攒够多少个新实例就起一次评测")
    parser.add_argument("--max-wait", type=int, default=900, help="最早的新实例等待超过多少秒就起评测")
    parser.add_argument("--poll", type=int, default=60)
    parser.add_argument("--max-workers", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--seed", help="已经由别的进程在评测的预测文件，这些实例不再重复起")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    case_root = Path(args.case_root).resolve()
    combined = Path(args.predictions).resolve()
    state_path = Path(args.state).resolve() if args.state else combined.with_name(combined.stem + ".stream.json")
    log_path = combined.with_name(combined.stem + ".stream.log")

    state = json.loads(state_path.read_text()) if state_path.exists() else {"run_id": args.run_id, "launched": {}, "results": {}}
    state.setdefault("seen", {})
    if args.seed:
        for row in read_jsonl(Path(args.seed)):
            state["launched"].setdefault(row["instance_id"], {"batch": 0, "source": "seed"})

    def save():
        pending = state_path.with_suffix(".tmp")
        pending.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(state_path)

    while True:
        case_rows = collect_case_predictions(case_root)
        changed = merge_predictions(combined, case_rows)
        if changed:
            print(time.strftime("%F %T"), "新预测", len(changed), " ".join(changed), flush=True)
        waiting = [iid for iid in case_rows if iid not in state["launched"]]
        now = time.time()
        for iid in waiting:
            state["seen"].setdefault(iid, now)
        if waiting:
            oldest = min(state["seen"].get(iid, now) for iid in waiting)
            if len(waiting) >= args.batch or now - oldest >= args.max_wait:
                batch = waiting[: max(args.batch, 1)]
                model = case_rows[batch[0]]["model_name_or_path"]
                print(time.strftime("%F %T"), "评测批次", len(batch), " ".join(batch), flush=True)
                code = launch(batch, combined, args.run_id, args.max_workers, args.timeout, log_path)
                for iid in batch:
                    state["launched"][iid] = {"batch": len(state["launched"]) + 1, "exit_code": code,
                                              "finished": time.time()}
                    state["results"][iid] = summarize(read_report(args.run_id, model, iid))
                save()
        else:
            save()
        if args.once:
            break
        time.sleep(args.poll)


if __name__ == "__main__":
    sys.exit(main())
