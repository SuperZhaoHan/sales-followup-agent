"""create_order：唯一一个真正写业务表的工具。

为什么写的是 ``assets`` 而不是 ``tasks``：跟进线索本来就带着任务（CRM 里早有），
再「建一条任务」等于原地打转；真正需要人拍板的副作用是**出单**——生成一张保单。
所以写路径落 ``assets``，``tasks`` 只读。

三条硬约束与改造前一致：

1. **写工具**：``is_write=True``，注册表会拦下没声明幂等/没写理由的写工具；
2. **必须人工确认**：``requires_confirmation`` 由 ``is_write`` 推出，图里的
   ``await_confirm`` 就是它的落点；
3. **幂等键由调用方给**，不接受模型自编：模型很容易把 key 编成随机串，
   那样重放就变成两张保单。key 只能用 ``thread_id + 工具名 + 参数`` 算出来。
"""

from __future__ import annotations

import asyncio

from pydantic import BaseModel, ConfigDict, Field

from app.store.customer_store import CustomerStore
from app.tools.base import Tool

# 新出单的初始状态：先落「待生效」，承保结果由业务侧回写
DEFAULT_ORDER_STATUS = "待生效"


class CreateOrderArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_name: str = Field(
        min_length=1, max_length=40, description="客户姓名，需与 CRM 登记一致"
    )
    product: str = Field(min_length=1, max_length=80, description="险种/产品名，如「安心住院医疗」")
    premium_cents: int = Field(ge=0, description="保费，单位分；12000 表示 120 元")
    expires_at: str | None = Field(
        default=None, max_length=40, description="保单到期日，ISO 日期或留空"
    )
    dedupe_key: str = Field(
        min_length=8,
        max_length=64,
        description="幂等键，由运行时按 thread_id + 工具名 + 参数算出后传入，模型不得自编",
    )


def build_create_order_tool(store: CustomerStore) -> Tool:
    async def handler(args: CreateOrderArgs) -> str:
        order = await asyncio.to_thread(
            store.add_asset,
            customer_name=args.customer_name,
            product=args.product,
            status=DEFAULT_ORDER_STATUS,
            premium_cents=args.premium_cents,
            expires_at=args.expires_at,
            dedupe_key=args.dedupe_key,
        )
        return (
            f"保单已生成：{order.id}｜{order.product}｜保费 {order.premium_cents / 100:.2f} 元"
            f"｜状态 {order.status}"
        )

    return Tool(
        name="create_order",
        description=(
            "为客户生成一张保单（写操作，需用户确认）。"
            "同一幂等键重复调用只落一行，返回同一个保单号。"
        ),
        args_schema=CreateOrderArgs,
        handler=handler,
        is_write=True,
        idempotent=True,
    )
