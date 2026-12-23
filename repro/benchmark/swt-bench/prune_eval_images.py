#!/usr/bin/env python3
"""评测期间的旁路清理：删掉已经跑完的实例镜像。

官方评测器的 should_remove 只认 sweb.* 前缀，exec.eval.* 实例镜像永远不会被回收。
vfs 存储下每个实例镜像几 GB，全量评测会把磁盘写满（上一轮 182 个实例因此报
no space left on device）。这里按实例判定完成状态，只删没有容器引用的镜像。
"""

import argparse
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
UPSTREAM = WORK / "upstream"
DATASET = WORK / "official-verified-eval.json"

sys.path.insert(0, str(UPSTREAM))
sys.path.insert(0, str(UPSTREAM / "src"))

import docker  # noqa: E402

from src.constants import RUN_INSTANCE_LOG_DIR  # noqa: E402
from src.exec_spec import make_exec_spec  # noqa: E402
from src.utils import get_test_directives  # noqa: E402
from run_evaluation import test_directive_id  # noqa: E402

CLIENT_TIMEOUT = int(os.environ.get("SWT_DOCKER_CLIENT_TIMEOUT", "3600"))
DEFAULT_LOW_GB = float(os.environ.get("SWT_PRUNE_EVAL_LOW_GB", "300"))


def image_key(instance, repo):
    return make_exec_spec({**instance, "golden_code_patch": ""}).instance_image_key


def done(instance_id, model, run_id, repo, gold_directive=None):
    pre = RUN_INSTANCE_LOG_DIR / run_id / f"pred_pre__{model}" / instance_id
    post = RUN_INSTANCE_LOG_DIR / run_id / f"pred_post__{model}" / instance_id
    if not ((pre / "test_output.txt").exists() and (post / "test_output.txt").exists()):
        return False
    directive = test_directive_id(get_test_directives((pre / "model_patch.diff").read_text(), repo))
    if not all((RUN_INSTANCE_LOG_DIR / side / instance_id / directive / "test_output.txt").exists()
               for side in ("base_pre", "base_post")):
        return False
    # 带 gold 重评时，gold_pre / gold_post 排在 base 之前执行，但它们的日志在
    # run_id 之外共享。旧判定只看 base，pred 日志一复制到位就会立刻把镜像删掉，
    # 后面 gold 跑不起来。这里必须一起判。
    if gold_directive is None:
        return True
    return all((RUN_INSTANCE_LOG_DIR / side / instance_id / gold_directive / "test_output.txt").exists()
               for side in ("gold_pre", "gold_post"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--interval", type=int, default=120)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--with-gold", action="store_true",
                        help="带 gold 重评时启用：gold_pre/gold_post 日志齐了才算收口")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要清理的镜像，不删除")
    parser.add_argument("--low-gb", type=float, default=DEFAULT_LOW_GB,
                        help="仅在 /data 可用空间低于该值时清理镜像")
    parser.add_argument("--force", action="store_true",
                        help="忽略磁盘水位，立即清理已收口实例镜像")
    parser.add_argument("--once", action="store_true", help="只跑一轮就退出")
    args = parser.parse_args()

    predictions_path = Path(args.predictions).resolve()
    os.chdir(UPSTREAM)
    dataset = {row["instance_id"]: row for row in json.loads(DATASET.read_text())}

    def prune(key):
        if args.dry_run:
            print(time.strftime("%F %T"), "将清理", key, flush=True)
            return
        try:
            docker.from_env(timeout=CLIENT_TIMEOUT).images.remove(key, force=True)
            print(time.strftime("%F %T"), "已清理", key, flush=True)
        except Exception as error:
            print(time.strftime("%F %T"), "跳过", key, type(error).__name__, str(error)[:80], flush=True)

    while True:
        free_gb = shutil.disk_usage("/data").free / (1024 ** 3)
        if not args.force and free_gb >= args.low_gb:
            if args.once:
                print(
                    time.strftime("%F %T"),
                    f"磁盘充足，跳过清理：{free_gb:.1f} GiB >= {args.low_gb:.1f} GiB",
                    flush=True,
                )
                break
            time.sleep(args.interval)
            continue
        try:
            # 预测文件会随生成持续增长，每轮都要重读，否则新提交的实例镜像永远收不掉。
            predictions = [json.loads(line) for line in predictions_path.read_text().splitlines() if line.strip()]
            client = docker.from_env(timeout=CLIENT_TIMEOUT)
            used = {container.image.id for container in client.containers.list(all=True)}
            existing = {tag for image in client.images.list() for tag in image.tags}
            pending = []
            for row in predictions:
                iid = row["instance_id"]
                model = row["model_name_or_path"].replace("/", "__")
                if iid not in dataset:
                    continue
                gold_directive = None
                if args.with_gold:
                    gold_directive = test_directive_id(
                        get_test_directives(dataset[iid]["test_patch"], dataset[iid]["repo"]))
                if not done(iid, model, args.run_id, dataset[iid]["repo"], gold_directive):
                    continue
                key = image_key(dataset[iid], dataset[iid]["repo"])
                if key not in existing:
                    continue
                try:
                    if client.images.get(key).id not in used:
                        pending.append(key)
                except docker.errors.ImageNotFound:
                    # 镜像在列举和读取之间被别的清理删掉，跳过即可。
                    continue
            if pending:
                print(time.strftime("%F %T"), "待清理", len(pending), flush=True)
                with ThreadPoolExecutor(max_workers=args.workers) as pool:
                    list(pool.map(prune, pending))
        except Exception as error:
            print(time.strftime("%F %T"), "本轮跳过", type(error).__name__, str(error)[:120], flush=True)
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
