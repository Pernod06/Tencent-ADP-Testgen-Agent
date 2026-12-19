#!/usr/bin/env python3
"""为隔离构建会失败的实例预构建镜像，并打成评测器期望的 tag。

pip 的隔离构建环境会装最新的 setuptools，它已经不带 pkg_resources。老 commit 的
setup 脚本在构建期 import pkg_resources 就会失败。这里用环境里自带的 setuptools
构建同一份 Dockerfile 和 setup_repo.sh，再打上评测器计算的实例镜像 tag，评测器
发现镜像已存在就直接复用。
"""

import argparse
import json
import os
import sys
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
UPSTREAM = WORK / "upstream"
DATASET = WORK / "official-verified-eval.json"

sys.path.insert(0, str(UPSTREAM))
sys.path.insert(0, str(UPSTREAM / "src"))

import docker  # noqa: E402

from src.docker_build import INSTANCE_IMAGE_BUILD_DIR, build_image  # noqa: E402
from src.exec_spec import make_exec_spec  # noqa: E402

CLIENT_TIMEOUT = int(os.environ.get("SWT_DOCKER_CLIENT_TIMEOUT", "3600"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance_ids", nargs="+")
    args = parser.parse_args()

    os.chdir(UPSTREAM)
    dataset = {row["instance_id"]: row for row in json.loads(DATASET.read_text())}
    client = docker.from_env(timeout=CLIENT_TIMEOUT)

    for instance_id in args.instance_ids:
        row = dataset[instance_id]
        spec = make_exec_spec({**row, "golden_code_patch": row["patch"]})
        temp_name = spec.instance_image_key.replace(":latest", ":prebuild")
        # 保留隔离构建（否则缺 jinja2 之类的构建依赖），只把隔离环境里的 setuptools
        # 钉成 conda 环境自带的版本，老 commit 的 setup 脚本依赖 pkg_resources 和
        # setuptools.package_index，新版 setuptools 两个都没有。
        pin = ("/opt/miniconda3/envs/testbed/bin/python -c "
               "\"import setuptools; print('setuptools==' + setuptools.__version__)\" "
               "> /root/pip-constraints.txt\n"
               "export PIP_CONSTRAINT=/root/pip-constraints.txt\n")
        repo_script = pin + spec.repo_script
        build_dir = INSTANCE_IMAGE_BUILD_DIR / temp_name.replace(":", "__")
        print("构建", instance_id, temp_name, flush=True)
        build_image(
            image_name=temp_name,
            setup_scripts={"setup_repo.sh": repo_script},
            dockerfile=spec.instance_dockerfile,
            platform=spec.platform,
            client=client,
            build_dir=build_dir,
        )
        image = client.images.get(temp_name)
        repository, tag = spec.instance_image_key.split(":")
        image.tag(repository, tag=tag)
        print("已打标签", spec.instance_image_key, flush=True)


if __name__ == "__main__":
    main()
