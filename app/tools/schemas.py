"""
工具入参强校验 Schema（app/tools/schemas.py）

对应九大工程护栏：
- 护栏 3（参数 Schema 与校验）：所有工具参数通过 Pydantic 定义，自动导出 OpenAI JSON Schema。
- 护栏 9（防越权）：刻意不包含 user_id 字段，user_id 由后端上下文强注入，杜绝模型伪造。
"""

from pydantic import BaseModel, Field


class OrderQueryArgs(BaseModel):
    order_id: str = Field(
        ...,
        pattern=r"^[A-Za-z]{3}\d{4,}$",
        description="电商订单号，例如 ORD1001、ORD1002（字母前缀+数字）",
    )


class UpdateAddressArgs(BaseModel):
    order_id: str = Field(
        ...,
        pattern=r"^[A-Za-z]{3}\d{4,}$",
        description="需要修改收货地址的订单号，例如 ORD1001",
    )
    new_address: str = Field(
        ...,
        min_length=8,
        max_length=200,
        description="完整的新收货地址（至少包含省市区和详细地址，8~200字）",
    )


class CreateRefundArgs(BaseModel):
    order_id: str = Field(
        ...,
        pattern=r"^[A-Za-z]{3}\d{4,}$",
        description="需要申请退款的订单号，例如 ORD1001",
    )
    reason: str = Field(
        ...,
        min_length=2,
        max_length=200,
        description="用户的退款原因，例如：买错了、不想要了、尺寸不合适",
    )
