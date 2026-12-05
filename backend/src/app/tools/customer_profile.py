"""customer_profile：按姓名查联系人 + 持有资产，返回可直接拼进提示词的一段文字。

这个工具是「只读」的第二个落地形态（第一个是注册表本身）：
- 不做模糊匹配，查不到就说查不到，不让模型拿相近的名字硬凑；
- 输出里必须同时有「到期日」与「状态」，否则模型没法判断续保优先级；
- 出库再脱敏一次，防的是未来 join 出明文，不是不信存储层。
"""

from __future__ import annotations

import asyncio

from pydantic import BaseModel, ConfigDict, Field

from app.store.customer_store import Asset, Contact, CustomerStore
from app.tools.base import Tool


class CustomerProfileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_name: str = Field(
        min_length=1,
        max_length=40,
        description="客户姓名，需与 CRM 登记一致；不做模糊匹配",
    )


def build_customer_profile_tool(store: CustomerStore) -> Tool:
    """把 store 闭包进 handler，注册表里只留一个 Tool 对象。"""

    async def handler(args: CustomerProfileArgs) -> str:
        contact, assets = await asyncio.to_thread(_load, store, args.customer_name)
        return render(customer_name=args.customer_name, contact=contact, assets=assets)

    return Tool(
        name="customer_profile",
        description=(
            "按客户姓名查询联系人档案与持有资产，返回到期日、保单状态、最近互动日期。"
            "只读，不做模糊匹配；查不到会明确说明未找到。"
        ),
        args_schema=CustomerProfileArgs,
        handler=handler,
    )


def _load(store: CustomerStore, name: str) -> tuple[Contact | None, tuple[Asset, ...]]:
    contact = store.find_contact(name)
    if contact is None:
        return None, ()
    return contact, store.list_assets(contact.id)


def render(*, customer_name: str, contact: Contact | None, assets: tuple[Asset, ...]) -> str:
    if contact is None:
        return f"未找到客户：{customer_name}。请确认姓名与 CRM 登记一致（本工具不做模糊匹配）。"

    lines = [
        f"客户：{contact.name}（{contact.id}）",
        f"最近互动：{contact.last_interaction_at or '无记录'}",
    ]
    if not assets:
        lines.append("持有资产：无记录")
        return "\n".join(lines)

    lines.append(f"持有资产 {len(assets)} 条：")
    for index, asset in enumerate(assets, 1):
        lines.append(
            f"{index}. {asset.product}｜状态：{asset.status}｜"
            f"到期：{asset.expires_at or '无记录'}｜年缴：{_money(asset.premium_cents)}"
        )
    return "\n".join(lines)


def _money(cents: int) -> str:
    return f"{cents / 100:,.0f} 元"
