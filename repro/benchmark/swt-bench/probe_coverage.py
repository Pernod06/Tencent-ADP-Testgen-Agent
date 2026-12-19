"""按候选修复改动的代码行度量探针与 issue 的相关性。"""

from collections import defaultdict
from pathlib import Path

from unidiff import PatchSet

from src.grading import get_coverage_eval


def changed_lines(code_patch):
    """候选修复在修复后版本里新增或改写的行，按仓库相对路径归集。

    只有修复后仍然存在的行才能被覆盖率统计到，纯删除的修复没有可度量的行。
    """
    lines = defaultdict(set)
    for file in PatchSet(code_patch):
        for hunk in file:
            for line in hunk:
                if line.is_added:
                    lines[file.path].add(line.target_line_no)
    return {path: numbers for path, numbers in lines.items() if numbers}


def read_coverage(log_path):
    """读取一次执行日志末尾的 coverage 段，返回逐行执行次数。"""
    return get_coverage_eval(str(log_path)) if log_path else {}


def has_coverage(log_path):
    """日志里是否执行过 coverage 导出。缺少导出说明这次运行没有覆盖数据。"""
    if not log_path:
        return False
    lines = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()
    return any(line.strip() == "+ cat coverage.cover" for line in lines)


def contributed_lines(coverage, base_coverage, targets):
    """探针额外执行到的目标行，返回 (文件, 行号) 集合。

    单探针运行包含同一 directive 下的既有测试，所以按执行次数与既有测试比较：
    次数变高说明这条探针自己执行了修复代码行，即使既有测试已经执行过。
    """
    return {(path, number) for path, numbers in targets.items()
            for number in numbers
            if coverage.get(path, {}).get(number, 0) > base_coverage.get(path, {}).get(number, 0)}


def measures_targets(coverage, targets):
    """覆盖数据里是否出现过目标文件。

    目标文件从未出现说明这次运行没有统计到修复代码（例如包被装到 /testbed 之外），
    此时「目标行未覆盖」不能当作探针与 issue 无关的证据。
    """
    return any(path in coverage for path in targets)
