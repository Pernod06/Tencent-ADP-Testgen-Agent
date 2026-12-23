#!/usr/bin/env python3
"""按 select 机制从已提交的探针里挑一条，重新收集测试补丁。

生成产物原样保留：探针源码、行为清单、原版与候选修复两侧的执行状态都在 state.json 里。
这里只做挑选和重新收补丁，不重跑生成，也不读官方评测产物——参考修复的行为对挑选器不可见。

官方判定只看一件事：提交的探针在修复前失败、在参考修复后通过，并且没有探针在参考修复后
仍然失败。多提交一条探针就多一次违反后一半的风险，所以这里每题只留一条。
"""

import argparse
import fcntl
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from unidiff import PatchSet

BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
sys.path.insert(0, str(BENCHMARK))

from patch_guard import (definition_source, git, probe_functions,  # noqa: E402
                         remove_test_functions, require_new_test_files, test_patch)
from runner import failure_sections, match_patch_tests  # noqa: E402

DENIED_TOOLS = (
    "Bash", "Read", "Glob", "Grep", "Edit", "Write", "Agent", "WebFetch", "WebSearch",
    "Skill", "Workflow", "Monitor", "TaskCreate", "TaskGet", "TaskUpdate", "TaskList",
    "TaskStop", "TaskOutput", "SendMessage", "SendUserMessage", "EnterPlanMode",
    "ExitPlanMode", "AskUserQuestion", "AskUserForStructuredInput", "StructuredOutput",
    "Compact", "ToolSearch", "DeferExecuteTool", "PowerShell", "NotebookEdit",
    "ComputerUse", "CronCreate", "CronDelete", "CronList", "TeamCreate", "TeamDelete",
    "MessageColleague", "SpeakInChannel", "ManageColleague", "CreateColleague",
    "CreateChannel", "ManageChannel", "EnterWorktree", "LeaveWorktree",
    "ListMcpResources", "ReadMcpResource", "WaitForMcpServers", "ImageGen", "ImageEdit",
    "VideoGen", "AudioTranscribe", "ViewImage", "LibraryUpload", "Artifact",
    "ArtifactControl", "ReportFindings", "LSP", "REPL", "Mods", "Component",
)
APPEND_PROMPT = (
    "只做文本判断：不要调用任何工具，不要读写文件，不要联网，不要查看参考补丁或官方评测产物。"
)
SELECT_RE = re.compile(r"SELECTED\s*[:：]\s*\[?\s*(\d+)")
# 模型偶尔把编号写成「候选 3」或「编号：3」，两种写法都认。
ALT_SELECT_RES = (re.compile(r"候选\s*(\d+)"), re.compile(r"编号\s*[:：]\s*(\d+)"))
SOURCE_LIMIT = 3000
EVIDENCE_LIMIT = 900


def load_tasks(dataset):
    return {task["instance_id"]: task for task in json.loads(Path(dataset).read_text())}


def load_candidates(case, state):
    """按文件里的出现顺序列出候选探针，附上源码与清单断言。

    只有本地跑出执行状态的探针才进候选：state.json 里的 test_names 是原版侧实际收集到的
    探针，没有本地证据的题目保持原补丁不动。
    """
    patch = state.get("patch") or ""
    if not patch:
        return []
    buggy = case / "buggy"
    functions = probe_functions(buggy, patch)
    name_matches = match_patch_tests(functions, state.get("test_names") or [])
    if not name_matches:
        return []
    # state.json 里的 test_names 有时存的是补丁函数 ID，有时存的是运行器测试 ID。
    # 两侧状态和失败段都按运行器 ID 记录，所以先按原版、候选版的键把函数 ID 还原成运行器 ID。
    runner_by_function = {}
    for source in (state.get("pre_probe_status") or {}, state.get("post_probe_status") or {},
                   name_matches):
        for test_id, function_id in match_patch_tests(functions, source).items():
            runner_by_function.setdefault(function_id, test_id)
    by_function = {function_id: runner_by_function.get(function_id, test_id)
                   for test_id, function_id in name_matches.items()}
    manifest = state.get("grounding_manifest") or {}
    behaviors = {item.get("id"): item for item in manifest.get("behaviors") or []}
    checks = {item.get("test"): item.get("checks") or [] for item in manifest.get("probes") or []}
    evidence = failure_sections(state.get("pre_output"), set(by_function.values()))
    sources = {}
    candidates = []
    for function_id, (path, node, _scope, _added) in functions.items():
        name = by_function.get(function_id)
        if name is None:
            continue
        if path not in sources:
            sources[path] = path.read_bytes().decode("utf-8")
        candidates.append({
            "name": name,
            "function_id": function_id,
            "lineno": node.lineno,
            "source": definition_source(sources[path], node)[:SOURCE_LIMIT],
            "checks": checks.get(function_id, []),
            "behaviors": behaviors,
            "pre": (state.get("pre_probe_status") or {}).get(name),
            "post": (state.get("post_probe_status") or {}).get(name),
            "evidence": (evidence.get(name) or "")[:EVIDENCE_LIMIT],
        })
    candidates.sort(key=lambda item: item["lineno"])
    return candidates


def describe_checks(candidate):
    lines = []
    for check in candidate["checks"]:
        behavior = candidate["behaviors"].get(check.get("behavior"), {})
        trigger = "；".join(check.get("trigger") or [])
        lines.append(
            f"- 行为 {check.get('behavior')}｜issue 依据：「{behavior.get('issue', '未记录')}」\n"
            f"  触发：{trigger}\n"
            f"  断言：{check.get('assertion')}\n"
            f"  推导依据：{behavior.get('basis', '未记录')}"
        )
    return "\n".join(lines) or "- 清单里没有登记这条探针的断言"


def build_prompt(issue, candidates, with_evidence=False):
    blocks = []
    for index, candidate in enumerate(candidates, start=1):
        block = (
            f"### 候选 {index}：{candidate['function_id']}\n"
            f"```python\n{candidate['source']}\n```\n"
            f"清单登记的断言：\n{describe_checks(candidate)}"
        )
        if with_evidence and candidate.get("evidence"):
            block += f"\n原版失败证据：\n```\n{candidate['evidence']}\n```"
        blocks.append(block)
    criteria = """## 挑选判据（按重要性排序）
1. 断言的行为必须完全由 issue 约定支撑。issue 没有提到的实现细节不能作为断言依据，
   例如查询次数、SQL 文本、内部调用次数、异常文案的片段、未约定的顺序或格式、缓存与性能。
2. 不能断言 issue 要求改变的旧行为。
3. 不能依赖 issue 之外的行为：同文件其他既有测试的约定、仓库其他模块的现状，
   以及参考修复可能顺手改掉的东西。
4. 越窄越直接越好：只断言 issue 描述的公开可观察结果，不夹带额外断言，
   不额外构造 issue 没提的场景。
5. 触发路径必须是 issue 描述的场景本身。"""
    if with_evidence:
        criteria += """
6. 原版失败要能说明 issue 描述的缺陷。探针自身装配或数据有问题时（唯一约束冲突、
   夹具缺失、收集失败、与 issue 无关的异常），换一种正确的修复也可能让它继续报错，
   这类探针不要选。"""
    return f"""你在为一个软件缺陷评测任务挑选唯一一条要提交的测试用例。

## 评测规则
提交的测试补丁会在「修复前代码」和「官方参考修复后的代码」上各跑一次。
只有当这条用例在修复前失败、在参考修复后通过时，这一题才算成功。
只要它在参考修复后仍然失败，或者修复前后都通过，这一题就判失败。
你看不到参考修复，所以要挑「任何符合 issue 的正确修复都会让它通过」的那一条。

## issue 原文
{issue}

## 候选用例
下面每一条都已经在修复前失败、在我们自己的候选修复后通过。
{chr(10).join(blocks)}

{criteria}

## 输出
只输出两行，不要输出别的内容：
SELECTED: <候选编号>
REASON: <一句话说明为什么它最稳>
"""


def parse_result(stdout):
    """CodeBuddy 的 json 输出是一个事件数组，取 result 文本。

    result 事件偶尔为空（例如模型把回答只写进了 assistant 消息），这时退回 assistant 文本。
    """
    text = stdout.strip()
    try:
        events = json.loads(text)
    except json.JSONDecodeError:
        events = []
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    if isinstance(events, dict):
        events = [events]
    assistant = []
    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result" and event.get("result"):
            return event["result"]
        if event.get("type") == "message" and event.get("role") == "assistant":
            for block in event.get("content") or []:
                if block.get("type") in {"output_text", "text"} and block.get("text"):
                    assistant.append(block["text"])
    return "\n".join(reversed(assistant))


def call_model(prompt, model, timeout):
    """跑一次无工具的 CodeBuddy 会话，返回回答文本。

    输出必须落到文件：走管道时 node 会在退出前丢掉还没刷完的 stdout，
    提示词回显一长，JSON 就会被截断，解析不出 result 事件。
    """
    command = [
        "codebuddy", "-p", prompt,
        "--permission-mode", "bypassPermissions",
        "--model", model,
        "--tools", "", "--allowedTools", "",
        "--disallowedTools", ",".join(DENIED_TOOLS),
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--settings", '{"alwaysThinkingEnabled": false}',
        "--append-system-prompt", APPEND_PROMPT,
        "--no-session-persistence", "--output-format", "json",
    ]
    with tempfile.TemporaryDirectory(prefix="swt-select-call-") as scratch:
        out_path = Path(scratch) / "stdout.json"
        err_path = Path(scratch) / "stderr.txt"
        with out_path.open("w", encoding="utf-8") as out, err_path.open("w", encoding="utf-8") as err:
            subprocess.run(command, cwd="/tmp", stdout=out, stderr=err, timeout=timeout)
        return parse_result(out_path.read_text(encoding="utf-8", errors="replace"))


def single_choice(issue, candidates, model, timeout, with_evidence, retries=1):
    """跑一次挑选，返回 (候选下标或 None, 回答文本, 错误)。"""
    prompt = build_prompt(issue, candidates, with_evidence)
    text, last_error = "", ""
    for attempt in range(retries + 1):
        try:
            text = call_model(prompt, model, timeout)
        except (subprocess.TimeoutExpired, OSError) as error:
            text = f""
            last_error = f"{type(error).__name__}"
        else:
            last_error = ""
        index = parse_choice(text, len(candidates))
        if index is not None:
            return index, text, last_error
        time.sleep(2)
    return None, text, last_error


def choose(issue, candidates, model, timeout, with_evidence=False, votes=1, seed="",
           retries=1):
    """让模型挑一条；多次投票时打乱候选顺序再取多数，解析不出编号时按断言最少兜底。

    不打乱顺序时模型压倒性地选文件里的第一条，打乱顺序可以把位置偏置换成真实判别。
    """
    picks, texts, errors = [], [], []
    for vote in range(max(1, votes)):
        order = list(range(len(candidates)))
        if vote:
            random.Random(f"{seed}-{vote}").shuffle(order)
        shuffled = [candidates[index] for index in order]
        index, text, error = single_choice(issue, shuffled, model, timeout,
                                           with_evidence, retries)
        texts.append((text or "")[:400])
        errors.append(error)
        if index is not None:
            picks.append(order[index])
    joined = "\n---\n".join(texts)[:800]
    errors = ";".join(sorted({item for item in errors if item}))
    if picks:
        counts = Counter(picks)
        best = max(counts.values())
        winners = [index for index, count in counts.items() if count == best]
        chosen = picks[0] if picks[0] in winners else winners[0]
        reason = ""
        for line in texts[0].splitlines():
            if line.strip().upper().startswith("REASON"):
                reason = line.split(":", 1)[-1].split("：", 1)[-1].strip()
                break
        detail = f"（投票 {counts[chosen]}/{len(picks)}）" if len(picks) > 1 else ""
        return chosen, "llm", (reason or texts[0].strip()[:200]) + detail, errors, joined
    fallback = min(range(len(candidates)),
                   key=lambda i: (len(candidates[i]["checks"]), candidates[i]["lineno"]))
    return fallback, "fallback", "模型没有给出可解析的编号，按断言最少兜底", errors, joined


def parse_choice(text, count):
    """从模型回答里取出候选编号，越界或缺失时返回 None。"""
    for pattern in (SELECT_RE, *ALT_SELECT_RES):
        for match in pattern.finditer(text or ""):
            value = int(match.group(1))
            if 1 <= value <= count:
                return value - 1
    return None


def rebuild_patch(case, state, keep_function_id):
    """在临时仓库里只保留选中的探针，重新收集测试补丁。

    生成目录的 buggy 工作区保持原样：补丁在临时仓库里重收，v11 的产物不受影响。
    """
    patch = state["patch"]
    files = [file.path for file in PatchSet(patch)]
    scratch = Path(tempfile.mkdtemp(prefix="swt-select-"))
    try:
        git(scratch, "init", "-q")
        git(scratch, "config", "user.email", "select@local")
        git(scratch, "config", "user.name", "select")
        git(scratch, "commit", "-q", "--allow-empty", "-m", "base")
        for relative in files:
            source = case / "buggy" / relative
            target = scratch / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
        functions = probe_functions(scratch, patch)
        if keep_function_id not in functions:
            raise ValueError(f"临时仓库里找不到 {keep_function_id}")
        remove_test_functions((functions[fid] for fid in functions if fid != keep_function_id),
                              repo=scratch)
        selected = test_patch(scratch)
        require_new_test_files(selected)
        kept = list(probe_functions(scratch, selected))
        if kept != [keep_function_id]:
            raise ValueError(f"剩余探针与选择不一致：{kept}")
        return selected
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def process(instance_id, case, task, model, timeout, dry_run, with_evidence, votes):
    state = json.loads((case / "state.json").read_text())
    record = {"instance_id": instance_id, "method": "keep", "selected": None,
              "reason": "", "candidates": [], "patch": state.get("patch") or ""}
    candidates = load_candidates(case, state)
    record["candidates"] = [item["function_id"] for item in candidates]
    if len(candidates) < 2:
        record["reason"] = ("没有本地执行证据，保持原补丁" if not candidates
                            else "只有一条探针，无需挑选")
        return record
    if dry_run:
        record["method"] = "dry-run"
        record["reason"] = build_prompt(task["problem_statement"], candidates,
                                        with_evidence)[:400]
        return record
    index, method, reason, error, model_text = choose(
        task["problem_statement"], candidates, model, timeout, with_evidence, votes,
        instance_id)
    chosen = candidates[index]
    record.update(method=method, selected=chosen["function_id"], reason=reason,
                  error=error, prompt_candidates=len(candidates), model_text=model_text)
    record["patch"] = rebuild_patch(case, state, chosen["function_id"])
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-root", required=True)
    parser.add_argument("--dataset", default=str(WORK / "official-verified-eval.json"))
    parser.add_argument("--out", required=True, help="挑选后的预测文件")
    parser.add_argument("--selection", help="挑选记录，默认写在预测文件旁边")
    parser.add_argument("--model", default="default")
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--only", nargs="*", help="只处理这些实例")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--dry-run", action="store_true", help="只组装提示词，不调用模型")
    parser.add_argument("--evidence", action="store_true",
                        help="把每条探针在原版上的失败段一起喂给挑选器")
    parser.add_argument("--votes", type=int, default=1,
                        help="打乱候选顺序多次采样，取多数票")
    parser.add_argument("--model-name", default="Tencent ADP")
    args = parser.parse_args()

    case_root = Path(args.case_root).resolve()
    out_path = Path(args.out).resolve()
    selection_path = (Path(args.selection).resolve() if args.selection
                      else out_path.with_name(out_path.stem + ".selection.json"))
    # 增量选择与最终全量汇总可能同时读写同一份 selection 记录，串行化后
    # 后启动的一侧会读到已经落盘的挑选结果并跳过，避免旧记录覆盖新记录。
    lock_file = open(selection_path.with_name(selection_path.name + ".lock"),
                     "a+", encoding="utf-8")
    fcntl.flock(lock_file, fcntl.LOCK_EX)
    tasks = load_tasks(args.dataset)
    instances = [d for d in sorted(case_root.iterdir())
                 if d.is_dir() and "__" in d.name and (d / "state.json").exists()]
    if args.only:
        wanted = set(args.only)
        instances = [d for d in instances if d.name in wanted]
    if args.limit:
        instances = instances[: args.limit]

    records = {}
    if selection_path.exists():
        records = json.loads(selection_path.read_text())
    pending = [d for d in instances
               if not (records.get(d.name, {}).get("method") in {"llm", "fallback", "keep"}
                       and records[d.name].get("patch"))]
    print(f"共 {len(instances)} 题，待挑选 {len(pending)} 题", flush=True)

    done = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(process, d.name, d, tasks[d.name], args.model,
                               args.timeout, args.dry_run, args.evidence,
                               args.votes): d.name for d in pending}
        for future in as_completed(futures):
            instance_id = futures[future]
            try:
                records[instance_id] = future.result()
            except Exception as error:  # 单题失败不影响整轮，保留原补丁
                state = json.loads((case_root / instance_id / "state.json").read_text())
                records[instance_id] = {
                    "instance_id": instance_id, "method": "error",
                    "reason": f"{type(error).__name__}: {error}",
                    "selected": None, "candidates": [],
                    "patch": state.get("patch") or "",
                }
            done += 1
            if done % 20 == 0:
                print(f"  已完成 {done}/{len(pending)}", flush=True)
                selection_path.write_text(json.dumps(records, ensure_ascii=False, indent=2))

    selection_path.write_text(json.dumps(records, ensure_ascii=False, indent=2))
    rows = []
    for d in instances:
        record = records[d.name]
        rows.append({"instance_id": d.name,
                     "model_name_or_path": args.model_name,
                     "model_patch": record["patch"]})
    out_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                        encoding="utf-8")
    methods = {}
    for record in records.values():
        methods[record["method"]] = methods.get(record["method"], 0) + 1
    print(f"挑选记录 {selection_path}\n预测文件 {out_path}\n方法分布 {methods}", flush=True)
    fcntl.flock(lock_file, fcntl.LOCK_UN)
    lock_file.close()


if __name__ == "__main__":
    sys.exit(main())
