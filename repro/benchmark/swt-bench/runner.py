#!/usr/bin/env python3
"""运行 SWT-Bench 的 issue 测试生成与候选修复差分。"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from functools import cache
from hashlib import sha256
from pathlib import Path

import pyarrow.parquet as parquet
from unidiff import PatchSet


BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
CASE_ROOT = Path(os.environ.get("SWT_CASE_ROOT", str(WORK / "issue-skill-django20"))).resolve()
UPSTREAM = WORK / "upstream"
RUNTIME_DATA = WORK / "verified-zsp.parquet"
RUNTIME_COLUMNS = ("instance_id", "repo", "base_commit", "version", "environment_setup_commit")
VALIDATION_PROTOCOL = "issue-first-frozen-fix-v1"
GEN_MODEL = os.environ.get("SWT_GEN_MODEL", "default")
RUN_NAME = os.environ.get("SWT_RUN_NAME", f"{GEN_MODEL}-short")
MODEL = f"tencent-adp-{RUN_NAME}"
GEN_TIMEOUT_VALUE = os.environ.get("SWT_GEN_TIMEOUT")
PRUNE_TIMEOUT = int(os.environ.get("SWT_PRUNE_TIMEOUT", "3600"))
GEN_TIMEOUT = int(GEN_TIMEOUT_VALUE) if GEN_TIMEOUT_VALUE else None
# 与官方 src.main 的 --timeout 默认值保持一致；astropy/matplotlib 这类需要
# 在容器内重新编译 C 扩展的仓库，900 秒不够完成安装。
EVAL_TIMEOUT = int(os.environ.get("SWT_EVAL_TIMEOUT", "3600"))
MAX_ATTEMPTS = 3
# 格式性拒绝的修复轮上限，按题计数。修复轮只改清单和必要的探针代码，不消耗生成轮次。
MAX_REPAIRS = int(os.environ.get("SWT_MAX_REPAIRS", "3"))
# 候选修复的重试上限。修复结果只作执行反馈，不参与探针的提交门禁。
MAX_FIX_ATTEMPTS = int(os.environ.get("SWT_MAX_FIX_ATTEMPTS", "2"))
# 候选修复下仍未通过的探针每轮剪一次，剪完在缩减后的补丁上重跑两侧再判。
MAX_TRIMS = int(os.environ.get("SWT_MAX_TRIMS", "2"))
FAILED_STATUSES = {"FAILED", "ERROR"}
ALLOWED_TOOLS = ("Bash", "Read", "Glob", "Grep", "Edit", "Write")
# --tools 已把模型可见的工具限制在上面六个。这里再显式拒绝联网、委派和调度类工具，
# 某个版本忽略 --tools 时也不至于把整轮生成带偏。
DENIED_TOOLS = (
    "Agent", "WebFetch", "WebSearch", "Skill", "Workflow", "Monitor", "TaskCreate", "TaskGet",
    "TaskUpdate", "TaskList", "TaskStop", "TaskOutput", "SendMessage", "SendUserMessage",
    "EnterPlanMode", "ExitPlanMode", "AskUserQuestion", "AskUserForStructuredInput",
    "StructuredOutput", "Compact", "ToolSearch", "DeferExecuteTool", "PowerShell",
    "NotebookEdit", "ComputerUse", "CronCreate", "CronDelete", "CronList", "TeamCreate",
    "TeamDelete", "MessageColleague", "SpeakInChannel", "ManageColleague", "CreateColleague",
    "CreateChannel", "ManageChannel", "EnterWorktree", "LeaveWorktree", "ListMcpResources",
    "ReadMcpResource", "WaitForMcpServers", "ImageGen", "ImageEdit", "VideoGen",
    "AudioTranscribe", "ViewImage", "LibraryUpload", "Artifact", "ArtifactControl",
    "ReportFindings", "LSP", "REPL", "Mods", "Component",
)
CONTAINER_ENABLED = os.environ.get("SWT_AGENT_CONTAINER", "1") != "0"
ALLOW_HOST_FALLBACK = os.environ.get("SWT_ALLOW_HOST_FALLBACK", "0") == "1"
PRUNE_INSTANCE_IMAGE = os.environ.get("SWT_PRUNE_INSTANCE_IMAGE", "0") == "1"
GEN_SETTINGS = json.dumps({"alwaysThinkingEnabled": False,
                           "permissions": {"allow": [
                               "Bash", "Read", "Glob", "Grep", "Edit", "Write",
                           ]}})
GEN_APPEND_PROMPT = (
    "Only Bash, Read, Glob, Grep, Edit and Write are registered. "
    "Batch inspection, edits and test runs into as few Bash calls as possible. "
    "Use Bash only inside the checkout for narrow inspection and focused test execution. "
    "Do not access the network or paths outside the checkout. "
    "Keep reasoning brief. Search using narrow relative paths inside the checkout. "
    "Access only this checkout. Do not look up reference patches or official evaluation artifacts. "
    "The caller still performs the frozen differential screening."
)
CONTAINER_APPEND_PROMPT = (
    " 仓库在 /testbed，依赖已装在 conda 环境里，PATH 已指向它，可以直接运行测试。"
    "可以临时修改生产代码验证修复后探针通过，验证完不必还原，调用方会还原所有非测试改动。"
)
# 验证阶段只跑目标测试。整文件或整模块的测试运行是生成会话里最大的时间开销，
# 开关关闭时复现 v9 基线的提示词。
FOCUSED_TEST_HINT = os.environ.get("SWT_FOCUSED_TEST_HINT", "1") != "0"
TEST_APPEND_PROMPT = (
    " Once the issue and nearby tests give you a test file, trigger and expected result, write the "
    "first probe for that public behavior, then run that target test against the original checkout. "
    "For a complement query, use the same fixture and a known-good positive query to compute "
    "the expected members in the probe before invoking the operation under test. "
    "Use collection errors, failures and tracebacks to revise the probe. "
    + ("When you verify, run only that one test: narrow it with -k, a node id or the test class, "
       "never the whole file or module. Widen the scope only to confirm neighbouring tests still pass. "
       if FOCUSED_TEST_HINT else "")
    + "Leave final pass/fail screening to the caller."
)

sys.path.insert(0, str(UPSTREAM))
sys.path.insert(0, str(UPSTREAM / "src"))
sys.path.insert(0, str(BENCHMARK))
os.environ["PYTHONPATH"] = str(UPSTREAM / "src")

from src.exec_spec import make_exec_spec
from src.grading import get_logs_eval
from src.utils import get_test_directives
from run_evaluation import run_eval_exec_spec, test_directive_id
from agent_sandbox import isolated_codebuddy
from django_log_parser import BROKEN_RUN_MARKERS
from django_log_parser import read_log_statuses as read_django_log_statuses
from issue_guidance import method_section
from patch_guard import (definition_source, git, is_test_path, probe_functions,
                         remove_test_functions, require_new_test_files,
                         revert_non_test_changes, test_patch)
import probe_grounding
from agent_container import CODEBUDDY_ENTRY, INFERENCE_TIMEOUT, NODE_PATH, AgentContainer


@cache
def runtime_instances():
    """只读取容器运行所需的元数据列，参考补丁和评测标签由评分入口读取。"""
    rows = parquet.read_table(RUNTIME_DATA, columns=list(RUNTIME_COLUMNS)).to_pylist()
    return {row["instance_id"]: row for row in rows}


def read_log_statuses(log_path, repo="django/django"):
    """解析本地日志，保留基线检查所需的测试身份。

    官方 parser 会把 pip 安装行误当成测试用例，并在状态缺失时把
    `None -> PASSED` 计入 `FAIL_TO_PASS`。Django 用按行解析的
    `django_log_parser` 修正这两点。SymPy 按文件区分同名测试。
    """
    if repo == "django/django":
        return read_django_log_statuses(log_path)
    if repo == "sympy/sympy":
        return read_sympy_log_statuses(log_path)
    statuses, _ = get_logs_eval(log_path, repo, "unit_test")
    return statuses


SYMPY_FILE_RE = re.compile(r"^(?P<path>\S+\.py)\[\d+\](?:\s|$)")
SYMPY_STATUS_RE = re.compile(r"^(?P<name>test_\S+)\s+(?P<status>ok|E|F)(?:\s|$)")
SYMPY_HEADER_RE = re.compile(r"^_*\s*(?P<path>\S+\.py)::?(?P<name>test\w*)\s*_*\s*$")
SYMPY_STATUS = {"ok": "PASSED", "E": "ERROR", "F": "FAILED"}


def read_sympy_log_statuses(log_path):
    statuses = {}
    current_file = None
    for line in Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = ANSI_RE.sub("", line)
        if header := SYMPY_FILE_RE.match(line):
            current_file = header["path"]
            continue
        if current_file and (record := SYMPY_STATUS_RE.match(line)):
            statuses[f"{current_file}::{record['name']}"] = SYMPY_STATUS[record["status"]]
        if failure := SYMPY_HEADER_RE.fullmatch(line):
            statuses.setdefault(f"{failure['path']}::{failure['name']}", "FAILED")
    return statuses


def codebuddy(prompt, cwd, stage, case, attempt, container=None):
    """流式落盘 CodeBuddy 输出；容器可用时在容器里跑，否则退回宿主沙箱。"""
    system_prompt = GEN_APPEND_PROMPT + (TEST_APPEND_PROMPT if stage != "fix" else "")
    if container is not None:
        system_prompt += CONTAINER_APPEND_PROMPT
    flags = [
        "--model", GEN_MODEL, "--tools", ",".join(ALLOWED_TOOLS),
        "--allowedTools", ",".join(ALLOWED_TOOLS),
        "--disallowedTools", ",".join(DENIED_TOOLS), "--strict-mcp-config",
        "--mcp-config", '{"mcpServers":{}}',
        "--settings", GEN_SETTINGS, "--append-system-prompt", system_prompt,
        "--no-session-persistence", "--output-format", "stream-json", "--verbose",
    ]
    stream = case / f"generate-{attempt}.stream.jsonl"
    stderr = case / f"generate-{attempt}.stderr.log"
    if container is not None:
        command = [NODE_PATH, CODEBUDDY_ENTRY, "-p", prompt,
                   "--permission-mode", "bypassPermissions", *flags]
    else:
        command = ["codebuddy", "-p", "--permission-mode", "acceptEdits", *flags]
    meta = {"stage": stage, "model": GEN_MODEL, "command": command,
            "mode": "container" if container is not None else "host"}
    (case / f"generate-{attempt}.meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = []
    result = None
    tools_used = set()
    started = time.monotonic()
    if container is not None:
        termination, _ = container.run(command, stream, stderr,
                                       timeout=GEN_TIMEOUT or INFERENCE_TIMEOUT)
    else:
        with (
            isolated_codebuddy(command, cwd) as (sandbox, sandbox_env),
            stream.open("w", encoding="utf-8") as out,
            stderr.open("w", encoding="utf-8") as err,
        ):
            proc = subprocess.Popen(sandbox, cwd="/", env=sandbox_env, text=True,
                                    stdin=subprocess.PIPE, stdout=out, stderr=err)
            try:
                proc.communicate(prompt, timeout=GEN_TIMEOUT)
                termination = f"exit:{proc.returncode}"
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                termination = "wall_timeout"
    for line in stream.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "result":
            result = event
        elif event.get("type") == "assistant":
            for block in event.get("message", {}).get("content", []):
                if block.get("type") == "text":
                    summary.append(block.get("text") or "")
                elif block.get("type") == "tool_use":
                    tools_used.add(block.get("name"))
    unexpected = sorted(tools_used - set(ALLOWED_TOOLS))
    if unexpected:
        print(f"CodeBuddy 调用了白名单外的工具：{unexpected}", flush=True)
    meta.update(termination=termination, elapsed_s=round(time.monotonic() - started, 1),
                tools_used=sorted(tools_used), unexpected_tools=unexpected, result=result)
    (case / f"generate-{attempt}.meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    stderr_text = stderr.read_text(encoding="utf-8", errors="replace")
    if stderr_text.startswith("bwrap:"):
        raise RuntimeError(f"CodeBuddy 隔离环境启动失败，详见 {stderr}")
    if result and result.get("is_error") and any(
        "Authentication required" in part for part in summary
    ):
        raise RuntimeError("隔离环境缺少 CodeBuddy 个人凭证，请配置 CODEBUDDY_API_KEY 或 CODEBUDDY_AUTH_TOKEN")
    return {
        "text": "\n".join(summary),
        "stderr": stderr_text,
        "termination": termination,
    }


def checkout(task, dst):
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    git(dst, "init", "-q")
    git(dst, "fetch", "-q", "--no-tags", "--depth", "1",
        f'https://github.com/{task["repo"]}.git', task["base_commit"], timeout=600)
    git(dst, "checkout", "-q", "--detach", "FETCH_HEAD")


@contextmanager
def agent_container_for(instance, case):
    """按需启动评测容器；关闭时返回 None，启动失败默认 fail closed。"""
    if not CONTAINER_ENABLED:
        yield None
        return
    container = AgentContainer(instance, case / "agent")
    try:
        container.start()
    except Exception as error:
        print(f"容器内 CodeBuddy 不可用：{type(error).__name__}: {error}", flush=True)
        container.close()
        if not ALLOW_HOST_FALLBACK:
            raise RuntimeError(
                f"容器启动失败，已禁止回退到宿主环境：{type(error).__name__}: {error}"
            ) from error
        yield None
        return
    try:
        yield container
    finally:
        container.close()


def prompt_fix_issue_only(task, environment="host"):
    """候选修复只看 issue。

    修复阶段拿不到探针、探针日志和上一轮修复，写出的补丁只反映 issue 要求的行为。
    修复结果只作执行反馈，不参与探针的提交门禁。
    """
    runtime = (
        "## 执行环境\n"
        "仓库在 /testbed，依赖已装在 conda 环境里，PATH 已指向它，可以直接运行仓库里已有的测试。\n"
        if environment == "container" else ""
    )
    return f"""你在 {task["repo"]} 的修复前源码中工作。下面是一个真实 issue，请实现一个最小修复。

先用一句话写下 issue 要求的行为契约，再动手修改。
只改生产代码，不改测试、文档、配置或依赖。修复要覆盖 issue 描述的场景，遵循仓库既有约定和风格。
只修复 issue 描述的行为。issue 没有描述的缺陷、重构、格式化和无关清理一律不改，
改动范围限于让 issue 描述的行为成立所必需的代码。
不要写测试，不要输出补丁文本，直接编辑文件。完成后用一句话说明改了哪里、为什么。
不要查找参考补丁或官方评测产物。

{method_section("候选修复先核对抛错点")}

定位到错误分支或直接输入后写出最小修复。改完就停。
{runtime}
<issue>
{task["problem_statement"]}
</issue>

任务 ID：{task["instance_id"]}
"""


def prompt_fix_retry(task, evidence, previous_fix, environment="host"):
    """重试候选修复：带上探针在上一版修复下的执行结果。"""
    runtime = (
        "## 执行环境\n"
        "仓库在 /testbed，依赖已装在 conda 环境里，PATH 已指向它，直接运行测试。\n"
        "探针已经应用在工作区里，改完直接运行它们确认转绿。\n"
        if environment == "container" else ""
    )
    return f"""你在 {task["repo"]} 的修复前源码中工作。下面是一个真实 issue，请实现一个最小修复。

上一版候选修复没有让探针转绿，本工作区从原版重新开始。根据探针的实际失败语句修正方案，直接写出完整修复。
<previous_fix>
{previous_fix[:6000]}
</previous_fix>

只改生产代码，不改测试、文档、配置或依赖。修复要覆盖 issue 描述的场景，遵循仓库既有约定和风格。
只修复 issue 描述的行为。issue 没有描述的缺陷、重构、格式化和无关清理一律不改。
不要写测试，不要输出补丁文本，直接编辑文件。完成后用一句话说明改了哪里、为什么。
不要查找参考补丁或官方评测产物。

{method_section("候选修复先核对抛错点")}
{runtime}
<local_evidence>
{evidence}
</local_evidence>

<issue>
{task["problem_statement"]}
</issue>

任务 ID：{task["instance_id"]}
"""


def collect_code_patch(repo):
    """收集候选修复，只保留非测试的 Python 源文件。"""
    git(repo, "add", "-A", "--")
    out = git(repo, "diff", "--cached", "--no-renames", "--name-status", "-z")
    fields = out.rstrip("\0").split("\0") if out else []
    keep = []
    for _, name in zip(fields[::2], fields[1::2]):
        if name.endswith(".py") and not is_test_path(name):
            keep.append(name)
    if not keep:
        return ""
    return git(repo, "diff", "--cached", "--no-ext-diff", "--no-color", "--no-renames", "--", *keep)


def apply_test_patch(repo, patch):
    """把冻结的测试补丁应用到工作区，失败时保持原样。"""
    if not patch:
        return False
    with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False) as stream:
        stream.write(patch)
    try:
        git(repo, "apply", stream.name)
        return True
    except RuntimeError as error:
        print(f"测试补丁无法应用到修复工作区：{error}", flush=True)
        return False
    finally:
        Path(stream.name).unlink(missing_ok=True)


def code_patch_from_diff(diff):
    """从容器补丁里只保留非测试的 Python 源文件。"""
    files = [file for file in PatchSet(diff)
             if file.path.endswith(".py") and not is_test_path(file.path)]
    return "".join(str(file) for file in files)


def generate_candidate_fix(task, instance, case, state, save, container=None, retry=False):
    """候选修复：首版只看 issue；探针没转绿时带执行结果重试。

    修复结果只作执行反馈，探针的提交门禁只看原版侧证据，不依赖修复是否正确。
    """
    attempt = state.get("fix_attempts", 0) + 1
    environment = "container" if container is not None else "host"
    if retry:
        evidence = fix_evidence(state)
        (case / f"fix-evidence-{attempt}.txt").write_text(evidence, encoding="utf-8")
        prompt = prompt_fix_retry(task, evidence, state.get("candidate_fix", ""), environment)
        label = f"fix-retry-{attempt}"
    else:
        prompt = prompt_fix_issue_only(task, environment)
        label = "fix"
    print(task["instance_id"], label, state.get("route_reason", ""), flush=True)
    if container is not None:
        # 首版不装测试补丁，修复阶段看不到探针；重试时才把探针装进工作区。
        container.reset_repo(state.get("patch", "") if retry else "")
        p = codebuddy(prompt, None, "fix", case, 0 if not retry else f"retry-{attempt}",
                      container=container)
        fix = code_patch_from_diff(container.diff())
    else:
        fixed = case / f"fix_ws{attempt}"
        checkout(task, fixed)
        if retry:
            apply_test_patch(fixed, state.get("patch", ""))
        p = codebuddy(prompt, fixed, "fix", case, 0 if not retry else f"retry-{attempt}")
        fix = collect_code_patch(fixed)
    (case / f"generate-fix-{attempt}.log").write_text(
        p["text"] + "\n" + p["stderr"], encoding="utf-8")
    state.update(fix_attempts=attempt, fix_termination=p["termination"], candidate_fix=fix)
    if not retry:
        state["route_reason"] = "已按 issue 生成候选修复" if fix else "候选修复未写出补丁"
    else:
        state["route_reason"] = "已按执行结果重试候选修复" if fix else "重试未写出候选修复"
        state["status"] = "pending_evaluation"
    save()


def prompt_test(task, stage, evidence="", diagnosis="", test_command="", manifest=None, environment="host"):
    if stage == "generate":
        instruction = (
            "1. 从 issue 提取触发步骤、示例预期和实际出错的那一步。用一次检索和最多两次读取"
            "找到相邻测试和可复用的 fixture，先列出允许断言的公开行为和预期，"
            "再用 Write 新建测试文件并写入第一个探针。"
            "公开行为和触发条件足够落笔时，内部根因交给后续差分验证。\n"
            "2. 先完成最贴近复现步骤的探针，再按独立触发方向补充候选。"
            "如果 issue 在某一步后才出错，保留此前成功的操作顺序，确保每步确实执行。"
            "对有缓存或惰性求值的 API，核对是原对象还是派生对象被求值，以及是否会读到缓存。\n"
            "3. 结束前用一次读取核对语法、导入、fixture、测试名和断言，然后立即输出清单。\n"
            "4. 补丁只能包含这个新增文件。改动任何既有文件都会被判为非法补丁。"
        )
    else:
        instruction = (
            "1. 优先处理诊断列出的探针状态，检查失败语句是否达到了 issue 的目标操作。"
            "原版全过时，按 issue 的顺序复现并确认断言能看到缺陷；收集或装配失败时先修导入与前置步骤。\n"
            "2. 只编辑本轮新增的那个测试文件。已有有效探针时保留，优先修正缺口或移除引入回归的测试。\n"
            "3. 核对变更后输出清单。\n"
            "4. 补丁只能包含新增文件，改动任何既有文件都会被判为非法补丁。"
        )
    guidance = "\n\n".join((
        method_section("用正向查询推导反向预期"),
        method_section("后端受限时构造等价触发"),
    ))
    if stage == "generate":
        guidance = "\n\n".join((method_section("先锁约定再读实现"), guidance))
    else:
        guidance += "\n\n" + method_section("按到达的步骤归因")
        guidance += "\n\n" + method_section("候选触发方向")
    runtime = f"评测使用的测试命令前缀为 `{test_command}`。\n" if test_command else ""
    if environment == "container":
        runtime += (
            "## 执行环境\n"
            "仓库在 /testbed，依赖已装在 conda 环境里，PATH 已指向它，直接运行测试，例如 "
            "`python -m pytest tests/test_x.py -k name -x -q` 或仓库自带的测试入口。\n"
            + ("自己验证时只跑刚写的目标测试，用 -k、节点 ID 或测试类名限定范围，"
               "不要跑整个测试文件或模块；只有确认没有改坏邻近用例时才放宽范围。\n"
               if FOCUSED_TEST_HINT else "")
            +
            "先在原版上跑一次，确认探针按 issue 的步骤失败；再临时改生产代码确认修复后能通过，"
            "验证完不必还原，调用方会还原所有非测试改动。\n"
            "最终补丁只包含测试文件。\n"
        )
    method = (
        "本轮探针全部写进一个新增的测试文件，不修改任何既有文件。"
        "新文件放在与 issue 相关的既有测试文件同一目录，文件名用 test_<主题>.py，"
        "这样能继承同目录的 conftest.py 和测试包配置。Django 的新文件必须落在已安装 app 的 tests 包里。"
        "可以从既有测试模块 import 夹具、辅助函数和常量，只读引用，不要改它们。"
        "复用当前仓库的测试框架和真实实现。"
        "断言 issue 约定的可观察结果。每个独立候选单独收集和归因。"
    )
    diagnosis_text = f"\n## 差分诊断\n{diagnosis}\n" if diagnosis else ""
    previous_manifest = (
        "\n## 上轮获准清单\n" + json.dumps(manifest, ensure_ascii=False, indent=2)
        if manifest else ""
    )
    return f"""独立工作区是 issue 修复前源码。直接编辑测试文件。执行、差分和筛选由调用方完成。
{runtime}
{instruction}

{method}

{guidance}

{diagnosis_text}
{evidence}
{previous_manifest}
## 输出清单
{probe_grounding.MANIFEST_PROMPT}

任务 ID 是 {task["instance_id"]}。
<issue>
{task["problem_statement"]}
</issue>
"""


def prompt_manifest_repair(task, patch, text, rejections):
    """格式性拒绝的修复轮：只修清单和必要的探针代码，不改变探针要验证的行为。"""
    reasons = "\n".join(f"- {test_id}：{reason}"
                        for test_id, reason in sorted(rejections.items()))
    return f"""探针已经写进测试文件，但清单没有通过机械校验。请只修清单和必要的探针代码，
不要改变探针要验证的行为，也不要新增或删除探针。

<拒绝原因>
{reasons}
</拒绝原因>

<当前测试补丁>
{patch[:12000]}
</当前测试补丁>

<上一轮输出>
{text[-12000:] or '（上一轮没有解析出清单）'}
</上一轮输出>

修完后在最后一个 ```json 代码块输出整份补丁的清单。

{probe_grounding.MANIFEST_PROMPT}

任务 ID 是 {task["instance_id"]}。
<issue>
{task["problem_statement"]}
</issue>
"""


def framework_command(instance):
    """取该仓库版本的测试命令，用来判断本地评测能否追加 traceback 参数。"""
    from src.constants import MAP_REPO_TO_TEST_FRAMEWORK
    return MAP_REPO_TO_TEST_FRAMEWORK[instance["repo"]].get(instance.get("version", ""), "")


def exec_eval(instance, patch, code_patch, patch_id, *, log_dir, directives=None,
              extra_test_args=(), coverage_files=()):
    # 覆盖率只在调用方指定统计文件时才开，本地差分不再消费覆盖数据。
    e = make_exec_spec({**instance, "golden_code_patch": ""})
    targets = get_test_directives(patch or "", e.repo) if directives is None else directives
    e.test_directives = targets + list(extra_test_args)
    e.patch_list = ([code_patch] if code_patch else []) + ([patch] if patch else [])
    e.patch_id = patch_id
    e.timeout = EVAL_TIMEOUT
    e.coverage_files = list(coverage_files)
    e.compute_coverage = bool(coverage_files)
    log_dir.mkdir(parents=True, exist_ok=True)
    cached = log_dir / "test_output.txt"
    if cached.exists():
        return cached
    try:
        return run_eval_exec_spec(e, patch or "", log_dir)[1]
    except Exception as error:
        # 上游的 EvaluationError 格式化时会写日志，这里换成普通异常，失败只留一条简短信息，
        # 详细 traceback 在 log_dir 的 run_instance.log 里。
        raise RuntimeError(f"本地评测失败：{type(error).__name__}，日志 {log_dir}") from None


def eval_cache_id(*parts):
    """评测日志的缓存键，带上筛选协议版本，协议变化后不复用旧日志。"""
    return sha256("::".join((VALIDATION_PROTOCOL, *parts)).encode()).hexdigest()


def baseline_pre_statuses(instance, patch, evaluation_dir):
    """原版上只跑既有测试的改动，不装新增探针。

    用来确认探针补丁没有改变既有测试的执行状态，这是提交门禁里唯一需要基线的一侧。
    """
    repo = instance["repo"]
    existing_patch = "".join(str(file) for file in PatchSet(patch) if not file.is_added_file)
    if not existing_patch:
        return {}
    directives = get_test_directives(existing_patch, repo)
    if not directives:
        raise ValueError("无法解析既有测试文件的基线指令")
    baseline_dir = evaluation_dir / "baseline" / test_directive_id(directives)
    path = exec_eval(instance, None, None, "local_base_pre",
                     directives=directives, log_dir=baseline_dir / eval_cache_id("pre"),
                     coverage_files=())
    statuses = read_log_statuses(path, repo)
    if not statuses:
        raise RuntimeError(f"base log unavailable: {path}")
    return statuses


def existing_test_changes(baseline, with_probes, probes=()):
    """对比同一侧，检测两侧同时跳过或漏收集造成的静默退化。

    probes 是本轮探针对应的运行器 ID，它们在基线里是原版、在装入补丁后是探针，
    状态变化属于预期，不算静默退化。
    基线因为环境缺依赖而 ERROR、装入补丁后恢复 PASSED 属于环境差异，
    探针 directive 往往更窄、不会碰到那条缺失的导入，同样不算退化。
    """
    return {
        name: {"baseline": status, "with_probes": with_probes.get(name)}
        for name, status in sorted(baseline.items())
        if status in {"PASSED", "FAILED", "ERROR"} and with_probes.get(name) != status
        and not (status == "ERROR" and with_probes.get(name) == "PASSED")
        # pytest 收集失败会把文件名本身记成一条 ERROR，文件能收集后这条伪用例消失。
        and not (status == "ERROR" and with_probes.get(name) is None
                 and "::" not in name and " (" not in name)
        and name not in probes
    }


def test_function_name(test_id):
    return test_id.partition("[")[0].split("::")[-1].split(" ", 1)[0]


def match_patch_tests(functions, test_ids):
    """把运行器 ID 唯一对应到补丁触及的测试文件内的函数。"""
    matches = defaultdict(list)
    ids_by_function = defaultdict(set)
    for test_id in test_ids:
        ids_by_function[test_function_name(test_id)].add(test_id)

    for function_id in functions:
        file, *owners, name = function_id.split("::")
        parts = Path(file).with_suffix("").parts
        modules = {".".join(parts)}
        modules.update(".".join(parts[i + 1:]) for i, part in enumerate(parts)
                       if part in {"test", "tests", "testing"})
        aliases = {f"{name} ({'.'.join((module, *owners))})" for module in modules}
        # 部分 Django 版本的详细输出会在括号里把方法名再写一遍。
        aliases.update(f"{name} ({'.'.join((module, *owners, name))})" for module in modules)
        aliases.add(function_id)
        for test_id in ids_by_function[name]:
            unit_id = test_id.partition("[")[0] if "::" in test_id else test_id
            if unit_id in aliases:
                matches[test_id].append(function_id)
    return {test: candidates[0] for test, candidates in matches.items() if len(candidates) == 1}


PYTEST_SUMMARY_RE = re.compile(r"^(?:FAILED|ERROR) (?P<test_id>[^\s\[]+(?:\[.*?\])?)(?: - .*)?$")
PYTEST_HEADER_PREFIX = re.compile(r"^ERROR at (?:setup|teardown) of ")
SECTION_HEADER_RE = re.compile(r"^_{3,}\s*(?P<title>.+?)\s*_{3,}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def pytest_header_names(test_id):
    """pytest 的标题通常省略文件路径，保留类、函数及参数。"""
    _, *parts = test_id.partition("[")[0].split("::")
    _, bracket, parameter = test_id.partition("[")
    suffix = bracket + parameter
    return {
        test_id,
        ".".join(parts) + suffix,
        "::".join(parts) + suffix,
        parts[-1] + suffix,
    }


def failure_sections(log_path, tests):
    """按运行器的测试 ID 提取唯一匹配的失败段。"""
    if not log_path:
        return {}
    try:
        lines = ANSI_RE.sub("", Path(log_path).read_text(encoding="utf-8", errors="replace")).splitlines()
    except OSError:
        return {}
    sections = {}
    unittest_headers = [index for index, line in enumerate(lines)
                        if line.startswith(("FAIL:", "ERROR:"))]
    for index, limit in zip(unittest_headers, [*unittest_headers[1:], len(lines)]):
        header = lines[index].split(": ", 1)[-1]
        test = next((name for name in tests
                     if header == name or header.startswith((name + " (", name + " ["))), None)
        if test is None or test in sections:
            continue
        # 保留探针的触发语句和最后的异常。长 traceback 中间可省略。
        end = next((i for i in range(index + 2, limit)
                    if lines[i] and set(lines[i]) <= {"=", "-"}), limit)
        block = lines[index:end]
        while block and not block[-1].strip():
            block.pop()
        if len(block) > 18:
            block = [*block[:8], "…", *block[-9:]]
        sections[test] = "\n".join(block)

    summaries = {}
    reported_ids = set()
    for line in lines:
        summary = PYTEST_SUMMARY_RE.match(line.strip())
        if summary:
            test_id = summary.group("test_id")
            reported_ids.add(test_id)
            if test_id in tests:
                summaries.setdefault(test_id, line.strip())

    blocks = []
    for index, line in enumerate(lines):
        if header := SYMPY_HEADER_RE.fullmatch(line):
            blocks.append((index, f"{header['path']}::{header['name']}"))
        elif header := SECTION_HEADER_RE.fullmatch(line.strip()):
            title = PYTEST_HEADER_PREFIX.sub("", header.group("title"))
            blocks.append((index, title))

    # 去掉路径的标题可能属于同模块的不同参数实例，也可能属于其他文件的同名用例。
    # 比对全部失败 ID，只有唯一归属的标题才可作为一条测试的证据。
    titles_to_tests = defaultdict(set)
    for test_id in reported_ids | set(tests):
        if "::" in test_id:
            for title in pytest_header_names(test_id):
                titles_to_tests[title].add(test_id)
    for (index, title), limit in zip(
        blocks, [*(next_index for next_index, _ in blocks[1:]), len(lines)]
    ):
        candidates = titles_to_tests.get(title, set())
        if len(candidates) != 1:
            continue
        test = next(iter(candidates))
        if test not in tests or test in sections:
            continue
        end = next((i for i in range(index + 1, limit)
                    if lines[i].startswith(("===", "___"))), limit)
        block = lines[index:end]
        if len(block) > 18:
            block = [*block[:8], "…", *block[-9:]]
        sections[test] = "\n".join([summaries.get(test, f"FAILED {test}"), *block])
    for test, summary in summaries.items():
        sections.setdefault(test, summary)
    return sections


def failure_evidence(test, pre_sections, post_sections):
    evidence = [f"{label}\n{sections[test]}"
                for label, sections in (("修复前", pre_sections), ("修复后", post_sections))
                if test in sections]
    return "\n".join(evidence)


def probe_status_lines(state):
    pre = state.get("pre_probe_status", {})
    post = state.get("post_probe_status", {})
    return [
        f"{name}｜原版：{pre.get(name) or '未收集'}"
        + (f"｜候选版：{post.get(name) or '未收集'}" if state.get("post_output") else "")
        for name in sorted(set(pre) | set(post))
    ]


def fix_evidence(state):
    """重试修复时回传探针源码和两侧失败日志。"""
    pre = state["pre_probe_status"]
    post = state.get("post_probe_status", {})
    names = sorted(state["reproduced"], key=lambda name: (post.get(name) == "PASSED", name))
    pre_sections = failure_sections(state["pre_output"], names)
    post_sections = failure_sections(state.get("post_output"), names)
    sections = []
    for name in names[:3]:
        source = state["probe_sources"][name]
        evidence = failure_evidence(name, pre_sections, post_sections)
        sections.append(f"{name}\n{source}\n{evidence}")
    if state.get("post_output") and not post:
        sections.append(state.get("post_tail", ""))
    return "\n".join([state["route_reason"], *probe_status_lines(state), *sections])


def diagnosis_text(state, repo):
    """按门槛拒绝、原版复现、既有测试状态和补丁现状组织诊断，让修订轮拿到可执行目标。"""
    grounding_lines = [f"{name}：{reason}" for name, reason in state.get("grounding_rejections", {}).items()]
    restored_lines = state.get("restored_existing", [])
    reverted_lines = state.get("reverted_production", [])
    failed_probes = [name for name, status in state.get("pre_probe_status", {}).items()
                     if status in FAILED_STATUSES]
    pre_failures = failure_sections(state.get("pre_output"), failed_probes)
    needs_reproduction = not state.get("reproduced")
    try:
        directives = get_test_directives(state.get("patch", ""), repo)
    except Exception:
        directives = []
    return "\n".join([
        "## 本轮修订任务",
        state.get("route_reason", ""),
        "提交门禁只看原版侧：探针必须在原版复现、通过行为门槛，且不能改变既有测试的执行状态。",
        "候选修复的执行结果只作反馈，本轮只能改探针和清单，不能改生产代码。",
        *(probe_status_lines(state) or ["没有可匹配的测试运行记录"]),
        *[f"{name}｜原版未收集到对应函数" for name in state.get("uncollected", [])],
        *[f"既有测试 {name}｜装入探针前：{change['baseline']}，"
          f"装入后：{change['with_probes'] or '未收集'}"
          for changes in state.get("existing_test_changes", {}).values()
          for name, change in changes.items()],
        *([*pre_failures.values(), state.get("pre_tail", "")] if needs_reproduction else []),
        f"当前补丁的测试 directive：{directives or '未解析出'}",
        f"## 未通过 issue 行为门槛的探针（{len(grounding_lines)} 条）",
        *(grounding_lines or ["无"]),
        f"## 被恢复的既有定义（{len(restored_lines)} 条）",
        *(restored_lines or ["无"]),
        *(["既有夹具、辅助函数、setUp 和共享收集文件的改动会被自动恢复。"
           "修订既有测试函数的断言和期望可以保留。"]
          if restored_lines else []),
        f"## 已还原的生产改动（{len(reverted_lines)} 个文件）",
        *(reverted_lines or ["无"]),
        "## 补丁现状",
        f"探针函数（按落点）：{state.get('test_names', []) or '无'}",
        *(["按拒绝原因修订已有探针和清单。"]
          if not state.get("test_names") and grounding_lines else []),
        *(["补一条能执行目标触发步骤的最小探针。"]
          if not state.get("test_names") and not grounding_lines else []),
    ])


def write_prediction(case, instance_id, patch):
    prediction = {
        "instance_id": instance_id,
        "model_name_or_path": MODEL,
        "model_patch": patch,
    }
    pending = case / "prediction.jsonl.tmp"
    pending.write_text(
        json.dumps(prediction, ensure_ascii=False) + "\n", encoding="utf-8")
    pending.replace(case / "prediction.jsonl")


def refresh_test_artifacts(case, state, patch, manifest):
    (case / "test.patch").write_text(patch, encoding="utf-8")
    state["test_names"] = [entry["test"] for entry in manifest["probes"]] if manifest else []
    for key in ("pre_output", "pre_tail", "post_output", "post_tail", "pre_probe_status",
                "post_probe_status", "probe_sources", "reproduced", "added_f2p",
                "uncovered_base_f2p", "pred_f2p", "pred_p2f", "pred_f2f",
                "base_f2p", "base_p2f", "base_f2f", "verified_with", "uncollected",
                "incomplete_probes", "existing_test_changes", "official_metrics"):
        state.pop(key, None)
    state.update(patch=patch, grounding_manifest=manifest, resolved=False, status="pending_evaluation")


def apply_grounding(task, case, state, save, text, label):
    """按当前工作区和模型输出跑行为门槛，落盘产物并决定下一阶段。

    返回是否通过门槛。拒绝全部来自机械校验或复核没给出判定、且还有修复额度时进入修复轮，
    修复轮不消耗生成轮次；语义拒绝照旧回到修订轮。
    """
    buggy = case / "buggy"
    try:
        patch = test_patch(buggy, state)
        require_new_test_files(patch)
        patch, manifest, rejected, stages = probe_grounding.screen(
            buggy, patch, text, task["problem_statement"], model=GEN_MODEL,
            log_path=case / f"grounding-review-{label}.log", timeout=GEN_TIMEOUT)
    except Exception as exc:
        next_stage(state, save, "needs_probe", f"测试补丁校验失败：{exc}")
        return False
    state.update(grounding_rejections=rejected, grounding_stages=stages)
    refresh_test_artifacts(case, state, patch, manifest)
    if manifest:
        save()
        return True
    reason = "没有通过 issue 行为门槛的探针" if rejected else "补丁没有可执行的新增或修订测试函数"
    repairable = bool(rejected) and all(
        stage in {"mechanical", "review_unavailable"} for stage in stages.values())
    if repairable and state.get("repair_attempts", 0) < MAX_REPAIRS:
        next_stage(state, save, "needs_manifest_repair", reason)
    else:
        next_stage(state, save, "needs_probe", reason)
    return False


def repair_manifest(task, instance, case, state, save, container=None):
    """格式性拒绝的修复轮：只修清单和必要的探针代码，不消耗生成轮次。"""
    attempt = state.get("repair_attempts", 0) + 1
    buggy = case / "buggy"
    stages = state.get("grounding_stages") or {}
    print(task["instance_id"], f"repair-{attempt}", state.get("route_reason", ""), flush=True)
    if stages and all(stage == "review_unavailable" for stage in stages.values()):
        # 复核本身没给出判定，重跑同一份清单即可，不必让模型改写。
        text = state.get("generate_text", "")
    else:
        if container is not None:
            container.reset_repo(state.get("patch", ""))
        p = codebuddy(prompt_manifest_repair(task, state.get("patch", ""),
                                             state.get("generate_text", ""),
                                             state.get("grounding_rejections") or {}),
                      buggy, "repair", case, f"repair-{attempt}", container=container)
        if container is not None:
            reset_workspace(buggy, container.diff())
        text = p["text"]
        (case / f"repair-{attempt}.log").write_text(text + "\n" + p["stderr"], encoding="utf-8")
        state["reverted_production"] = revert_non_test_changes(buggy)
    state.update(repair_attempts=attempt, generate_text=text)
    for key in ("excluded_tests", "excluded_evidence", "irrelevant_probes",
                "pre_trim_patch", "pre_trim_manifest"):
        state.pop(key, None)
    apply_grounding(task, case, state, save, text, f"repair-{attempt}")


def submit_last_version(instance, case, state, save):
    """生成轮次用完仍不通过时，提交最后一版探针。

    只有补丁里还有可执行的探针函数、且没有改变既有测试执行状态时才提交，
    避免把改坏既有测试的补丁放进预测。
    """
    patch = state.get("patch") or ""
    functions = probe_functions(case / "buggy", patch) if patch else {}
    if not functions:
        next_stage(state, save, "no_submission", state.get("route_reason") or "没有可提交的测试补丁")
        return
    if any((state.get("existing_test_changes") or {}).values()):
        next_stage(state, save, "no_submission", "最后一版仍改变既有测试的执行状态，不提交")
        return
    write_prediction(case, instance["instance_id"], patch)
    state.update(status="submitted", resolved=False,
                 route_reason=f"{state.get('route_reason') or ''}；生成轮次用完，提交最后一版".lstrip("；"))
    save()


def run_probe_side(instance, case, state, side, code_patch=None):
    """原版缓存绑定测试补丁，候选版额外绑定候选修复。"""
    patch = state["patch"]
    log_dir = case / "local_evaluation" / "probes" / eval_cache_id(patch) / side
    if code_patch:
        log_dir /= eval_cache_id(code_patch)
    extra_test_args = ("--tb=short",) if "--tb=no" in framework_command(instance) else ()
    path = exec_eval(instance, patch, code_patch, f"issue-skill-{side}__{MODEL}",
                     log_dir=log_dir, extra_test_args=extra_test_args,
                     coverage_files=())
    state[f"{side}_output"] = str(path)
    output = Path(path).read_text(encoding="utf-8", errors="replace")
    # 覆盖数据会占满日志尾部，证据只保留 coverage 段之前的测试输出。
    state[f"{side}_tail"] = output.partition("\n+ cat coverage.cover")[0].partition("\n+ git checkout")[0][-2400:]
    # 补丁应用失败可由测试或候选修复引起。环境错误需要保留日志，避免消耗模型重试。
    broken = [marker for marker in BROKEN_RUN_MARKERS[1:] if marker in output]
    if broken:
        raise RuntimeError(f"{side} 执行失败：{', '.join(broken)}，日志 {path}")
    return read_log_statuses(path, instance["repo"])


def setup_failed(section):
    """识别测试收集与装配错误，避免把它们当作目标行为失败。"""
    return bool(re.search(
        r"ERROR (?:at (?:setup|teardown) of|collecting) |"
        r"(?:^|\n)(?:ERROR: (?:setUpClass|tearDownClass|setUpModule|tearDownModule)|"
        r"(?:ImportError|ModuleNotFoundError):)|"
        r', in (?:setUp|tearDown)(?:Class|Module)?(?:\n|$)', section,
    ))


def next_stage(state, save, status, reason):
    state.update(status=status, route_reason=reason)
    save()


def reset_workspace(repo, patch):
    """把工作区恢复到冻结补丁的状态。"""
    git(repo, "reset", "--hard", "HEAD")
    git(repo, "clean", "-fdq")
    if not patch:
        return
    with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False) as stream:
        stream.write(patch)
    try:
        git(repo, "apply", stream.name)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def _blocking_uncollected(uncollected, functions, pre, post, buggy, repo):
    """未收集的探针是否阻断提交。

    探针所在文件整份没出现在日志里，说明模块被测试框架禁用或跳过
    （例如 sympy 缺 antlr4 时 test_latex.py 整份 disabled），不是补丁问题；
    文件跑过但这条探针没收集到，仍然阻断。
    """
    seen = set(pre) | set(post)
    blocking = []
    for test_id in uncollected:
        item = functions.get(test_id)
        if not item:
            blocking.append(test_id)
            continue
        path = Path(item[0])
        try:
            rel = path.relative_to(buggy).as_posix()
        except ValueError:
            rel = test_id.split("::")[0]
        prefixes = [rel + "::", rel + "["]
        if repo == "django/django":
            module = (rel[len("tests/"):-len(".py")]
                      if rel.startswith("tests/") and rel.endswith(".py") else rel).replace("/", ".")
            prefixes += [f"({module}.", f"({module})"]
        executed = any(name.startswith(prefix) or (prefix.startswith("(") and prefix in name)
                       for name in seen for prefix in prefixes)
        if executed:
            blocking.append(test_id)
    return blocking


def prune_probes(case, state, save, functions, matches, names, counter, reason):
    """把选定的探针移出补丁，让筛选在缩减后的补丁上重跑两侧。

    剪枝只删本次新增的函数，不动既有定义。清单按剩余探针重新裁剪，
    剪完状态回到 pending_evaluation，由调用方的循环重新走一遍原版与候选版两侧。
    counter 是这一类剪枝自己的计数键，两类剪枝互不挤占额度。
    """
    buggy = case / "buggy"
    removed = {matches[name] for name in names if name in matches}
    if not removed:
        return False
    remove_test_functions((functions[test_id] for test_id in removed), repo=buggy)
    patch = test_patch(buggy)
    kept = list(probe_functions(buggy, patch))
    manifest = probe_grounding.select_manifest(state.get("grounding_manifest"), kept)
    state[counter] = state.get(counter, 0) + 1
    state.setdefault("pruned_probes", []).extend(sorted(removed))
    refresh_test_artifacts(case, state, patch, manifest)
    state["route_reason"] = f"{reason} {len(removed)} 条：{'、'.join(sorted(removed)[:3])}" + (
        "等" if len(removed) > 3 else "")
    save()
    return True


def screen_candidate(instance, case, state, save):
    """按原版证据筛选并提交探针。

    提交门禁只看原版侧：探针在原版复现、通过行为门槛、没有改变既有测试的执行状态。
    原版未复现的探针会被剪掉：它们对 FAIL_TO_PASS 没有贡献，留在补丁里只可能变成
    新增 PASS_TO_FAIL。装配阶段出错的探针同理。
    候选修复的执行结果决定哪些探针进补丁：全部没转绿时带着执行结果重试修复；
    部分没转绿时把没转绿的剪掉，在缩减后的补丁上重跑两侧再判。
    参考修复下真正有效的探针，候选修复判通过的命中率是 528/529，剪枝几乎不会误删好探针；
    留在补丁里的失败探针则会变成新增 FAIL_TO_FAIL 或 PASS_TO_FAIL，直接违反官方判定。
    """
    repo = instance["repo"]
    buggy = case / "buggy"
    patch = state["patch"]
    if not state["test_names"]:
        next_stage(state, save, "needs_probe", "补丁没有可执行的新增或修订测试函数")
        return
    if test_patch(buggy) != patch:
        raise RuntimeError("测试工作区与冻结补丁不一致")
    functions = probe_functions(buggy, patch)
    # 清单可以声明参数化 ID（test_x[param]），也可以把 mixin 方法写在实际执行的子类下，
    # 补丁里只有函数本身。按 probe_grounding 的同一套归并规则核对两边是否一一对应。
    declared = state["test_names"]
    unmatched = [name for name in declared
                 if not any(probe_grounding._same_probe(name, fid) for fid in functions)]
    uncovered = [fid for fid in functions
                 if not any(probe_grounding._same_probe(name, fid) for name in declared)]
    if unmatched or uncovered or not state.get("grounding_manifest"):
        raise RuntimeError("冻结补丁缺少完整的 issue 行为清单")

    print(instance["instance_id"], "pre", flush=True)
    pre = run_probe_side(instance, case, state, "pre")
    pre_matches = match_patch_tests(functions, pre)
    pre_probes = {name: pre[name] for name in pre_matches}
    failed = {name for name, status in pre_probes.items() if status in FAILED_STATUSES}
    pre_sections = failure_sections(state["pre_output"], failed)
    reproduced = sorted(name for name in failed if not setup_failed(pre_sections.get(name, "")))
    probe_sources = {}
    for name in reproduced:
        path, node, _, _ = functions[pre_matches[name]]
        source = path.read_bytes().decode("utf-8")
        probe_sources[name] = f"{path.relative_to(buggy)}:{node.lineno}\n{definition_source(source, node)[:1600]}"
    state.update(pre_probe_status=pre_probes, reproduced=reproduced, probe_sources=probe_sources)
    if not reproduced:
        reason = "原版探针均通过，需重写触发条件或断言"
        if not pre_probes or not all(status == "PASSED" for status in pre_probes.values()):
            reason = "原版未记录目标行为失败，检查用例收集、跳过或装配错误"
        next_stage(state, save, "needs_probe", reason)
        return

    # 原版通过的探针对 FAIL_TO_PASS 没有贡献，留在补丁里只可能变成新增 PASS_TO_FAIL。
    # 装配阶段出错的探针同理，它们不是目标行为失败。两者都在这里剪掉。
    surplus = sorted(set(pre_matches) - set(reproduced))
    if surplus and state.get("surplus_attempts", 0) < MAX_TRIMS:
        if prune_probes(case, state, save, functions, pre_matches, surplus,
                        "surplus_attempts", "剪掉原版未复现的探针"):
            return

    # 候选修复的执行反馈：全部没转绿就带执行结果重试修复，部分没转绿就剪掉没转绿的。
    fix = state.get("candidate_fix") or ""
    if fix:
        print(instance["instance_id"], "post", flush=True)
        post = run_probe_side(instance, case, state, "post", fix)
        post_matches = match_patch_tests(functions, post)
        state["post_probe_status"] = {name: post[name] for name in post_matches}
        fixed_probes = sorted(name for name in reproduced if post.get(name) == "PASSED")
        state["fixed_probes"] = fixed_probes
        if not fixed_probes and state.get("fix_attempts", 0) < MAX_FIX_ATTEMPTS:
            next_stage(state, save, "needs_fix_retry", "探针在候选修复下未转绿，带执行结果重试修复")
            return
        failing = sorted(name for name in post_matches if post[name] != "PASSED")
        # 只有确认还有探针在候选修复下转绿时才剪。全部没转绿时无法区分是探针错还是修复错，
        # 剪光会让补丁失去唯一可能有效的探针，保留原状交给后续轮次。
        if fixed_probes and failing and state.get("trim_attempts", 0) < MAX_TRIMS:
            if prune_probes(case, state, save, functions, post_matches, failing,
                            "trim_attempts", "剪掉候选修复下仍未通过的探针"):
                return
    else:
        # 没有候选修复时修复侧无从反馈，直接走原版侧门禁。
        post, post_matches = pre, pre_matches

    # 门禁只看原版侧：探针补丁不能改变既有测试的执行状态。
    base_pre = baseline_pre_statuses(instance, patch, case / "local_evaluation")
    changes = existing_test_changes(base_pre, pre, set(pre_matches))
    state["existing_test_changes"] = {"原版": changes}
    if changes:
        next_stage(state, save, "needs_probe", "探针补丁改变了既有测试的执行状态")
        return

    uncollected = sorted(functions.keys() - set(pre_matches.values()))
    state["uncollected"] = uncollected
    blocking = _blocking_uncollected(uncollected, functions, pre, post, buggy, repo)
    if blocking:
        next_stage(state, save, "needs_probe", f"探针未被测试框架收集：{'、'.join(blocking[:3])}")
        return

    probe_grounding.write_manifest(case / "probe-manifest.json", state["grounding_manifest"])
    write_prediction(case, instance["instance_id"], patch)
    state.update(status="submitted", resolved=True, verified_with="pre",
                 route_reason="探针在原版复现并通过行为门槛")
    save()


def load_state(case):
    path = case / "state.json"
    if path.exists():
        state = json.loads(path.read_text())
        if state.get("validation_protocol") == VALIDATION_PROTOCOL:
            return state
    elif not (case / "prediction.jsonl").exists():
        return {"validation_protocol": VALIDATION_PROTOCOL}
    # 旧状态缺少行为门槛的证据，更早版本还可能包含参考修复派生的诊断。
    raise ValueError(f"{case} 存在旧版筛选产物。请将任务输入复制到新的 SWT_CASE_ROOT 后运行")


def run_case(instance_id):
    case = CASE_ROOT / instance_id
    case.mkdir(exist_ok=True)
    task = json.loads((CASE_ROOT / f"{instance_id}.json").read_text())
    instance = runtime_instances()[instance_id]
    if any(task[key] != instance[key] for key in ("instance_id", "repo", "base_commit")):
        raise ValueError(f"{instance_id} 的任务输入与运行环境元数据不匹配")
    state_path = case / "state.json"
    state = load_state(case)

    # 中断后重入时工作区可能停在半截编辑上。冻结补丁已经落盘的阶段先把工作区对齐，
    # 否则 screen_candidate 会因为「测试工作区与冻结补丁不一致」直接报错。
    frozen = state.get("patch") if state.get("status") == "pending_evaluation" else None
    if frozen and (case / "buggy" / ".git").exists():
        reset_workspace(case / "buggy", frozen)

    def save():
        pending = state_path.with_suffix(".json.tmp")
        pending.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(state_path)

    if state.get("status") == "submitted":
        if not (case / "prediction.jsonl").exists() and state.get("patch"):
            write_prediction(case, instance_id, state["patch"])
        return instance_id, state

    with agent_container_for(instance, case) as container:
        # 候选修复首版只看 issue；探针没转绿时再带执行结果重试，重试结果不参与提交门禁。
        if not state.get("fix_attempts"):
            generate_candidate_fix(task, instance, case, state, save, container)
        while True:
            status = state.get("status")
            if status == "pending_evaluation":
                try:
                    screen_candidate(instance, case, state, save)
                except Exception:
                    save()
                    raise
                continue
            if status == "needs_fix_retry":
                if state.get("fix_attempts", 0) >= MAX_FIX_ATTEMPTS:
                    next_stage(state, save, "pending_evaluation", state["route_reason"])
                    continue
                generate_candidate_fix(task, instance, case, state, save, container, retry=True)
                continue
            if status == "needs_manifest_repair":
                if state.get("repair_attempts", 0) >= MAX_REPAIRS:
                    next_stage(state, save, "needs_probe", state["route_reason"])
                    continue
                repair_manifest(task, instance, case, state, save, container)
                continue
            if status not in {None, "needs_probe"}:
                return instance_id, state
            if state.get("generation_attempts", 0) >= MAX_ATTEMPTS:
                submit_last_version(instance, case, state, save)
                return instance_id, state

            attempt = state.get("generation_attempts", 0) + 1
            buggy = case / "buggy"
            stage = "generate" if attempt == 1 else "revise"
            if stage == "generate":
                checkout(task, buggy)
            diagnosis = diagnosis_text(state, instance["repo"]) if stage == "revise" else ""
            (case / f"test-diagnosis-{attempt}.txt").write_text(diagnosis, encoding="utf-8")
            print(instance_id, f"{stage}-{attempt}", state.get("route_reason", ""), flush=True)
            if container is not None:
                container.reset_repo(state.get("patch", ""))
            p = codebuddy(prompt_test(task, stage, diagnosis=diagnosis,
                                      test_command=framework_command(instance),
                                      manifest=state.get("grounding_manifest"),
                                      environment="container" if container else "host"),
                          buggy, stage, case, attempt, container=container)
            if container is not None:
                # 容器里的完整改动同步到宿主工作区，校验、行为门槛和裁剪仍在宿主做。
                reset_workspace(buggy, container.diff())
            (case / f"generate-{attempt}.log").write_text(
                p["text"] + "\n" + p["stderr"], encoding="utf-8")
            state.update(generation_attempts=attempt, generate_termination=p["termination"],
                         generate_summary=p["text"][-1600:], generate_text=p["text"])
            # 临时验证修复留下的生产改动不属于提交内容，统一还原后再收集测试补丁。
            state["reverted_production"] = revert_non_test_changes(buggy)
            for key in ("excluded_tests", "excluded_evidence", "irrelevant_probes",
                        "pre_trim_patch", "pre_trim_manifest"):
                state.pop(key, None)
            apply_grounding(task, case, state, save, p["text"], attempt)


def prune_instance_image(instance_id):
    """释放单题的实例镜像。vfs 存储下每个实例镜像会占几十 GB，全量必须边跑边清。"""
    if not PRUNE_INSTANCE_IMAGE:
        return
    try:
        import docker

        spec = make_exec_spec({**runtime_instances()[instance_id], "golden_code_patch": ""})
        docker.from_env(timeout=PRUNE_TIMEOUT).images.remove(spec.instance_image_key, force=True)
    except Exception as error:
        print(instance_id, "实例镜像清理失败", type(error).__name__, str(error)[:120], flush=True)


def main():
    ids = sys.argv[1:] or (CASE_ROOT / "ids.txt").read_text().split()
    for instance_id in ids:
        load_state(CASE_ROOT / instance_id)
    runtime_instances()
    with ThreadPoolExecutor(max_workers=int(os.environ.get("SWT_WORKERS", "4"))) as pool:
        futures = {pool.submit(run_case, i): i for i in ids}
        for f in as_completed(futures):
            i = futures[f]
            try:
                _, state = f.result()
                print(i, state.get("status"), "resolved", state.get("resolved"),
                      "probes", len(state.get("test_names") or []),
                      "attempt", state.get("generation_attempts"), flush=True)
                prune_instance_image(i)
            except Exception as exc:
                print(i, "ERROR", type(exc).__name__, str(exc)[:200], flush=True)
                (CASE_ROOT / f"{i}.error").write_text(f"{type(exc).__name__}: {exc}\n")
    rows = []
    for i in ids:
        p = CASE_ROOT / i / "state.json"
        if p.exists():
            s = json.loads(p.read_text())
            rows.append({"instance_id": i, **{k: s.get(k) for k in
                         ("status", "route_reason", "resolved", "added_f2p", "pred_p2f", "pred_f2f",
                          "test_names", "excluded_tests", "generation_attempts", "fix_attempts",
                          "reproduced", "uncovered_base_f2p", "verified_with", "base_f2p",
                          "irrelevant_probes",
                          "existing_test_changes", "grounding_rejections", "official_metrics")}})
    (CASE_ROOT / "summary.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
