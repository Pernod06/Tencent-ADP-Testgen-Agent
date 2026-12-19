#!/usr/bin/env python3
"""两轮官方评测的逐题对比，输出可直接贴进报告的 Markdown。

只读官方评测写下的 report.json，缺报告的实例不进对比。
"""

import argparse
import json
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent
LOG_ROOT = BENCHMARK / "work" / "upstream" / "run_instance_swt_logs"


def load_reports(run_id, model):
    root = LOG_ROOT / run_id / model.replace("/", "__")
    reports = {}
    for path in root.glob("*/report.json"):
        reports.update(json.loads(path.read_text()))
    return reports


def metrics(reports):
    resolved = [iid for iid, report in reports.items() if report.get("resolved")]
    coverage = [report["coverage_pred"] for report in reports.values()
                if report.get("coverage_pred") is not None]
    delta = [report["coverage_delta_pred"] for report in reports.values()
             if report.get("coverage_delta_pred") is not None]
    return {
        "total": len(reports),
        "resolved": len(resolved),
        "rate": len(resolved) / len(reports) if reports else 0,
        "coverage": sum(coverage) / len(coverage) if coverage else 0,
        "delta": sum(delta) / len(delta) if delta else 0,
        "resolved_ids": set(resolved),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-run-id", default="v11-official")
    parser.add_argument("--baseline-model", default="tencent-adp-v11")
    parser.add_argument("--run-id", default="select-official")
    parser.add_argument("--model", default="tencent-adp-select")
    parser.add_argument("--out", default=str(BENCHMARK / "work" / "compare-select-vs-v11.md"))
    args = parser.parse_args()

    baseline = metrics(load_reports(args.baseline_run_id, args.baseline_model))
    current = metrics(load_reports(args.run_id, args.model))
    shared = set(baseline["resolved_ids"]) | set(current["resolved_ids"])
    compared = set(load_reports(args.run_id, args.model)) & set(load_reports(args.baseline_run_id,
                                                                           args.baseline_model))
    gained = sorted(iid for iid in compared
                    if iid in current["resolved_ids"] and iid not in baseline["resolved_ids"])
    lost = sorted(iid for iid in compared
                  if iid in baseline["resolved_ids"] and iid not in current["resolved_ids"])

    lines = [
        "# select 轮与 v11 的官方评测对比",
        "",
        f"- 基线 `{args.baseline_run_id}`：{baseline['resolved']}/{baseline['total']} = "
        f"{baseline['rate']:.1%}，Mean coverage {baseline['coverage']:.4f}，ΔC {baseline['delta']:.4f}",
        f"- 本轮 `{args.run_id}`：{current['resolved']}/{current['total']} = "
        f"{current['rate']:.1%}，Mean coverage {current['coverage']:.4f}，ΔC {current['delta']:.4f}",
        f"- 逐题对比 {len(compared)} 题：救回 {len(gained)} 题，丢掉 {len(lost)} 题，"
        f"净增 {len(gained) - len(lost)} 题",
        "",
        "## 救回的题",
        "",
        *(f"- {iid}" for iid in gained),
        "",
        "## 丢掉的题",
        "",
        *(f"- {iid}" for iid in lost),
        "",
    ]
    text = "\n".join(lines)
    Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    print(f"已写入 {args.out}")
    if len(compared) < len(shared):
        print(f"注意：只有 {len(compared)} 题两边都有报告，完整对比要等整轮评测写完 report.json")


if __name__ == "__main__":
    main()
