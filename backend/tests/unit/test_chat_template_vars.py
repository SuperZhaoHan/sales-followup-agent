"""模板分支的变量补全：profile 留空时按客户名去库里取，别让人手填。

这条测试盯的是一个真实坑：模板分支不进图，模型只看得到传进来的文字。
如果「张总有保单吗」靠手填资料回答，库里有保单也会答「资料里没有」。
"""

from __future__ import annotations

from types import SimpleNamespace

from app.api.v1.chat import _template_vars
from app.api.v1.schemas import ChatRequest


class _StubStore:
    """只实现被用到的那四个读方法，不碰库。"""

    def list_contact_names(self) -> tuple[str, ...]:
        return ("张伟", "李娜")

    def find_contact(self, name: str) -> SimpleNamespace | None:
        if name != "张伟":
            return None
        return SimpleNamespace(
            id="c-1001", name="张伟", advisor="王敏", last_interaction_at="2026-11-18"
        )

    def list_assets(self, contact_id: str) -> tuple[SimpleNamespace, ...]:
        return (
            SimpleNamespace(
                product="平安福终身重疾险",
                status="待续保",
                expires_at="2026-03-01",
                premium_cents=1_280_000,
            ),
        )

    def list_tasks(self, customer_name: str) -> tuple[()]:
        return ()


def _payload(**overrides: object) -> ChatRequest:
    base: dict[str, object] = {
        "messages": [{"role": "user", "content": "张总说续保太贵了，怎么回"}],
        "template_name": "sales_followup",
        "template_vars": {},
    }
    base.update(overrides)
    return ChatRequest(**base)


def test_profile_filled_from_store_when_blank() -> None:
    variables = _template_vars(_payload(), "张总说续保太贵了，怎么回", _StubStore())

    assert "平安福终身重疾险" in variables["profile"]
    assert "12800" in variables["profile"]
    # 库里没有互动内容，只有时间：写清来源，别让模型以为自己看过聊天记录
    assert "2026-11-18" in variables["history"]
    assert "无互动记录" in variables["history"]


def test_hand_written_profile_is_not_overwritten() -> None:
    payload = _payload(template_vars={"profile": "手填资料", "history": "手填历史"})

    variables = _template_vars(payload, "张伟的保单什么时候到期", _StubStore())

    assert variables == {"profile": "手填资料", "history": "手填历史"}


def test_unknown_customer_leaves_vars_empty() -> None:
    """认不出人时不编档案，交给模板抛「缺变量」。"""

    variables = _template_vars(_payload(), "免赔额是什么意思", _StubStore())

    assert variables == {}
