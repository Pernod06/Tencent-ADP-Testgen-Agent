#!/usr/bin/env python3
"""为 conda 求解卡住的环境镜像预构建一个精简版本，并打成评测器期望的 tag。

老版本 matplotlib 的 environment.yml 带着 pyqt、pygobject、wxpython 和整套 sphinx 文档依赖，
conda-forge 现在的 repodata 让 libmamba 在这些依赖上求解几个小时都出不来。这里从
environment.yml 里去掉这些开发期依赖，用同一份 Dockerfile 和脚本框架构建，再打上
env_image_key，评测器发现镜像已存在就直接复用。
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
UPSTREAM = WORK / "upstream"
DATASET = WORK / "official-verified-eval.json"

sys.path.insert(0, str(UPSTREAM))
sys.path.insert(0, str(UPSTREAM / "src"))

import docker  # noqa: E402

from src.docker_build import BASE_IMAGE_BUILD_DIR, build_image  # noqa: E402
from src.exec_spec import make_exec_spec  # noqa: E402

CLIENT_TIMEOUT = int(os.environ.get("SWT_DOCKER_CLIENT_TIMEOUT", "3600"))
DEFAULT_DROP = (
    "pyqt", "pygobject", "wxpython", "graphviz", "ipywidgets", "pydata-sphinx-theme",
    "sphinx-copybutton", "sphinx-gallery", "sphinx-design", "numpydoc", "colorspacious",
)


def slim(script, drop):
    """从 environment.yml 的依赖列表里去掉指定包。"""
    lines = script.split("\n")
    kept, removed = [], []
    for line in lines:
        match = re.match(r"^  - ([A-Za-z0-9_.\-]+)", line)
        if match and match.group(1).lower() in drop:
            removed.append(match.group(1))
            continue
        kept.append(line)
    return "\n".join(kept), removed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance_ids", nargs="+")
    parser.add_argument("--drop", action="append", default=None, help="要去掉的包名，可重复")
    args = parser.parse_args()
    drop = {name.lower() for name in (args.drop or DEFAULT_DROP)}

    os.chdir(UPSTREAM)
    dataset = {row["instance_id"]: row for row in json.loads(DATASET.read_text())}
    client = docker.from_env(timeout=CLIENT_TIMEOUT)

    for instance_id in args.instance_ids:
        row = dataset[instance_id]
        spec = make_exec_spec({**row, "golden_code_patch": row["patch"]})
        script, removed = slim(spec.env_script, drop)
        temp_name = spec.env_image_key.replace(":latest", ":slim")
        print(f"构建 {instance_id} {spec.env_image_key}，去掉 {removed}", flush=True)
        build_image(
            image_name=temp_name,
            setup_scripts={"setup_env.sh": script},
            dockerfile=spec.env_dockerfile,
            platform=spec.platform,
            client=client,
            build_dir=BASE_IMAGE_BUILD_DIR / temp_name.replace(":", "__"),
        )
        image = client.images.get(temp_name)
        repository, tag = spec.env_image_key.split(":")
        image.tag(repository, tag=tag)
        print("已打标签", spec.env_image_key, flush=True)


if __name__ == "__main__":
    main()
