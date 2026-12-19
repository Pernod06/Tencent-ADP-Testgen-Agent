"""校验和收集测试补丁，供单题与批量生成入口使用。"""

import ast
import shutil
import subprocess
from collections import Counter, defaultdict
from copy import copy
from pathlib import Path

from unidiff import PatchSet


SHARED_COLLECTION_FILES = {"conftest.py", "__init__.py", "sitecustomize.py", "usercustomize.py"}


def git(repo, *args, timeout=300):
    p = subprocess.run(["git", "-C", str(repo), *args], text=True,
                       capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr[-300:]}")
    return p.stdout


def _definitions(tree):
    """收集模块级与类级的函数和赋值，键为限定名。

    类的声明与类内方法分别处理，允许往现有类追加探针。
    """
    found = {}

    def walk(body, prefix=()):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                found[prefix + (node.name,)] = node
                if isinstance(node, ast.ClassDef):
                    walk(node.body, prefix + (node.name,))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        found[prefix + (target.id,)] = node

    walk(tree.body)
    return found


def _definition_span(node):
    start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
    return start, node.end_lineno


def definition_source(source, node):
    """取含装饰器的完整定义文本，`ast.get_source_segment` 不包含装饰器。"""
    start, end = _definition_span(node)
    return "".join(source.splitlines(keepends=True)[start - 1:end])


def test_functions(scope, owners=()):
    for node in scope.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            yield (*owners, node.name), node, scope
        elif isinstance(node, ast.ClassDef):
            yield from test_functions(node, (*owners, node.name))


def _is_test_function(node):
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")


def _head_source(repo, relative):
    """基线版本的源码，文件在基线不存在时返回空串。"""
    try:
        return git(repo, "show", f"HEAD:{relative}")
    except RuntimeError:
        return ""


def probe_functions(repo, patch):
    """用基线定义识别补丁里的探针，避免 diff 把同样的代码行对齐后漏报。

    探针既可以是新增的测试函数，也可以是修订过断言或期望的既有测试函数。
    返回 {测试 ID: (路径, 语法节点, 所在作用域, 是否新增)}。
    """
    functions = {}
    for file in PatchSet(patch):
        path = repo / file.path
        source = path.read_bytes().decode("utf-8")
        after = list(test_functions(ast.parse(source)))
        before = Counter()
        before_source = {}
        if file.is_modified_file:
            original_text = git(repo, "show", f"HEAD:{file.path}")
            original = ast.parse(original_text)
            before = Counter(name for name, _, _ in test_functions(original))
            before_source = {name: definition_source(original_text, node)
                             for name, node, _ in test_functions(original)}
        counts = Counter(name for name, _, _ in after)
        for name, node, scope in after:
            test_id = "::".join((file.path, *name))
            if counts[name] > max(1, before[name]):
                raise ValueError(f"补丁中的测试定义不唯一 {test_id}")
            if name not in before:
                functions[test_id] = (path, node, scope, True)
            elif definition_source(source, node) != before_source[name]:
                functions[test_id] = (path, node, scope, False)
    return functions


def _repo_root(path):
    for parent in path.parents:
        if (parent / ".git").exists():
            return parent
    return None


def remove_test_functions(functions, repo=None):
    """把调用方选定的探针移出补丁：新增定义删除，修订过的既有定义还原为基线源码。"""
    files = defaultdict(list)
    for path, node, scope, *_ in functions:
        files[path].append((node, scope))
    for path, entries in files.items():
        source = path.read_bytes().decode("utf-8")
        lines = source.splitlines(keepends=True)
        names = {(node.name, node.lineno): name
                 for name, node, _ in test_functions(ast.parse(source))}
        root = repo or _repo_root(path)
        originals = {}
        if root is not None:
            head = _head_source(root, path.relative_to(root).as_posix())
            if head:
                originals = {name: definition_source(head, node)
                             for name, node, _ in test_functions(ast.parse(head))}
        removed = {node for node, _ in entries}
        for node, scope in sorted(set(entries), key=lambda entry: entry[0].lineno, reverse=True):
            start, end = _definition_span(node)
            original = originals.get(names.get((node.name, node.lineno)))
            if original is not None:
                lines[start - 1:end] = original.splitlines(keepends=True)
                continue
            replacement = []
            if isinstance(scope, ast.ClassDef) and scope.body[0] is node and removed.issuperset(scope.body):
                line = lines[node.lineno - 1]
                replacement = [line[:len(line) - len(line.lstrip())] + "pass\n"]
            lines[start - 1:end] = replacement
        source = "".join(lines)
        ast.parse(source)
        path.write_bytes(source.encode("utf-8"))


def _class_declaration(node):
    declaration = copy(node)
    declaration.body = []
    return ast.dump(declaration)


def restore_existing_tests(repo, path):
    """保护既有夹具、辅助函数和类的收集条件，保留新增方法与修订过的测试函数。"""
    relative = path.relative_to(repo)
    original = git(repo, "show", f"HEAD:{relative}")
    patched = path.read_bytes().decode("utf-8")
    before_defs = _definitions(ast.parse(original))
    after_defs = _definitions(ast.parse(patched))
    edits = {}
    restored = []
    for name, node in before_defs.items():
        current = after_defs.get(name)
        if current is None or (isinstance(node, ast.ClassDef) != isinstance(current, ast.ClassDef)):
            raise ValueError(f"删除或替换了既有定义 {'.'.join(name)}")
        if isinstance(node, ast.ClassDef):
            if _class_declaration(node) != _class_declaration(current):
                raise ValueError(f"修改了既有类声明或装饰器 {'.'.join(name)}")
            continue
        original_source = definition_source(original, node)
        if original_source == definition_source(patched, current):
            continue
        if _is_test_function(node):
            # 修订既有测试的断言和期望属于探针本身，由差分和行为复核把关。
            continue
        # 多目标赋值可能让多个限定名指向同一区间。
        edits[_definition_span(current)] = original_source
        restored.append(".".join(name))
    if edits:
        lines = patched.splitlines(keepends=True)
        for (start, end), source in sorted(edits.items(), reverse=True):
            lines[start - 1:end] = source.splitlines(keepends=True)
        new_source = "".join(lines)
        ast.parse(new_source)
        path.write_bytes(new_source.encode("utf-8"))
    return restored


def is_test_path(name):
    path = Path(name)
    return path.suffix == ".py" and (
        path.name.startswith("test_") or path.name.endswith("_test.py")
        or any(part in {"test", "tests", "testing"} for part in path.parts[:-1])
    )


def require_new_test_files(patch):
    """补丁只能由新增的测试文件组成，不允许修改任何既有文件。

    官方评测的基线侧不带测试补丁，但按补丁的 directive 执行。补丁里只要有一个新增文件，
    基线就找不到它，整轮收集失败，base 的 FAIL_TO_PASS / PASS_TO_FAIL / FAIL_TO_FAIL 全空；
    预测侧也只跑补丁列出的文件，既有测试不再进入判定。
    这两条合起来把判定收敛成「至少一条探针修复前失败、修复后通过，且没有探针修复后仍失败」。
    往既有测试文件追加探针时，既有测试的回归会同时出现在预测侧和基线侧之外，
    例如候选修复或参考修复让同文件的既有测试转失败，基线侧没有对应条目，约束照样违反。
    """
    modified = [file.path for file in PatchSet(patch) if not file.is_added_file]
    if modified:
        raise ValueError(
            "补丁修改了既有文件，探针必须全部写进新增的测试文件："
            + "、".join(modified[:3])
            + ("等" if len(modified) > 3 else "")
        )
    return [file.path for file in PatchSet(patch)]


def revert_non_test_changes(repo):
    """还原工作区里所有非测试路径、共享收集文件和被删除文件的改动。

    候选修复验证会临时改生产代码，留在工作区里会让整轮生成被判为非法补丁。
    既有测试文件被删除同样无法进入补丁，一并还原。
    返回被还原的路径，供诊断说明。
    """
    fields = git(repo, "status", "--porcelain", "-z", "--untracked-files=all").split("\0")
    reverted = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        status, name = record[:2], record[3:]
        if status[0] in {"R", "C"}:
            index += 1  # 重命名和复制带一条来源路径
        if not name:
            continue
        deleted = "D" in status
        if not deleted and is_test_path(name) and Path(name).name not in SHARED_COLLECTION_FILES:
            continue
        reverted.append(name)
        target = repo / name
        if status == "??":
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)
        else:
            git(repo, "checkout", "HEAD", "--", name)
    return reverted


def test_patch(repo, state=None):
    git(repo, "add", "-A", "--")
    out = git(repo, "diff", "--cached", "--no-renames", "--name-status", "-z")
    fields = out.rstrip("\0").split("\0") if out else []
    for status, name in zip(fields[::2], fields[1::2]):
        if (status not in {"A", "M"} or not is_test_path(name) or (repo / name).is_symlink()
                or Path(name).name in {"conftest.py", "__init__.py", "sitecustomize.py", "usercustomize.py"}):
            raise ValueError(f"非法改动 {status} {name}")
    restored = []
    for status, name in zip(fields[::2], fields[1::2]):
        # 新增文件没有 HEAD 版本，只需要做路径校验。
        if status == "M" and name.endswith(".py"):
            restored.extend(restore_existing_tests(repo, repo / name))
    if restored:
        git(repo, "add", "-A", "--")
        if state is not None:
            state["restored_existing"] = sorted(set(restored))
    return git(repo, "diff", "--cached", "--no-ext-diff", "--no-color", "--no-renames")
