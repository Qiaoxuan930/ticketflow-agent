"""
模拟电商售后业务后端（app/mock_biz/ecommerce_service.py）

Day 2 升级：
- 支持高风险写操作的前置风控预检（precheck）与真实状态变更（execute）：
  1. 改地址：仅允许 paid（未发货）订单修改，已发货/退款中拒绝。
  2. 发起退款：禁止重复退款；金额超过阈值（默认 1000 元）触发风控强制转人工审核。
- 提供 reset_mock_orders() 供自动化测试隔离使用。
"""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any
import uuid

from app.infra.observability import mask_address, mask_phone


@dataclass
class MockOrder:
    order_id: str
    user_id: str
    item_name: str
    amount: float
    status: str  # paid | shipped | delivered | refunding | refunded
    receiver_name: str
    receiver_phone: str
    shipping_address: str
    logistics: dict[str, Any] = field(default_factory=dict)
    refund: dict[str, Any] | None = None


_INITIAL_ORDERS: dict[str, MockOrder] = {
    "ORD1001": MockOrder(
        order_id="ORD1001",
        user_id="user_001",
        item_name="机械键盘 Keychron K2",
        amount=499.0,
        status="paid",  # 未发货、499 元 → 允许改地址、允许二次确认后极速退款
        receiver_name="张三",
        receiver_phone="13812345678",
        shipping_address="上海市浦东新区张江高科技园区88号",
        logistics={"carrier": "顺丰速运", "tracking_no": None, "status": "待仓库拣货发货", "events": []},
        refund=None,
    ),
    "ORD1002": MockOrder(
        order_id="ORD1002",
        user_id="user_001",
        item_name="降噪耳机 Sony WH-1000XM5",
        amount=2199.0,  # 超 1000 元风控阈值、且已发货 → 改地址被拒、退款强制转人工！
        status="shipped",
        receiver_name="张三",
        receiver_phone="13812345678",
        shipping_address="上海市浦东新区张江高科技园区88号",
        logistics={
            "carrier": "顺丰速运",
            "tracking_no": "SF1029384756",
            "status": "运输中",
            "eta": "预计明天 18:00 前送达",
            "events": [
                "2026-12-15 19:20 深圳集散中心已揽收",
                "2026-12-16 08:10 到达上海虹桥中转场",
            ],
        },
        refund=None,
    ),
    "ORD1003": MockOrder(
        order_id="ORD1003",
        user_id="user_001",
        item_name="Type-C 扩展坞",
        amount=129.0,
        status="refunding",  # 已在退款中 → 禁止重复发起退款
        receiver_name="张三",
        receiver_phone="13812345678",
        shipping_address="上海市浦东新区张江高科技园区88号",
        logistics={"carrier": "中通快递", "tracking_no": "ZT99887766", "status": "已签收", "events": []},
        refund={
            "refund_id": "RF2026121501",
            "status": "财务打款中",
            "amount": 129.0,
            "reason": "接口不兼容",
            "estimated_arrival": "1-2 个工作日原路退回",
        },
    ),
    "ORD9999": MockOrder(
        order_id="ORD9999",
        user_id="user_002",  # 属于其他用户！用于测试防越权护栏
        item_name="MacBook Pro 14",
        amount=14999.0,
        status="shipped",
        receiver_name="李四",
        receiver_phone="13987654321",
        shipping_address="北京市海淀区中关村大街1号",
        logistics={"carrier": "京东物流", "tracking_no": "JD00112233", "status": "派送中", "events": []},
        refund=None,
    ),
}

MOCK_ORDERS: dict[str, MockOrder] = deepcopy(_INITIAL_ORDERS)


def reset_mock_orders() -> None:
    """重置内存模拟订单（供 pytest 单测隔离用）"""
    MOCK_ORDERS.clear()
    MOCK_ORDERS.update(deepcopy(_INITIAL_ORDERS))


def find_order_for_user(order_id: str, user_id: str) -> tuple[MockOrder | None, str | None]:
    """按订单号查询并强制校验归属权限（护栏 9：防越权）"""
    order = MOCK_ORDERS.get(order_id.strip().upper())
    if not order:
        return None, "ORDER_NOT_FOUND"
    if order.user_id != user_id:
        return None, "PERMISSION_DENIED"
    return order, None


def serialize_order_safe(order: MockOrder) -> dict[str, Any]:
    """返回给模型/前端前自动对手机号和地址做 PII 脱敏（护栏 9）"""
    return {
        "order_id": order.order_id,
        "item_name": order.item_name,
        "amount": order.amount,
        "status": order.status,
        "receiver_phone": mask_phone(order.receiver_phone),
        "shipping_address": mask_address(order.shipping_address),
    }


def precheck_update_address(order_id: str, user_id: str, new_address: str) -> tuple[str | None, str]:
    """改地址前置业务规则检查（未发货才允许改）"""
    order, err = find_order_for_user(order_id, user_id)
    if err:
        return err, "未找到订单或无权操作他人订单"
    if order.status != "paid":  # type: ignore[union-attr]
        return "ORDER_ALREADY_SHIPPED", f"订单 {order.order_id} 当前状态为 {order.status}，已发货/售后中不支持修改收货地址"  # type: ignore[union-attr]
    summary = (
        f"即将把订单 {order.order_id}（{order.item_name}）的收货地址修改为："  # type: ignore[union-attr]
        f"{mask_address(new_address)}，请确认是否继续？"
    )
    return None, summary


def execute_update_address(order_id: str, user_id: str, new_address: str) -> tuple[dict[str, Any] | None, str | None]:
    order, err = find_order_for_user(order_id, user_id)
    if err:
        return None, err
    if order.status != "paid":  # type: ignore[union-attr]
        return None, "ORDER_ALREADY_SHIPPED"
    order.shipping_address = new_address  # type: ignore[union-attr]
    return {
        "order_id": order.order_id,  # type: ignore[union-attr]
        "new_address_masked": mask_address(new_address),
        "status": "address_updated",
    }, None


def precheck_create_refund(
    order_id: str,
    user_id: str,
    reason: str,
    max_auto_amount: float = 1000.0,
) -> tuple[str | None, str]:
    """发起退款前置风控校验（防重复退款 + 大额退款强制转人工）"""
    order, err = find_order_for_user(order_id, user_id)
    if err:
        return err, "未找到订单或无权操作他人订单"
    if order.status in {"refunding", "refunded"} or order.refund is not None:  # type: ignore[union-attr]
        return "REFUND_ALREADY_EXISTS", f"订单 {order.order_id} 已存在退款记录，请勿重复申请"  # type: ignore[union-attr]
    if order.amount > max_auto_amount:  # type: ignore[union-attr]
        return (
            "HIGH_AMOUNT_REQUIRES_OPERATOR",
            f"订单 {order.order_id} 金额为 ¥{order.amount:.2f}，超过自动极速退款限额（¥{max_auto_amount:.2f}），必须转人工专员审核",  # type: ignore[union-attr]
        )
    summary = (
        f"即将为订单 {order.order_id}（{order.item_name}，金额 ¥{order.amount:.2f}）发起退款，"  # type: ignore[union-attr]
        f"退款原因：{reason}。该操作涉及资金变动，请确认是否执行？"
    )
    return None, summary


def execute_create_refund(order_id: str, user_id: str, reason: str) -> tuple[dict[str, Any] | None, str | None]:
    order, err = find_order_for_user(order_id, user_id)
    if err:
        return None, err
    if order.status in {"refunding", "refunded"} or order.refund is not None:  # type: ignore[union-attr]
        return None, "REFUND_ALREADY_EXISTS"
    refund_id = f"RF{uuid.uuid4().hex[:8].upper()}"
    order.status = "refunding"  # type: ignore[union-attr]
    order.refund = {  # type: ignore[union-attr]
        "refund_id": refund_id,
        "status": "已受理极速退款，财务打款中",
        "amount": order.amount,  # type: ignore[union-attr]
        "reason": reason,
        "estimated_arrival": "1-2 个工作日原路退回",
    }
    return {"order_id": order.order_id, "refund": order.refund}, None  # type: ignore[union-attr]
