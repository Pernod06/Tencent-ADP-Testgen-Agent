#!/usr/bin/env python3
"""守护环境镜像构建。

老仓库的 environment.yml 会让 conda 求解卡死几个小时，生成和评测都会堵在这上面。
这个守护做三件事：

1. 预构建的 :slim 镜像丢了 :latest tag 就补回去（构建同一个 tag 会把旧 tag 摘掉）。
2. 发现某个环境镜像的构建日志停在 “Solving environment” 超过阈值，就用精简依赖
   预构建一份 :slim 并打成 :latest。
3. 预构建完成后杀掉卡住的 conda 进程，让下一个 worker 直接复用镜像。
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
UPSTREAM = WORK / "upstream"
DATASET = WORK / "official-verified-eval.json"
BUILD_LOGS = BENCHMARK / "image_build_logs" / "base"
PROC = Path("/proc")

sys.path.insert(0, str(UPSTREAM))
sys.path.insert(0, str(UPSTREAM / "src"))

import docker  # noqa: E402

from src.exec_spec import make_exec_spec  # noqa: E402

CLIENT_TIMEOUT = int(os.environ.get("SWT_DOCKER_CLIENT_TIMEOUT", "3600"))
STUCK_SECONDS = int(os.environ.get("SWT_CONDA_STUCK_SECONDS", "900"))


def conda_processes():
    found = []
    hertz = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
    uptime = float((PROC / "uptime").read_text().split()[0])
    for entry in PROC.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # cmdline 用 NUL 分隔参数，先还原成空格再匹配。
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", "replace").replace("\0", " ")
            if "conda-env create" not in cmdline:
                continue
            elapsed = uptime - int((entry / "stat").read_text().split()[21]) / hertz
            found.append((int(entry.name), elapsed))
        except Exception:
            continue
    return found


def stuck_env_keys():
    """构建日志停在求解阶段且超过阈值的 env key。"""
    now = time.time()
    stuck = []
    for log in BUILD_LOGS.glob("exec.env.*__latest/build_image.log"):
        try:
            text = log.read_text(errors="replace")
        except Exception:
            continue
        if "Solving environment" not in text or "Image built successfully" in text or "BuildError" in text:
            continue
        if now - log.stat().st_mtime > STUCK_SECONDS:
            stuck.append(log.parent.name.replace("__latest", ""))
    return stuck


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    client = docker.from_env(timeout=CLIENT_TIMEOUT)
    rows = json.loads(DATASET.read_text())
    key_to_instance = {}
    for row in rows:
        key_to_instance.setdefault(make_exec_spec({**row, "golden_code_patch": row["patch"]}).env_image_key.split(":")[0], row["instance_id"])
    attempted = {}

    while True:
        try:
            for image in client.images.list():
                for tag in image.tags:
                    if tag.startswith("exec.env") and tag.endswith(":slim"):
                        repository = tag[: -len(":slim")]
                        if f"{repository}:latest" not in image.tags:
                            image.tag(repository, tag="latest")
                            print(time.strftime("%F %T"), "补回 tag", f"{repository}:latest", flush=True)
            handled = False
            for key in stuck_env_keys():
                try:
                    client.images.get(f"{key}:slim")
                    # 精简镜像已经在，直接让卡住的构建失败，下一个 worker 会复用镜像。
                    handled = True
                    continue
                except docker.errors.ImageNotFound:
                    pass
                instance_id = key_to_instance.get(key)
                if not instance_id:
                    print(time.strftime("%F %T"), "找不到使用该环境的实例", key, flush=True)
                    continue
                # 同一个环境一小时内只试一次预构建，避免精简构建自己也卡住时反复堆积。
                if time.time() - attempted.get(key, 0) < 3600:
                    continue
                attempted[key] = time.time()
                print(time.strftime("%F %T"), "预构建精简环境镜像", key, instance_id, flush=True)
                if args.dry_run:
                    continue
                try:
                    subprocess.run([sys.executable, str(BENCHMARK / "prebuild_env_image.py"), instance_id],
                                   cwd=BENCHMARK, env={**os.environ, "DOCKER_HOST": os.environ.get("DOCKER_HOST", "")},
                                   timeout=1500)
                except subprocess.TimeoutExpired:
                    print(time.strftime("%F %T"), "预构建超时", key, flush=True)
                handled = True
            # 只在刚处理过卡住的环境时才杀 conda，避免误伤正常的慢构建。
            if handled:
                for pid, elapsed in conda_processes():
                    if elapsed > STUCK_SECONDS:
                        os.kill(pid, signal.SIGTERM)
                        print(time.strftime("%F %T"), f"杀掉求解 {elapsed:.0f} 秒的 conda 进程 {pid}", flush=True)
        except Exception as error:
            print(time.strftime("%F %T"), "本轮跳过", type(error).__name__, str(error)[:120], flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
