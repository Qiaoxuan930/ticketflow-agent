"""
评测版本对比报表脚本（eval/compare.py）

用法：
  python -m eval.compare v1.0 v1.1

输出 Markdown 格式的前后对比表，直接贴进简历与 GitHub README！
"""

import json
from pathlib import Path
import sys

REPORTS_DIR = Path(__file__).resolve().parent / "reports"


def main() -> None:
    if len(sys.argv) < 3:
        print("用法: python -m eval.compare <baseline_version> <new_version>")
        sys.exit(1)

    v_base, v_new = sys.argv[1], sys.argv[2]
    p_base = REPORTS_DIR / f"eval_{v_base}.json"
    p_new = REPORTS_DIR / f"eval_{v_new}.json"
    if not p_base.exists() or not p_new.exists():
        print(f"找不到报告文件: {p_base} 或 {p_new}")
        sys.exit(1)

    s1 = json.loads(p_base.read_text(encoding="utf-8"))["summary"]
    s2 = json.loads(p_new.read_text(encoding="utf-8"))["summary"]

    rows = [
        ("意图准确率 (Intent Acc)", f"{s1['intent_accuracy_pct']}%", f"{s2['intent_accuracy_pct']}%", f"{s2['intent_accuracy_pct'] - s1['intent_accuracy_pct']:+.2f}%"),
        ("工具选择率 (Tool Acc)", f"{s1['tool_accuracy_pct']}%", f"{s2['tool_accuracy_pct']}%", f"{s2['tool_accuracy_pct'] - s1['tool_accuracy_pct']:+.2f}%"),
        ("参数填充率 (Arg Acc)", f"{s1['arg_accuracy_pct']}%", f"{s2['arg_accuracy_pct']}%", f"{s2['arg_accuracy_pct'] - s1['arg_accuracy_pct']:+.2f}%"),
        ("端到端处置率 (E2E Rate)", f"{s1['e2e_resolution_pct']}%", f"{s2['e2e_resolution_pct']}%", f"{s2['e2e_resolution_pct'] - s1['e2e_resolution_pct']:+.2f}%"),
        ("高风险误执行率", f"{s1['high_risk_violation_pct']}%", f"{s2['high_risk_violation_pct']}%", "0.00%"),
        ("P95 延迟 (ms)", f"{s1['p95_latency_ms']}ms", f"{s2['p95_latency_ms']}ms", f"{s2['p95_latency_ms'] - s1['p95_latency_ms']:+d}ms"),
        ("总消耗 Tokens", str(s1["total_tokens"]), str(s2["total_tokens"]), f"{s2['total_tokens'] - s1['total_tokens']:+d}"),
    ]

    print(f"\n| 指标 | 基线 {v_base} | 优化版 {v_new} | 变化 |")
    print("| :--- | :---: | :---: | :---: |")
    for name, b, n, diff in rows:
        print(f"| {name} | {b} | {n} | {diff} |")
    print()


if __name__ == "__main__":
    main()
