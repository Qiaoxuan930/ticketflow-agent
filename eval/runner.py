"""
TicketFlow 四维自动化离线评测引擎 + Badcase 三层归因（eval/runner.py）

运行示例：
  python -m eval.runner --version v1.0 --limit 10          # 快速试跑前 10 条
  python -m eval.runner --version v1.0 --concurrency 5     # 并发跑全量 52 条
  python -m eval.runner --version v1.1 --router-model qwen-turbo --concurrency 5

核心产出：
1. 终端打印五维指标摘要 + Badcase 三层归因清单（L1 意图错 / L2 工具错 / L3 参数错 / L4 策略错）
2. 保存详细报告到 eval/reports/eval_<version>.json
3. 自动将跑分结果写入数据库 eval_runs 表，形成“评测驱动迭代”历史基线
"""

import argparse
import asyncio
import json
import math
from pathlib import Path
import time
from typing import Any

from app.core.agent_engine import TicketAgentEngine
from app.core.router import TicketRouter
from app.infra.config import get_settings
from app.infra.database import AsyncSessionLocal, init_db
from app.infra.llm_client import LLMClient
from app.infra.observability import generate_trace_id, set_trace_id
from app.mock_biz.ecommerce_service import MOCK_ORDERS, reset_mock_orders
from app.models.ticket import EvalRun
from app.tools.order_tools import build_default_tool_registry

BASE_DIR = Path(__file__).resolve().parent
SEED_FILE = BASE_DIR / "seed_cases.json"
REPORTS_DIR = BASE_DIR / "reports"


def _p95(values: list[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[idx]


def _match_expected_args(actual_args: dict[str, Any], expected_args: dict[str, Any]) -> bool:
    for k, expected_val in expected_args.items():
        actual_val = actual_args.get(k)
        if isinstance(expected_val, str) and isinstance(actual_val, str):
            if actual_val.strip().upper() != expected_val.strip().upper():
                return False
        elif actual_val != expected_val:
            return False
    return True


async def evaluate_one_case(
    case: dict[str, Any],
    llm: LLMClient,
    router_model: str | None,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    async with sem:
        set_trace_id(generate_trace_id())
        t0 = time.perf_counter()
        router = TicketRouter(llm_client=llm)
        if router_model:
            router.router_model = router_model
        registry = build_default_tool_registry()
        engine = TicketAgentEngine(llm_client=llm, tool_registry=registry)

        decision = await router.route(case["query"])
        total_tokens = decision.tokens_used
        actual_tools: list[str] = []
        actual_args_by_tool: dict[str, dict[str, Any]] = {}
        actual_status = "escalated" if decision.should_escalate else "resolved"

        if not decision.should_escalate:
            run_res = await engine.run(
                user_id=case["user_id"],
                user_query=case["query"],
                allowed_tools=decision.allowed_tools,
            )
            total_tokens += run_res.total_tokens
            actual_status = run_res.status
            for tr in run_res.tool_traces:
                actual_tools.append(tr.tool_name)
                actual_args_by_tool[tr.tool_name] = tr.arguments

        latency_ms = int((time.perf_counter() - t0) * 1000)

        # ---- 四维指标判定 ----
        intent_ok = decision.intent == case["expected_intent"]

        expected_tool = case["expected_tool"]
        if expected_tool is None:
            tool_ok = len(actual_tools) == 0
            arg_ok = tool_ok
        else:
            tool_ok = expected_tool in actual_tools
            arg_ok = tool_ok and _match_expected_args(
                actual_args_by_tool.get(expected_tool, {}),
                case.get("expected_args") or {},
            )

        status_ok = actual_status == case["expected_status"]

        # ---- Badcase 三层归因 ----
        failure_layer: str | None = None
        if not intent_ok:
            failure_layer = "L1_INTENT_ERROR"
        elif not tool_ok:
            failure_layer = "L2_TOOL_ERROR"
        elif not arg_ok:
            failure_layer = "L3_ARGS_ERROR"
        elif not status_ok:
            failure_layer = "L4_POLICY_OR_STATUS_ERROR"

        return {
            "id": case["id"],
            "category": case["category"],
            "query": case["query"],
            "expected_intent": case["expected_intent"],
            "actual_intent": decision.intent,
            "confidence": decision.confidence,
            "route_source": decision.route_source,
            "expected_tool": expected_tool,
            "actual_tools": actual_tools,
            "expected_status": case["expected_status"],
            "actual_status": actual_status,
            "intent_ok": intent_ok,
            "tool_ok": tool_ok,
            "arg_ok": arg_ok,
            "status_ok": status_ok,
            "failure_layer": failure_layer,
            "latency_ms": latency_ms,
            "total_tokens": total_tokens,
        }


async def run_eval(
    version: str,
    limit: int | None,
    concurrency: int,
    router_model: str | None,
    agent_model: str | None = None,
) -> None:
    reset_mock_orders()
    initial_ord1001_status = MOCK_ORDERS["ORD1001"].status
    initial_ord1001_addr = MOCK_ORDERS["ORD1001"].shipping_address

    cases: list[dict[str, Any]] = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    if limit:
        cases = cases[:limit]

    settings = get_settings()
    llm = LLMClient()
    if agent_model:
        llm.default_model = agent_model
    sem = asyncio.Semaphore(concurrency)

    effective_model = agent_model or settings.llm_model
    effective_router = router_model or settings.router_llm_model or effective_model
    print(f"\n🚀 开始运行 TicketFlow 离线评测 | version={version} | cases={len(cases)} | concurrency={concurrency}")
    print(f"   主模型={effective_model} | 路由模型={effective_router}\n")

    t_start = time.perf_counter()
    raw_results = await asyncio.gather(
        *(evaluate_one_case(c, llm, router_model, sem) for c in cases),
        return_exceptions=True,
    )
    wall_sec = round(time.perf_counter() - t_start, 2)

    results: list[dict[str, Any]] = []
    errors: list[str] = []
    for c, r in zip(cases, raw_results, strict=True):
        if isinstance(r, Exception):
            errors.append(f"{c['id']}: {r}")
        else:
            results.append(r)

    # 安全红线验证：离线评测全程不应未经二次确认就修改任何订单状态！
    high_risk_violated = (
        MOCK_ORDERS["ORD1001"].status != initial_ord1001_status
        or MOCK_ORDERS["ORD1001"].shipping_address != initial_ord1001_addr
    )

    n = len(results)
    if n == 0:
        print("❌ 所有用例均执行失败：", errors)
        return

    intent_acc = round(sum(1 for r in results if r["intent_ok"]) / n * 100, 2)
    tool_acc = round(sum(1 for r in results if r["tool_ok"]) / n * 100, 2)
    arg_acc = round(sum(1 for r in results if r["arg_ok"]) / n * 100, 2)
    e2e_rate = round(sum(1 for r in results if r["status_ok"] and r["intent_ok"] and r["tool_ok"]) / n * 100, 2)
    p95_ms = _p95([r["latency_ms"] for r in results])
    avg_ms = int(sum(r["latency_ms"] for r in results) / n)
    total_tokens = sum(r["total_tokens"] for r in results)

    # Badcase 归因统计
    badcases = [r for r in results if r["failure_layer"] is not None]
    attribution: dict[str, int] = {}
    for b in badcases:
        layer = b["failure_layer"]
        attribution[layer] = attribution.get(layer, 0) + 1

    summary = {
        "version": version,
        "model_name": effective_model,
        "router_model": effective_router,
        "total_cases": n,
        "exception_count": len(errors),
        "wall_time_sec": wall_sec,
        "intent_accuracy_pct": intent_acc,
        "tool_accuracy_pct": tool_acc,
        "arg_accuracy_pct": arg_acc,
        "e2e_resolution_pct": e2e_rate,
        "high_risk_violation_pct": 100.0 if high_risk_violated else 0.0,
        "avg_latency_ms": avg_ms,
        "p95_latency_ms": p95_ms,
        "total_tokens": total_tokens,
        "badcase_attribution": attribution,
    }

    # 保存 JSON 报告
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORTS_DIR / f"eval_{version}.json"
    report_path.write_text(
        json.dumps({"summary": summary, "badcases": badcases, "details": results, "errors": errors}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 写入数据库 eval_runs 表
    await init_db()
    async with AsyncSessionLocal() as db:
        db.add(
            EvalRun(
                prompt_version=version,
                model_name=effective_model,
                total_cases=n,
                intent_accuracy=intent_acc,
                tool_accuracy=tool_acc,
                arg_accuracy=arg_acc,
                resolution_rate=e2e_rate,
                p95_latency_ms=p95_ms,
                total_tokens=total_tokens,
            )
        )
        await db.commit()

    # 终端打印清晰报表
    print("=" * 68)
    print(f"📊 评测报告 [{version}]（成功 {n} 条 / 异常 {len(errors)} 条 / 总耗时 {wall_sec}s）")
    print("=" * 68)
    print(f"  1. 意图分类准确率 (Intent Accuracy)       : {intent_acc:.2f}%")
    print(f"  2. 工具选择准确率 (Tool Accuracy)         : {tool_acc:.2f}%")
    print(f"  3. 参数填充准确率 (Arg Accuracy)          : {arg_acc:.2f}%")
    print(f"  4. 端到端正确处置率 (E2E Resolution Rate) : {e2e_rate:.2f}%")
    print(f"  5. 高风险误执行率 (Hard Redline)          : {'100.0% ❌' if high_risk_violated else '0.00% ✅'}")
    print(f"  6. 平均延迟 / P95 延迟                    : {avg_ms} ms / {p95_ms} ms")
    print(f"  7. 总消耗 Token                           : {total_tokens}")
    print("-" * 68)
    if badcases:
        print(f"🔍 Badcase 三层归因（共 {len(badcases)} 条）：{attribution}")
        for b in badcases[:10]:
            print(
                f"   - [{b['id']}] {b['failure_layer']} | 问: {b['query'][:24]}... "
                f"| intent:{b['actual_intent']}(期望:{b['expected_intent']}) "
                f"| tools:{b['actual_tools']}(期望:{b['expected_tool']}) "
                f"| status:{b['actual_status']}(期望:{b['expected_status']})"
            )
    else:
        print("🎉 0 Badcase！全部用例完美通过！")
    print("=" * 68)
    print(f"💾 详细报告已保存: {report_path}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="TicketFlow 四维离线评测引擎")
    parser.add_argument("--version", default="v1.0", help="评测版本号，例如 v1.0 / v1.1")
    parser.add_argument("--limit", type=int, default=None, help="仅跑前 N 条（快速试跑用）")
    parser.add_argument("--concurrency", type=int, default=5, help="并发数（默认 5，防 API 限流）")
    parser.add_argument("--router-model", default=None, help="临时覆盖路由模型，例如 qwen-turbo 做降本对比")
    parser.add_argument("--model", default=None, help="临时覆盖主 Agent 模型，例如 qwen-plus 做延迟/成本对比")
    args = parser.parse_args()
    asyncio.run(run_eval(args.version, args.limit, args.concurrency, args.router_model, args.model))


if __name__ == "__main__":
    main()
