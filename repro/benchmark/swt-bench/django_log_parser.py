#!/usr/bin/env python3
"""Django 测试日志的本地解析与差分。

上游 `src/log_parsers.py` 的 Django 解析有两个会误判本地筛选的问题：

1. 跨行正则只要求出现 `test...` 和一对括号，pip 的安装行
   `... in /testbed/lib/python3.6/site-packages (from Django==3.0...)`
   会被当成测试名，并一直吞到下一个 `...`，于是紧跟其后的真实结果行丢失；
   该用例在状态表里就变成缺失。
2. `get_eval_report()` 把 `None -> PASSED`（含上面的解析缺失）算进
   `FAIL_TO_PASS`，一条从未真正失败的用例也能成为有效差分。

这里按行解析，只接受 `test_x (pkg.mod.Class) ... ok` 这种完整的测试记录；
本地差分只把修复前明确 `FAILED`/`ERROR` 的用例计为 `FAIL_TO_PASS`，
缺失状态不再凭空提供有效差分，`PASSED -> FAILED/ERROR/缺失` 的回归仍然保留。
"""

import re
from pathlib import Path


PASSED = "PASSED"
FAILED = "FAILED"
ERROR = "ERROR"
SKIPPED = "SKIPPED"

FAIL_TO_PASS = "FAIL_TO_PASS"
PASS_TO_PASS = "PASS_TO_PASS"
FAIL_TO_FAIL = "FAIL_TO_FAIL"
PASS_TO_FAIL = "PASS_TO_FAIL"
UNMATCHED = "UNMATCHED"

# 日志中出现这些标记说明补丁没应用或环境异常，整份日志不能用于差分。
BROKEN_RUN_MARKERS = (
    ">>>>> Patch Apply Failed",
    ">>>>> Reset Failed",
    ">>>>> Tests Errored",
    ">>>>> Tests Timed Out",
    "Failed to reset task environment",
)

TEST_NAME = r"(?:test|app_unmigrated)[A-Za-z0-9_]*"
# 括号内是模块路径加类名，至少含一个点，用于排除 pip 安装行里的括号内容。
TEST_OWNER = r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+"
TEST_ID = rf"(?P<name>{TEST_NAME}) \((?P<owner>{TEST_OWNER})\)(?: \[[^\]]*\])?"
STATUS = r"(?:ok|OK|FAIL|ERROR|skipped\b[^\n]*|expected failure|unexpected success)"

# `(?<![\w/.-])` 排除 `testbed`、`latest` 这类单词内部或路径片段里的 test。
# 只定位记录起点，状态文本在解析时切到下一条记录或行尾：
# 探针往 stdout 写内容时会把两条结果行粘成一行，按行尾取状态会吞掉后一条。
RECORD_RE = re.compile(rf"(?<![\w/.-]){TEST_ID} \.\.\. ?")
DOCSTRING_RE = re.compile(rf"^{TEST_ID}$")
STATUS_TAIL_RE = re.compile(rf"\.\.\. ?(?P<status>{STATUS})$")
BARE_STATUS_RE = re.compile(rf"^(?P<status>{STATUS})$")
# subTest 失败时，摘要行在测试名后还会带 `(source='-15:30')` 这类参数，
# 参数里可能有嵌套括号，例如 `(condition=<Q: (AND: (...))>)`。
SUBTEST_SUFFIX = r"(?:\[[^\]]*\]|\([^\n]*\))?"
SUMMARY_RE = re.compile(
    rf"^(?P<kind>FAIL|ERROR): {TEST_ID}\s*{SUBTEST_SUFFIX}$"
)
RUN_SUMMARY_RE = re.compile(r"^Ran \d+ tests? in ")


def _normalize(status):
    """把 unittest 的状态词映射成评测器使用的状态值，未知状态返回 None。"""
    if status in {"ok", "OK"}:
        return PASSED
    if status == "unexpected success":
        return PASSED
    if status == "FAIL":
        return FAILED
    if status == "ERROR":
        return ERROR
    if status == "expected failure":
        return FAILED
    if status is not None and status.startswith("skipped"):
        return SKIPPED
    return None


def parse_log_django(log):
    """解析 Django 测试日志，返回 `测试名 (模块.类名)` 到状态的映射。

    测试结果可能和 Django 初始化时缓冲的日志交错，状态会推迟到后续某行：
    `test_x (mod.Class) ... Testing against Django installed in ...` 之后
    才出现单独的 `ok`。这里用待定状态跟踪这种情况；遇到下一个测试记录或
    `Ran N tests` 摘要就丢弃未决状态，避免把无关的 `ok` 错配给更早的用例。
    """
    statuses = {}
    # pending 记录 (测试名, 等待方式)。doc 表示 docstring 之后给出状态，
    # status 表示结果行被初始化日志打断，状态单独出现在后面的行。
    pending = None

    def record(name, status):
        normalized = _normalize(status)
        if normalized is not None:
            statuses[name] = normalized

    for line in log.splitlines():
        records = list(RECORD_RE.finditer(line))
        if records:
            for index, match in enumerate(records):
                name = f"{match.group('name')} ({match.group('owner')})"
                end = records[index + 1].start() if index + 1 < len(records) else len(line)
                status = line[match.end():end].strip()
                if _normalize(status) is not None:
                    record(name, status)
                    pending = None
                else:
                    # 结果行里混入了初始化日志，真实状态在后面的行。
                    pending = (name, "status")
            continue

        if DOCSTRING_RE.fullmatch(line.strip()):
            # verbosity=2 会把 docstring 单独打一行，状态跟在 docstring 之后。
            pending = (line.strip(), "doc")
            continue

        if pending is None:
            continue
        name, kind = pending
        if kind == "doc":
            tail = STATUS_TAIL_RE.search(line)
            if tail:
                record(name, tail.group("status"))
                pending = None
                continue
        bare = BARE_STATUS_RE.fullmatch(line.strip())
        if bare:
            record(name, bare.group("status"))
            pending = None
            continue
        if RUN_SUMMARY_RE.match(line):
            pending = None

    # 失败摘要优先级更高，覆盖前面解析出的状态。
    for line in log.splitlines():
        summary = SUMMARY_RE.match(line.strip())
        if summary:
            name = f"{summary.group('name')} ({summary.group('owner')})"
            statuses[name] = ERROR if summary.group("kind") == "ERROR" else FAILED
    return statuses


def read_log_statuses(path):
    """读取评测日志并返回逐条状态，环境异常时返回空映射。"""
    path = Path(path)
    if not path.exists():
        return {}
    content = path.read_text(encoding="utf-8", errors="replace")
    if any(marker in content for marker in BROKEN_RUN_MARKERS):
        return {}
    return parse_log_django(content)


def get_local_eval_report(eval_pre, eval_post):
    """按官方 `get_eval_report()` 的分桶方式做本地差分。

    唯一差异是 `None -> PASSED` 归入 `UNMATCHED`，不计入 `FAIL_TO_PASS`：
    修复前没有明确失败记录的用例不能证明修复生效。其余分桶与官方保持一致，
    `PASSED -> FAILED/ERROR/缺失` 仍然算回归。
    """
    buckets = {(pre, post): [] for pre in (PASSED, FAILED, None) for post in (PASSED, FAILED, None)}
    for test in set(eval_pre) | set(eval_post):
        pre = eval_pre.get(test)
        post = eval_post.get(test)
        # ERROR 与 FAILED 都表示失败；SKIPPED 和缺失都按未知处理。
        pre = FAILED if pre == ERROR else pre
        post = FAILED if post == ERROR else post
        pre_key = pre if pre in (PASSED, FAILED) else None
        post_key = post if post in (PASSED, FAILED) else None
        buckets[pre_key, post_key].append(test)

    return {
        FAIL_TO_PASS: buckets[FAILED, PASSED],
        PASS_TO_PASS: buckets[PASSED, PASSED],
        FAIL_TO_FAIL: buckets[FAILED, FAILED] + buckets[None, FAILED],
        PASS_TO_FAIL: buckets[PASSED, FAILED] + buckets[PASSED, None],
        UNMATCHED: buckets[None, PASSED] + buckets[None, None] + buckets[FAILED, None],
    }
