"""
全局统一结构化返回与错误契约（app/schemas/common.py）

对应九大工程护栏：
- 护栏 4（结构化错误返回）：统一 API ErrorResponse 与 ToolResult，绝不暴露裸异常堆栈。
"""

from typing import Any
from pydantic import BaseModel, Field


class ErrorResponse(BaseModel):
    error_code: str = Field(..., description="机器可读错误码，如 UPSTREAM_LLM_ERROR")
    message: str = Field(..., description="人类可读错误说明")
    trace_id: str = Field(..., description="全链路追踪 ID，便于排障定位")


class ToolResult(BaseModel):
    """所有业务工具的统一返回结构，方便 Agent 引擎记录审计并回喂模型"""

    ok: bool
    error_code: str | None = None
    error_msg: str | None = None
    data: dict[str, Any] | None = None

    def to_observation(self) -> str:
        """序列化为喂给大模型的 JSON 字符串"""
        return self.model_dump_json(exclude_none=True)
