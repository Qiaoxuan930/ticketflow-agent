"""
电商售后 5 大业务工具（3 个 L0 只读 + 2 个 L2/L3 高风险写操作）

READ 只读工具：
- get_order_detail：查订单详情
- get_logistics_info：查物流轨迹
- get_refund_status：查退款进度

WRITE 高风险写工具（Agent 执行环强制拦截，必须经用户二次确认 + Redis 幂等锁后才调用 handler）：
- update_shipping_address：修改未发货订单收货地址
- create_refund_request：发起极速退款（超额自动触发转人工）
"""

from app.infra.config import get_settings
from app.mock_biz.ecommerce_service import (
    execute_create_refund,
    execute_update_address,
    find_order_for_user,
    precheck_create_refund,
    precheck_update_address,
    serialize_order_safe,
)
from app.schemas.common import ToolResult
from app.tools.registry import RegisteredTool, ToolRegistry
from app.tools.schemas import CreateRefundArgs, OrderQueryArgs, UpdateAddressArgs


async def _get_order_detail(args: OrderQueryArgs, user_id: str) -> ToolResult:
    order, err = find_order_for_user(args.order_id, user_id)
    if err == "ORDER_NOT_FOUND":
        return ToolResult(ok=False, error_code=err, error_msg=f"未找到订单 {args.order_id}，请核对订单号")
    if err == "PERMISSION_DENIED":
        return ToolResult(ok=False, error_code=err, error_msg="无权查询他人订单，已拦截")
    return ToolResult(ok=True, data=serialize_order_safe(order))  # type: ignore[arg-type]


async def _get_logistics_info(args: OrderQueryArgs, user_id: str) -> ToolResult:
    order, err = find_order_for_user(args.order_id, user_id)
    if err == "ORDER_NOT_FOUND":
        return ToolResult(ok=False, error_code=err, error_msg=f"未找到订单 {args.order_id}")
    if err == "PERMISSION_DENIED":
        return ToolResult(ok=False, error_code=err, error_msg="无权查询他人订单物流，已拦截")
    return ToolResult(
        ok=True,
        data={
            "order_id": order.order_id,  # type: ignore[union-attr]
            "order_status": order.status,  # type: ignore[union-attr]
            "logistics": order.logistics,  # type: ignore[union-attr]
        },
    )


async def _get_refund_status(args: OrderQueryArgs, user_id: str) -> ToolResult:
    order, err = find_order_for_user(args.order_id, user_id)
    if err == "ORDER_NOT_FOUND":
        return ToolResult(ok=False, error_code=err, error_msg=f"未找到订单 {args.order_id}")
    if err == "PERMISSION_DENIED":
        return ToolResult(ok=False, error_code=err, error_msg="无权查询他人退款进度，已拦截")
    if not order.refund:  # type: ignore[union-attr]
        return ToolResult(
            ok=True,
            data={"order_id": order.order_id, "has_refund": False, "message": "该订单暂无退款记录"},  # type: ignore[union-attr]
        )
    return ToolResult(
        ok=True,
        data={"order_id": order.order_id, "has_refund": True, "refund": order.refund},  # type: ignore[union-attr]
    )


def _precheck_update_address(args: UpdateAddressArgs, user_id: str) -> tuple[str | None, str]:
    return precheck_update_address(args.order_id, user_id, args.new_address)


async def _update_shipping_address(args: UpdateAddressArgs, user_id: str) -> ToolResult:
    data, err = execute_update_address(args.order_id, user_id, args.new_address)
    if err:
        return ToolResult(ok=False, error_code=err, error_msg=f"修改地址失败: {err}")
    return ToolResult(ok=True, data=data)


def _precheck_create_refund(args: CreateRefundArgs, user_id: str) -> tuple[str | None, str]:
    max_amount = get_settings().refund_auto_max_amount
    return precheck_create_refund(args.order_id, user_id, args.reason, max_auto_amount=max_amount)


async def _create_refund_request(args: CreateRefundArgs, user_id: str) -> ToolResult:
    data, err = execute_create_refund(args.order_id, user_id, args.reason)
    if err:
        return ToolResult(ok=False, error_code=err, error_msg=f"发起退款失败: {err}")
    return ToolResult(ok=True, data=data)


def build_default_tool_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        RegisteredTool(
            name="get_order_detail",
            description="根据订单号查询订单基础信息（商品名称、金额、当前订单状态、脱敏后的收货信息）。",
            args_schema=OrderQueryArgs,
            risk_level="READ",
            handler=_get_order_detail,
        )
    )
    registry.register(
        RegisteredTool(
            name="get_logistics_info",
            description="根据订单号查询快递公司、运单号、最新物流轨迹与预计送达时间。",
            args_schema=OrderQueryArgs,
            risk_level="READ",
            handler=_get_logistics_info,
        )
    )
    registry.register(
        RegisteredTool(
            name="get_refund_status",
            description="根据订单号查询该订单是否发起过退款，以及当前的退款审核与打款进度。",
            args_schema=OrderQueryArgs,
            risk_level="READ",
            handler=_get_refund_status,
        )
    )
    registry.register(
        RegisteredTool(
            name="update_shipping_address",
            description="【高风险写操作】修改未发货订单的收货地址。仅当用户明确提出更改收货地址且提供了新地址时调用。",
            args_schema=UpdateAddressArgs,
            risk_level="WRITE",
            handler=_update_shipping_address,
            precheck=_precheck_update_address,  # type: ignore[arg-type]
        )
    )
    registry.register(
        RegisteredTool(
            name="create_refund_request",
            description="【高风险写操作】为指定订单发起新的退款申请。注意：仅在用户明确要求退款/退钱时调用；如果只是查询退款进度，必须调用 get_refund_status。",
            args_schema=CreateRefundArgs,
            risk_level="WRITE",
            handler=_create_refund_request,
            precheck=_precheck_create_refund,  # type: ignore[arg-type]
        )
    )
    return registry
