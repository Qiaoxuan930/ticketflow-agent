"""
监控与评测大盘聚合接口（app/api/metrics.py）

提供实时工单分布、自动解决率、P95 延迟、Token 成本与最新离线评测跑分，供工作台监控面板展示。
"""

import math
from typing import Any
from fastapi import APIRouter, Depends
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.database import get_db_session
from app.models.ticket import EvalRun, Ticket

router = APIRouter(prefix="/api/v1/metrics", tags=["metrics"])


@router.get("/overview")
async def get_metrics_overview(db: AsyncSession = Depends(get_db_session)) -> dict[str, Any]:
    tickets = (await db.execute(select(Ticket))).scalars().all()
    total = len(tickets)
    status_counts: dict[str, int] = {}
    latencies: list[int] = []
    total_tokens = 0

    for t in tickets:
        status_counts[t.status] = status_counts.get(t.status, 0) + 1
        if t.total_latency_ms > 0:
            latencies.append(t.total_latency_ms)
        total_tokens += t.total_tokens

    resolved = status_counts.get("resolved", 0)
    escalated = status_counts.get("escalated", 0)
    pending_cfm = status_counts.get("pending_confirmation", 0)

    p95_ms = 0
    if latencies:
        ordered = sorted(latencies)
        p95_ms = ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]

    eval_rows = (await db.execute(select(EvalRun).order_by(desc(EvalRun.id)).limit(5))).scalars().all()

    return {
        "total_tickets": total,
        "status_counts": status_counts,
        "auto_resolution_rate_pct": round(resolved / total * 100, 1) if total else 0.0,
        "escalation_rate_pct": round(escalated / total * 100, 1) if total else 0.0,
        "pending_confirmation_count": pending_cfm,
        "p95_latency_ms": p95_ms,
        "total_tokens": total_tokens,
        "recent_eval_runs": [
            {
                "version": e.prompt_version,
                "model": e.model_name,
                "total_cases": e.total_cases,
                "intent_accuracy": e.intent_accuracy,
                "tool_accuracy": e.tool_accuracy,
                "arg_accuracy": e.arg_accuracy,
                "resolution_rate": e.resolution_rate,
                "p95_latency_ms": e.p95_latency_ms,
                "total_tokens": e.total_tokens,
            }
            for e in eval_rows
        ],
    }
