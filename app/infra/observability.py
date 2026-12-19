"""
可观测性与敏感数据保护模块（app/infra/observability.py）

对应九大工程护栏：
- 护栏 6（日志与 Trace）：基于 contextvars 实现异步安全的全链路 trace_id。
- 护栏 9（敏感数据保护）：对手机号、收货地址等 PII 敏感字段做正则掩码脱敏。
"""

from contextvars import ContextVar
import re
import uuid

# ContextVar 在 asyncio 并发下天然按协程隔离，不同用户请求绝不会串号
_trace_id_ctx: ContextVar[str] = ContextVar("trace_id", default="-")

_PHONE_PATTERN = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")


def generate_trace_id() -> str:
    return f"tr_{uuid.uuid4().hex[:12]}"


def set_trace_id(trace_id: str) -> None:
    _trace_id_ctx.set(trace_id)


def get_trace_id() -> str:
    return _trace_id_ctx.get()


def mask_phone(phone: str) -> str:
    """将 11 位手机号脱敏为 138****5678"""
    return _PHONE_PATTERN.sub(r"\1****\2", phone)


def mask_address(address: str) -> str:
    """保留省市前缀，隐藏详细门牌号"""
    if len(address) <= 6:
        return "***"
    return address[:6] + "******"


def mask_pii_text(text: str) -> str:
    """对任意日志文本中的手机号等 PII 做脱敏"""
    return _PHONE_PATTERN.sub(r"\1****\2", text)
