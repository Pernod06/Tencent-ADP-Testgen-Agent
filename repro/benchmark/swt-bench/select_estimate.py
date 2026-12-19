#!/usr/bin/env python3
"""用上一轮官方报告估算挑选后的成绩，不参与挑选本身。

挑选器看不到参考修复，官方报告里有。这里只做事后估算：单条探针在参考修复下的
状态和它在整份补丁里的状态一致，所以「选中的那条是不是 FAIL_TO_PASS」可以直接查报告。
"""

import argparse
import json
from pathlib import Path

BENCHMARK = Path(__file__).resolve().parent
WORK = BENCHMARK / "work"
LOG_ROOT = WORK / "upstream" / "run_instance_swt_logs"


def function_name(test_id):
    return test_id.partition("[")[0].split("::")[-1].split(" ", 1)[0]


def load_reports(run_id, model):
    root = LOG_ROOT / run_id / model.replace("/", "__")
    reports = {}
    for path in root.glob("*/report.json"):
        report = json.loads(path.read_text())
        reports.update(report)
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection", required=True)
    parser.add_argument("--run-id", default="v11-official")
    parser.add_argument("--model", default="tencent-adp-v11")
    parser.add_argument("--out", help="把逐题估算写到这个文件")
    args = parser.parse_args()

    records = json.loads(Path(args.selection).read_text())
    reports = load_reports(args.run_id, args.model)
    rows = []
    for instance_id, record in sorted(records.items()):
        report = reports.get(instance_id)
        if report is None:
            rows.append({"instance_id": instance_id, "status": "no_report"})
            continue
        pred = report.get("tests_pred") or {}
        status_by_name = {}
        for key in ("FAIL_TO_PASS", "FAIL_TO_FAIL", "PASS_TO_FAIL", "PASS_TO_PASS"):
            for test_id in pred.get(key, []):
                status_by_name[function_name(test_id)] = key
        selected = record.get("selected")
        name = function_name(selected) if selected else None
        status = status_by_name.get(name, "UNMATCHED") if name else "KEEP"
        candidates = [function_name(item) for item in record.get("candidates") or []]
        oracle = bool(candidates) and any(item in status_by_name and status_by_name[item] == "FAIL_TO_PASS"
                                          for item in candidates)
        # 只提交选中的这一条：它在参考修复下是 FAIL_TO_PASS 就算解决，
        # 其余探针带来的 FAIL_TO_FAIL / PASS_TO_FAIL 随它们一起离开补丁。
        # 保持原补丁的题目直接沿用上一轮结论。
        if status == "KEEP":
            resolved_after = bool(report.get("resolved"))
        else:
            resolved_after = status == "FAIL_TO_PASS"
        rows.append({
            "instance_id": instance_id,
            "method": record.get("method"),
            "selected": selected,
            "status": status,
            "resolved_before": bool(report.get("resolved")),
            "resolved_after": resolved_after,
            "oracle": oracle or (status == "KEEP" and bool(report.get("resolved"))),
            "candidates": len(record.get("candidates") or []),
        })

    counted = [row for row in rows if row["status"] != "no_report"]
    before = sum(row["resolved_before"] for row in counted)
    after = sum(row["resolved_after"] for row in counted)
    print(f"报告齐全 {len(counted)}/{len(rows)}")
    print(f"挑选前 resolved {before}/{len(counted)} = {before / len(counted):.3%}")
    print(f"挑选后 resolved {after}/{len(counted)} = {after / len(counted):.3%}")
    by_method = {}
    for row in counted:
        bucket = by_method.setdefault(row["method"], [0, 0])
        bucket[0] += 1
        bucket[1] += row["resolved_after"]
    for method, (total, resolved) in sorted(by_method.items()):
        print(f"  {method}: {resolved}/{total}")
    lost = [row["instance_id"] for row in counted if row["resolved_before"] and not row["resolved_after"]]
    gained = [row["instance_id"] for row in counted if not row["resolved_before"] and row["resolved_after"]]
    ceiling = sum(1 for row in counted if row["oracle"])
    print(f"丢掉 {len(lost)} 题：{' '.join(lost[:10])}")
    print(f"新救回 {len(gained)} 题：{' '.join(gained[:10])}")
    print(f"理论上限 {ceiling}/{len(counted)} = {ceiling / len(counted):.3%}")
    if args.out:
        summary = {
            "total": len(counted),
            "before": before,
            "after": after,
            "before_rate": round(before / len(counted) * 100, 2),
            "after_rate": round(after / len(counted) * 100, 2),
            "lost": lost,
            "gained": gained,
            "ceiling": ceiling,
        }
        Path(args.out).write_text(json.dumps({"summary": summary, "rows": rows},
                                             ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
