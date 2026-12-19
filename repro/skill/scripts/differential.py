#!/usr/bin/env python3
"""Run the same probe test on the head and base worktrees and classify the result.

Language-agnostic: you pass the shell command that runs the probe. The script copies
the probe files from head into base (only files that do not already exist there), runs
the command in both trees, removes the files it copied, and prints one JSON object.

Example:
  python3 differential.py --head work/wt/123/head --base work/wt/123/base \
      --probe pkg/foo/bar_probe_test.go \
      --cmd "go test -run '^TestProbe_C3_' -count=1 -timeout 300s ./pkg/foo/"

Classification (see docs/04_verdict.md, section 2):
  head fail + base pass        -> introduced_by_pr=yes
  head fail + base fail        -> introduced_by_pr=no
  head fail + base build error -> introduced_by_pr=new_code
  head pass + base fail        -> fixed_by_pr  (candidate direction is probably wrong)
  head pass + base pass        -> not_reproduced
  head build error             -> probe_broken
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Output patterns that mean "the probe did not build/import", not "the assertion failed".
DEFAULT_BUILD_ERROR = (
    r"\[build failed\]|\[setup failed\]|undefined: |cannot use .* as|too many arguments|not enough arguments"  # go
    r"|ImportError|ModuleNotFoundError|SyntaxError|errors during collection"  # python
    r"|error TS\d+|Cannot find module|SyntaxError"  # ts/js
    r"|COMPILATION ERROR|cannot find symbol|Compilation failed"  # java/kotlin
)


def run(cmd, cwd, timeout):
    try:
        p = subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, out + "\n[timeout]"


def status(rc, out, build_re):
    if rc == 0:
        return "pass"
    if rc != 124 and re.search(build_re, out):
        return "build_error"
    return "fail"


def tail(out, n):
    lines = [l for l in out.splitlines() if l.strip()]
    return "\n".join(lines[-n:])


def classify(head, base):
    if head == "build_error":
        return "probe_broken"
    if base is None:
        return "head_only_" + head
    table = {
        ("fail", "pass"): "introduced_by_pr=yes",
        ("fail", "fail"): "introduced_by_pr=no",
        ("fail", "build_error"): "introduced_by_pr=new_code",
        ("pass", "fail"): "fixed_by_pr",
        ("pass", "pass"): "not_reproduced",
        ("pass", "build_error"): "not_reproduced",
    }
    return table[(head, base)]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--head", required=True, help="head (PR) worktree")
    ap.add_argument("--base", help="base worktree; omit to run head only")
    ap.add_argument("--probe", action="append", default=[], help="probe file path relative to the worktree root (repeatable)")
    ap.add_argument("--cmd", required=True, help="shell command that runs the probe, executed in each worktree root")
    ap.add_argument("--timeout", type=int, default=900, help="seconds per run")
    ap.add_argument("--build-error-regex", default=DEFAULT_BUILD_ERROR)
    ap.add_argument("--tail", type=int, default=25, help="output lines kept per run")
    a = ap.parse_args()

    head_dir = Path(a.head).resolve()
    for rel in a.probe:
        if not (head_dir / rel).is_file():
            sys.exit(f"probe not found in head: {rel}")

    rc, out = run(a.cmd, head_dir, a.timeout)
    head_status = status(rc, out, a.build_error_regex)
    result = {"cmd": a.cmd, "head": {"status": head_status, "rc": rc, "output": tail(out, a.tail)}}

    base_status = None
    if a.base:
        base_dir = Path(a.base).resolve()
        copied = []
        try:
            for rel in a.probe:
                dst = base_dir / rel
                if dst.exists():
                    sys.exit(f"refusing to overwrite existing file in base: {rel}")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(head_dir / rel, dst)
                copied.append(dst)
            rc, out = run(a.cmd, base_dir, a.timeout)
            base_status = status(rc, out, a.build_error_regex)
            result["base"] = {"status": base_status, "rc": rc, "output": tail(out, a.tail)}
        finally:
            for p in copied:
                p.unlink(missing_ok=True)

    result["classification"] = classify(head_status, base_status)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
