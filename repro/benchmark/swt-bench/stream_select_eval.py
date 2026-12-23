#!/usr/bin/env python3
"""生成完成后立即单探针选择，并增量送入官方评测。

主流水线要等 433 题全部生成后再统一选择和评测。这里并行运行两个 worker：
选择题一落盘就立刻复用 select_probes.py 选出唯一探针，评测线程则在有新选中
实例时按批调用官方 src.main --instance_ids。最终主流水线用完整预测重跑时
会直接复用已完成的 pred_pre/pred_post 日志，不会重复消耗或改变提交补丁。
"""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from agent_sandbox import local_credential

BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
UPSTREAM = WORK / "upstream"
PYTHON = WORK / ".venv" / "bin" / "python"
DATASET = WORK / "official-verified-eval.json"
LOG_ROOT = UPSTREAM / "run_instance_swt_logs"
SAFE_TASK_KEYS = ("instance_id", "repo", "base_commit", "problem_statement")
SELECT_OK = {"llm", "fallback", "keep"}


def read_jsonl(path):
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def write_jsonl(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                       encoding="utf-8")
    pending.replace(path)


def write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    pending.replace(path)


def save_state(path, runtime, state_lock):
    with state_lock:
        payload = dict(runtime)
        payload["updated"] = time.strftime("%F %T")
        write_json(path, payload)


def load_ids(case_root):
    ids_path = case_root / "ids.txt"
    if ids_path.exists():
        return [line.strip() for line in ids_path.read_text(encoding="utf-8").splitlines()
                if line.strip()]
    return [row["instance_id"] for row in read_jsonl(DATASET)]


def ensure_safe_tasks(case_root, ids):
    """只把公开输入交给选择器，避免参考补丁和官方标签进入选择进程。"""
    official = {}
    dataset_path = Path(DATASET)
    if dataset_path.exists():
        official = {row["instance_id"]: row
                    for row in json.loads(dataset_path.read_text(encoding="utf-8"))}
    tasks = []
    for iid in ids:
        task_path = case_root / f"{iid}.json"
        if task_path.exists():
            raw = json.loads(task_path.read_text(encoding="utf-8"))
        else:
            raw = official.get(iid, {})
        task = {key: raw[key] for key in SAFE_TASK_KEYS if key in raw}
        if "instance_id" not in task:
            task["instance_id"] = iid
        tasks.append(task)
    path = case_root / "tasks-safe.json"
    write_json(path, tasks)
    return path


def case_submitted(case_root, instance_id):
    state_path = case_root / instance_id / "state.json"
    pred_path = case_root / instance_id / "prediction.jsonl"
    if not state_path.exists() or not pred_path.exists() or pred_path.stat().st_size == 0:
        return False
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    return state.get("status") == "submitted"


def load_selection(path, lock=True):
    """读取挑选记录。

    默认与 select_probes.py 共用同一把文件锁，保证读到的是完整记录。
    评测线程传 lock=False，避免被一次耗时很长的挑选长时间阻塞。
    """
    path = Path(path)
    if not path.exists():
        return {}
    if not lock:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_SH)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def valid_selection(record):
    return bool(record and record.get("method") in SELECT_OK and record.get("patch"))


def model_env():
    env = dict(os.environ)
    if not env.get("CODEBUDDY_API_KEY") and not env.get("CODEBUDDY_AUTH_TOKEN"):
        key = local_credential("CODEBUDDY_API_KEY")
        if key:
            env["CODEBUDDY_API_KEY"] = key
    env.setdefault("CODEBUDDY_INTERNET_ENVIRONMENT", "ioa")
    return env


def run_select_batch(ids, case_root, tasks_path, selection_path, out_path,
                     gen_model, model_name, jobs, timeout, log_path,
                     wall_timeout=900):
    command = [
        str(PYTHON), str(BENCHMARK / "select_probes.py"),
        "--case-root", str(case_root),
        "--dataset", str(tasks_path),
        "--out", str(out_path),
        "--selection", str(selection_path),
        "--model", gen_model,
        "--jobs", str(jobs),
        "--timeout", str(timeout),
        "--votes", "1",
        "--model-name", model_name,
        "--only", *ids,
    ]
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n=== {time.strftime('%F %T')} select {len(ids)} ids: {' '.join(ids)}\n")
        log.flush()
        try:
            code = subprocess.run(command, cwd=BENCHMARK, env=model_env(), stdout=log,
                                  stderr=subprocess.STDOUT, timeout=wall_timeout).returncode
        except subprocess.TimeoutExpired:
            # 挑选进程持有 selection 文件锁，卡死会连带堵住评测线程，必须强制收口。
            log.write(f"=== {time.strftime('%F %T')} select timeout after {wall_timeout}s\n")
            log.flush()
            return 124, []
    if code != 0 or not out_path.exists():
        return code, []
    return code, read_jsonl(out_path)


def eval_done(run_id, model_name, instance_id):
    root = LOG_ROOT / run_id
    model = model_name.replace("/", "__")
    pre = root / f"pred_pre__{model}" / instance_id / "test_output.txt"
    post = root / f"pred_post__{model}" / instance_id / "test_output.txt"
    return pre.exists() and post.exists()


def resolved_count(run_id, model_name, ids):
    root = LOG_ROOT / run_id / model_name.replace("/", "__")
    count = 0
    for iid in ids:
        path = root / iid / "report.json"
        if not path.exists():
            continue
        try:
            report = json.loads(path.read_text(encoding="utf-8")).get(iid) or {}
        except Exception:
            continue
        count += int(bool(report.get("resolved")))
    return count


def run_official_batch(ids, predictions_path, run_id, max_workers, timeout, log_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{UPSTREAM / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    env.setdefault("DOCKER_HOST", "unix:///var/run/docker.sock")
    env.setdefault("SWT_CONTAINER_NETWORK", "host")
    env.setdefault("SWT_SKIP_GOLD", "1")
    env.setdefault("SWT_DOCKER_CLIENT_TIMEOUT", "3600")
    command = [
        str(PYTHON), "-m", "src.main",
        "--dataset_name", str(DATASET),
        "--is_swt", "False",
        "--split", "test",
        "--predictions_path", str(predictions_path),
        "--instance_ids", *ids,
        "--patch_types", "vanilla",
        "--exec_mode", "unit_test",
        "--compute_coverage", "True",
        "--max_workers", str(max_workers),
        "--timeout", str(timeout),
        "--run_id", run_id,
    ]
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(f"\n=== {time.strftime('%F %T')} eval {len(ids)} ids: {' '.join(ids)}\n")
        log.flush()
        return subprocess.run(command, cwd=UPSTREAM, env=env, stdout=log,
                              stderr=subprocess.STDOUT).returncode


def sync_predictions(selection_path, predictions_path, model_name):
    records = load_selection(selection_path)
    by_id = {row["instance_id"]: row for row in read_jsonl(predictions_path)}
    changed = False
    for iid, record in records.items():
        if not valid_selection(record):
            continue
        row = {
            "instance_id": iid,
            "model_name_or_path": model_name,
            "model_patch": record["patch"],
        }
        if by_id.get(iid) != row:
            by_id[iid] = row
            changed = True
    if changed or not Path(predictions_path).exists():
        write_jsonl(predictions_path, [by_id[iid] for iid in sorted(by_id)])
    return by_id


def run_selection_worker(args, case_root, selection_path, predictions_path, tasks_path,
                         ids, select_log, batch_out, runtime, state_lock, state_path,
                         stop_event):
    select_failures = dict(runtime.get("select_failures") or {})
    while not stop_event.is_set():
        sync_predictions(selection_path, predictions_path, args.model_name)
        records = load_selection(selection_path)
        selected = [iid for iid in ids if valid_selection(records.get(iid))]
        ready = [iid for iid in ids
                 if iid not in selected
                 and select_failures.get(iid, 0) < 3
                 and case_submitted(case_root, iid)]
        if ready:
            batch = ready[: max(args.select_batch, 1)]
            code, rows = run_select_batch(
                batch, case_root, tasks_path, selection_path, batch_out,
                args.gen_model, args.model_name, args.select_jobs,
                args.select_timeout, select_log,
            )
            if code == 0 and rows:
                sync_predictions(selection_path, predictions_path, args.model_name)
                print(time.strftime("%F %T"), "selected", len(rows), " ".join(batch),
                      "total", len(selected) + len(rows), flush=True)
                for iid in batch:
                    select_failures.pop(iid, None)
            else:
                for iid in batch:
                    select_failures[iid] = select_failures.get(iid, 0) + 1
                print(time.strftime("%F %T"), "select failed", code, " ".join(batch),
                      flush=True)
            if batch_out.exists():
                batch_out.unlink()
            with state_lock:
                runtime["selected"] = len(selected) + (len(rows) if code == 0 else 0)
                runtime["select_failures"] = dict(select_failures)
            save_state(state_path, runtime, state_lock)
            continue

        with state_lock:
            runtime["selected"] = len(selected)
            runtime["select_failures"] = dict(select_failures)
            pending_eval = runtime.get("pending_eval", 0)
            running_eval = bool(runtime.get("running_eval"))
        save_state(state_path, runtime, state_lock)

        terminal = ((case_root / "pipeline.done").exists()
                    or (case_root / "pipeline.failed").exists())
        all_selected = len(selected) >= len(ids)
        if terminal and not ready and pending_eval == 0 and not running_eval:
            print(time.strftime("%F %T"), "pipeline terminal, stream-select-eval stop",
                  flush=True)
            break
        if all_selected and pending_eval == 0 and not running_eval:
            print(time.strftime("%F %T"), "all selected and evaluated, stream-select-eval stop",
                  flush=True)
            break
        stop_event.wait(max(args.poll, 1))
    stop_event.set()


def run_eval_worker(args, case_root, selection_path, predictions_path, ids, eval_log,
                    runtime, state_lock, state_path, stop_event):
    eval_attempts = dict(runtime.get("eval_attempts") or {})
    first_seen = {}
    while not stop_event.is_set():
        by_id = {row["instance_id"]: row for row in read_jsonl(predictions_path)}
        records = load_selection(selection_path, lock=False)
        selected = [iid for iid in ids
                    if valid_selection(records.get(iid)) and iid in by_id]
        pending = [iid for iid in selected
                   if not eval_done(args.run_id, args.model_name, iid)
                   and eval_attempts.get(iid, 0) < args.max_eval_attempts]
        now = time.time()
        for iid in pending:
            first_seen.setdefault(iid, now)
        for iid in list(first_seen):
            if iid not in pending:
                first_seen.pop(iid, None)
        with state_lock:
            runtime["pending_eval"] = len(pending)
            runtime["eval_attempts"] = dict(eval_attempts)

        if pending:
            pending.sort(key=lambda iid: first_seen.get(iid, now))
            oldest = first_seen.get(pending[0], now)
            if len(pending) >= args.batch or now - oldest >= args.max_wait:
                batch = pending[: max(args.batch, 1)]
                with state_lock:
                    runtime["running_eval"] = True
                try:
                    code = run_official_batch(
                        batch, predictions_path, args.run_id, args.max_workers,
                        args.timeout, eval_log,
                    )
                finally:
                    with state_lock:
                        runtime["running_eval"] = False
                for iid in batch:
                    eval_attempts[iid] = eval_attempts.get(iid, 0) + 1
                resolved = resolved_count(args.run_id, args.model_name, batch)
                print(time.strftime("%F %T"), "evaluated", len(batch),
                      "resolved", resolved, "code", code, " ".join(batch), flush=True)
                first_seen = {}
                with state_lock:
                    runtime["eval_attempts"] = dict(eval_attempts)
                    runtime["pending_eval"] = len([iid for iid in pending
                                                   if iid not in set(batch)])
                save_state(state_path, runtime, state_lock)
                continue

        save_state(state_path, runtime, state_lock)
        terminal = ((case_root / "pipeline.done").exists()
                    or (case_root / "pipeline.failed").exists())
        if (terminal or len(selected) >= len(ids)) and not pending:
            break
        stop_event.wait(max(args.poll, 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-root", required=True)
    parser.add_argument("--selection", required=True)
    parser.add_argument("--predictions", required=True,
                        help="增量单探针预测文件，同时供官方评测器和看板读取")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--model-name", required=True)
    parser.add_argument("--gen-model", default="default")
    parser.add_argument("--select-batch", type=int, default=8)
    parser.add_argument("--select-jobs", type=int, default=4)
    parser.add_argument("--select-timeout", type=int, default=300)
    parser.add_argument("--batch", type=int, default=8, help="官方评测每批实例数")
    parser.add_argument("--max-wait", type=int, default=60, help="最早待评测实例等待秒数")
    parser.add_argument("--poll", type=int, default=15)
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=1800)
    parser.add_argument("--max-eval-attempts", type=int, default=2)
    args = parser.parse_args()

    case_root = Path(args.case_root).resolve()
    selection_path = Path(args.selection).resolve()
    predictions_path = Path(args.predictions).resolve()
    select_log = case_root / "stream-select-eval.select.log"
    eval_log = case_root / "stream-select-eval.eval.log"
    state_path = case_root / "stream-select-eval.state.json"
    batch_out = case_root / ".stream-select-batch.jsonl"

    ids = load_ids(case_root)
    tasks_path = ensure_safe_tasks(case_root, ids)
    existing_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    runtime = {
        "case_root": str(case_root),
        "selection": str(selection_path),
        "predictions": str(predictions_path),
        "run_id": args.run_id,
        "model_name": args.model_name,
        "selected": 0,
        "total": len(ids),
        "pending_eval": 0,
        "running_eval": False,
        "eval_attempts": existing_state.get("eval_attempts") or {},
        "select_failures": existing_state.get("select_failures") or {},
    }
    state_lock = threading.Lock()
    stop_event = threading.Event()

    sync_predictions(selection_path, predictions_path, args.model_name)
    print(time.strftime("%F %T"), "stream-select-eval start", len(ids), "instances",
          flush=True)
    eval_thread = threading.Thread(
        target=run_eval_worker,
        args=(args, case_root, selection_path, predictions_path, ids, eval_log,
              runtime, state_lock, state_path, stop_event),
        name="stream-eval",
    )
    eval_thread.start()
    run_selection_worker(
        args, case_root, selection_path, predictions_path, tasks_path, ids,
        select_log, batch_out, runtime, state_lock, state_path, stop_event,
    )
    eval_thread.join()
    save_state(state_path, runtime, state_lock)
    print(time.strftime("%F %T"), "stream-select-eval stop", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
