"""
工具白名单注册表（app/tools/registry.py）

Day 2 升级：
- 支持高风险写操作的前置风控预检钩子（precheck），在进入 HITL 挂起前先验业务规则与权限；
- 暴露 validate_arguments() 供 Agent 引擎在拦截 WRITE 工具时先行做强校验。
"""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ValidationError

from app.schemas.common import ToolResult

ToolHandler = Callable[[BaseModel, str], Awaitable[ToolResult]]
ToolPrecheck = Callable[[BaseModel, str], tuple[str | None, str]]


@dataclass(frozen=True)
class RegisteredTool:
    name: str
    description: str
    args_schema: type[BaseModel]
    risk_level: Literal["READ", "WRITE"]
    handler: ToolHandler
    precheck: ToolPrecheck | None = None

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_schema.model_json_schema(),
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(self, tool: RegisteredTool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> RegisteredTool | None:
        return self._tools.get(name)

    def get_openai_tools(self, allowed_names: set[str] | None = None) -> list[dict[str, Any]]:
        tools = []
        for name, tool in self._tools.items():
            if allowed_names is not None and name not in allowed_names:
                continue
            tools.append(tool.to_openai_tool())
        return tools

    def validate(
        self,
        name: str,
        raw_args: dict[str, Any],
        allowed_names: set[str] | None = None,
    ) -> tuple[RegisteredTool | None, BaseModel | None, ToolResult | None]:
        """白名单校验 + Pydantic 参数强校验（不执行工具，供 READ 执行与 WRITE 拦截复用）"""
        if allowed_names is not None and name not in allowed_names:
            return (
                None,
                None,
                ToolResult(
                    ok=False,
                    error_code="TOOL_NOT_ALLOWED",
                    error_msg=f"当前工单场景不允许调用工具 '{name}'",
                ),
            )
        tool = self._tools.get(name)
        if not tool:
            return (
                None,
                None,
                ToolResult(
                    ok=False,
                    error_code="TOOL_NOT_FOUND",
                    error_msg=f"未注册的工具名 '{name}'，请只调用已提供的工具",
                ),
            )
        try:
            validated_args = tool.args_schema.model_validate(raw_args)
        except ValidationError as exc:
            return (
                tool,
                None,
                ToolResult(
                    ok=False,
                    error_code="INVALID_ARGUMENTS",
                    error_msg=f"工具参数校验失败，请修正后重试: {exc.errors()[0]['msg']}",
                ),
            )
        return tool, validated_args, None

    async def execute(
        self,
        name: str,
        raw_args: dict[str, Any],
        user_id: str,
        allowed_names: set[str] | None = None,
    ) -> ToolResult:
        tool, validated_args, err_res = self.validate(name=name, raw_args=raw_args, allowed_names=allowed_names)
        if err_res is not None:
            return err_res
        try:
            return await tool.handler(validated_args, user_id)  # type: ignore[union-attr,arg-type]
        except Exception as exc:
            return ToolResult(
                ok=False,
                error_code="TOOL_EXECUTION_ERROR",
                error_msg=f"业务接口执行异常: {exc}",
            )
