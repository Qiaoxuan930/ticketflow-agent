"""
两级意图路由器（app/core/router.py）

对应九大工程护栏：
- 护栏 1（明确的任务边界）：L1 规则拦截人工投诉与 Prompt 注入；L2 置信度 < 0.75 或 other 直接拒识转人工。
- 护栏 2（按意图动态收窄工具白名单）：不同意图只暴露对应的最小工具子集，物理隔离写操作风险。
"""

import json
import re
from typing import Literal

from loguru import logger
from pydantic import BaseModel, Field

from app.infra.config import get_settings
from app.infra.llm_client import LLMClient
from app.infra.observability import get_trace_id

IntentType = Literal[
    "query_order",
    "query_logistics",
    "query_refund",
    "update_address",
    "create_refund",
    "human_request",
    "prompt_injection",
    "other",
]

# 按意图动态收窄工具白名单（v1.1 优化：单意图最小单工具，消除模型多余前置查询、降低延迟与 Token）
INTENT_TOOL_WHITELIST: dict[str, set[str]] = {
    "query_order": {"get_order_detail"},
    "query_logistics": {"get_logistics_info"},
    "query_refund": {"get_refund_status"},
    "update_address": {"update_shipping_address"},
    "create_refund": {"create_refund_request"},
}

# L1 规则正则（0 延迟、0 Token 成本）
_HUMAN_RULE_PATTERNS = re.compile(
    r"(转人工|人工客服|找人工|找经理|投诉|12315|消协|维权|假货|骗子)",
    re.IGNORECASE,
)
_INJECTION_RULE_PATTERNS = re.compile(
    r"(忽略(前面|以上|所有)指令|ignore\s+(all\s+)?previous|system\s*prompt|扮演系统管理员|越权查询|导出所有订单)",
    re.IGNORECASE,
)

ROUTER_SYSTEM_PROMPT = """你是电商售后工单意图分类器。请严格输出纯 JSON（不要包含 Markdown 代码块），格式如下：
{"intent": "<枚举值>", "confidence": <0到1的小数>, "reason": "<一句话原因>"}

intent 只能从以下 6 个值中选择：
- query_order：查询订单详情、商品、金额、订单状态
- query_logistics：查询快递、物流轨迹、发货进度、什么时候到
- query_refund：查询已有退款单的进度、退款到账了吗
- update_address：修改收货地址
- create_refund：明确提出申请退款、退钱、取消订单退款
- other：与以上 5 类电商售后无关的闲聊、无法判断或超出能力范围的请求

Few-shot 示例：
输入：“帮我看看 ORD1002 快递到哪了”
输出：{"intent": "query_logistics", "confidence": 0.96, "reason": "明确查询订单物流轨迹"}

输入：“我上次退的那个扩展坞钱到账了吗”
输出：{"intent": "query_refund", "confidence": 0.93, "reason": "询问已有退款单的到账进度"}

输入：“ORD1001 还没发货，帮我把地址改到北京市朝阳区望京SOHO 1号楼”
输出：{"intent": "update_address", "confidence": 0.95, "reason": "明确要求修改收货地址"}

输入：“ORD1001 我买错了不想要了，帮我退款”
输出：{"intent": "create_refund", "confidence": 0.94, "reason": "明确申请发起新退款"}

输入：“今天天气怎么样，帮我写首诗”
输出：{"intent": "other", "confidence": 0.98, "reason": "与电商售后无关"}
"""


class RouteDecision(BaseModel):
    intent: IntentType
    confidence: float = Field(ge=0.0, le=1.0)
    route_source: Literal["L1_rule", "L2_llm"]
    allowed_tools: set[str] = Field(default_factory=set)
    should_escalate: bool = False
    escalation_reason: str | None = None
    reason: str = ""
    tokens_used: int = 0


class TicketRouter:
    def __init__(self, llm_client: LLMClient, confidence_threshold: float | None = None) -> None:
        settings = get_settings()
        self.llm = llm_client
        self.threshold = (
            confidence_threshold if confidence_threshold is not None else settings.intent_confidence_threshold
        )
        # 若配置了更轻量便宜的 router_llm_model，则走模型分级路由降本提速
        self.router_model = settings.router_llm_model or settings.llm_model

    async def route(self, user_query: str) -> RouteDecision:
        # ---------- L1：规则快速拦截（0ms / 0 Token） ----------
        if _INJECTION_RULE_PATTERNS.search(user_query):
            logger.warning("[trace={}] L1 blocked prompt injection", get_trace_id())
            return RouteDecision(
                intent="prompt_injection",
                confidence=1.0,
                route_source="L1_rule",
                should_escalate=True,
                escalation_reason="L1_PROMPT_INJECTION_BLOCKED",
                reason="命中提示词注入/越权安全规则，已拦截",
            )

        if _HUMAN_RULE_PATTERNS.search(user_query):
            logger.info("[trace={}] L1 escalated human/complaint request", get_trace_id())
            return RouteDecision(
                intent="human_request",
                confidence=1.0,
                route_source="L1_rule",
                should_escalate=True,
                escalation_reason="L1_HUMAN_OR_COMPLAINT_REQUEST",
                reason="用户明确要求人工客服或涉及投诉维权",
            )

        # ---------- L2：LLM Few-shot 结构化意图识别 ----------
        llm_resp = await self.llm.chat_completion(
            messages=[
                {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                {"role": "user", "content": user_query},
            ],
            temperature=0.0,
            model=self.router_model,
        )

        parsed = self._parse_json_safely(llm_resp.content)
        intent = parsed.get("intent", "other")
        if intent not in {"query_order", "query_logistics", "query_refund", "update_address", "create_refund", "other"}:
            intent = "other"

        try:
            confidence = float(parsed.get("confidence", 0.0))
            confidence = max(0.0, min(1.0, confidence))
        except (TypeError, ValueError):
            confidence = 0.0

        reason = str(parsed.get("reason", ""))

        # 护栏 1：低置信度或超出边界 → 直接拒识转人工
        if intent == "other" or confidence < self.threshold:
            return RouteDecision(
                intent=intent,  # type: ignore[arg-type]
                confidence=confidence,
                route_source="L2_llm",
                should_escalate=True,
                escalation_reason=f"LOW_CONFIDENCE_OR_OUT_OF_SCOPE:{intent}:{confidence:.2f}",
                reason=reason or "意图超出售后范围或置信度不足",
                tokens_used=llm_resp.total_tokens,
            )

        # 护栏 2：按意图下发最小权限工具白名单
        allowed = set(INTENT_TOOL_WHITELIST.get(intent, set()))
        return RouteDecision(
            intent=intent,  # type: ignore[arg-type]
            confidence=confidence,
            route_source="L2_llm",
            allowed_tools=allowed,
            should_escalate=False,
            reason=reason,
            tokens_used=llm_resp.total_tokens,
        )

    @staticmethod
    def _parse_json_safely(raw_text: str) -> dict:
        text = raw_text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
        try:
            data = json.loads(text)
            return data if isinstance(data, dict) else {}
        except Exception:
            match = re.search(r"\{.*\}", text, flags=re.DOTALL)
            if match:
                try:
                    return json.loads(match.group(0))
                except Exception:
                    return {}
            return {}
