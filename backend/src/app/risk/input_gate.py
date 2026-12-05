"""入口闸：进图之前先把「只读的输入规则」跑一遍。

为什么要有这一层，而不是只靠网关里那道检查：

- 网关的检查发生在**模型调用前**，但那时图已经跑了大半：意图判定、查档、embedding 检索都做完了，
  一次带注入的输入会白花一次向量调用，还会在 ``messages`` / ``runs`` 落下几行。
- 注入的关键判据是**内容本身**，不依赖身份、额度、模型，所以可以放到最早的位置，成本只是一次正则。
- 反过来，限流/配额/预算这类**有状态**的规则不能挪到这里：它们要靠网关那一次计数，
  挪过来就会变成「一次请求扣两次额度」。

一句话的分工：**纯内容规则前移到入口，带状态的规则留在网关。**
"""

from __future__ import annotations

from app.core.errors import ValidationError
from app.llm.base import estimate_tokens
from app.risk.errors import decision_to_error
from app.risk.models import RiskContext, RiskDecision, RiskSubject
from app.risk.rules import (
    ContentSafetyRule,
    MaxInputLengthRule,
    PromptInjectionRule,
    RiskRule,
)


class InputGate:
    """只装纯函数规则（读文本、返回命中/不命中），不碰任何计数器。"""

    def __init__(
        self,
        *,
        max_input_chars: int = 20000,
        injection_enabled: bool = True,
        blocked_terms: tuple[str, ...] = (),
        enabled: bool = True,
    ) -> None:
        self._enabled = enabled
        self._max_chars = max_input_chars
        # 显式标注：三条规则各自实现了 RiskRule 协议，不标出来 mypy 会把列表推成 object
        self._rules: list[RiskRule] = [
            MaxInputLengthRule(max_input_chars),
            PromptInjectionRule(injection_enabled),
            ContentSafetyRule(list(blocked_terms)),
        ]

    async def check(self, text: str, subject: RiskSubject) -> None:
        """命中就抛：``PromptInjectionError`` / ``ContentBlockedError`` / ``ValidationError``。

        没命中就安静返回——这一层不产生任何 side effect，所以可以在流式与非流式两个入口
        各调一次，不需要去重。
        """

        if not self._enabled:
            return
        context = RiskContext(
            subject=subject,
            action="chat.input",
            model=None,
            input_text=text,
            estimated_tokens=estimate_tokens(text),
        )
        for rule in self._rules:
            result = await rule.evaluate(context)
            if result is None:
                continue
            if not result.allowed:
                if result.reason == "input_too_long":
                    # 输入过长是参数问题，不是「可疑」：400 + 明确长度，前端才好提示用户
                    raise ValidationError(
                        "输入过长，已超过单轮上限",
                        details={
                            "code": "INPUT_TOO_LONG",
                            "chars": len(text),
                            "max_chars": self._max_chars,
                        },
                    )
                raise decision_to_error(
                    RiskDecision(
                        allowed=False,
                        decision="deny",
                        risk_score=result.risk_score,
                        reasons=(result.reason,),
                        audit_id=f"input-{rule.name}",
                        results=(result,),
                    )
                )
            # 规则返回 allowed=True 视为「看过、放行」，继续下一条


def build_input_gate(
    *,
    max_input_chars: int,
    injection_enabled: bool,
    blocked_terms: tuple[str, ...],
    enabled: bool,
) -> InputGate:
    return InputGate(
        max_input_chars=max_input_chars,
        injection_enabled=injection_enabled,
        blocked_terms=blocked_terms,
        enabled=enabled,
    )


__all__ = ["InputGate", "build_input_gate"]
