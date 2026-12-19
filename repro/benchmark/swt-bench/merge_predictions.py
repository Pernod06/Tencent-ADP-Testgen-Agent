#!/usr/bin/env python3
"""把生成目录里逐题的 prediction.jsonl 合并成一份可提交的预测文件。

合并时按实例 ID 去重，补丁为空的条目直接丢弃，并核对每个 ID 都在官方 433 题里。
"""

import argparse
import json
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent
DATASET = BENCHMARK / "work" / "official-verified-eval.json"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case_roots", nargs="+", help="生成运行目录，可给多个，后者覆盖前者")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    dataset = {row["instance_id"] for row in json.loads(DATASET.read_text())}
    merged = {}
    for root in args.case_roots:
        for path in sorted(Path(root).glob("*/prediction.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                if row.get("model_patch"):
                    merged[row["instance_id"]] = row

    unknown = sorted(set(merged) - dataset)
    if unknown:
        print("不在官方数据集里的实例：", unknown)
    rows = [merged[iid] for iid in sorted(merged) if iid in dataset]
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    pending = output.with_suffix(output.suffix + ".tmp")
    pending.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    pending.replace(output)
    print(f"合并 {len(rows)} 条预测，覆盖 {len(rows)}/{len(dataset)} 题，模型名 {rows[0]['model_name_or_path'] if rows else '-'}")
    print(f"输出 {output}")


if __name__ == "__main__":
    main()
