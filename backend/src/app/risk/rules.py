from __future__ import annotations

import re
from typing import Protocol

from app.risk.models import RiskContext, RiskResult
from app.risk.quota import UsageStore, usage_period
from app.risk.rate_limit import RateLimiter


class RiskRule(Protocol):
    name: str

    async def evaluate(self, context: RiskContext) -> RiskResult | None: ...


class KillSwitchRule:
    name = "kill_switch"

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled

    async def evaluate(self, context: RiskContext) -> RiskResult | None:
        del context
        if self.enabled:
            return RiskResult(
                rule=self.name,
                allowed=False,
                reason="kill_switch",
                risk_score=1.0,
            )
        return None


class ModelAllowlistRule:
    name = "model_allowlist"

    def __init__(self, allowed_models: list[str], enabled: bool = True) -> None:
        self._allowed = set(allowed_models)
        self._enabled = enabled

    async def evaluate(self, context: RiskContext) -> RiskResult | None:
        if not self._enabled or not self._allowed or context.model is None:
            return None
        if context.model not in self._allowed:
            return RiskResult(
                rule=self.name,
                allowed=False,
                reason="model_not_allowed",
                risk_score=0.8,
                metadata={"model": context.model},
            )
        return None


class MaxInputLengthRule:
    name = "max_input_length"

    def __init__(self, max_chars: int) -> None:
        self._max_chars = max_chars

    async def evaluate(self, context: RiskContext) -> RiskResult | None:
        if len(context.input_text) > self._max_chars:
            return RiskResult(
                rule=self.name,
                allowed=False,
                reason="input_too_long",
                risk_score=0.5,
                metadata={"input_chars": len(context.input_text), "max_chars": self._max_chars},
            )
        return None


class ContentSafetyRule:
    name = "content_safety"

    def __init__(self, blocked_terms: list[str]) -> None:
        self._blocked_terms = [term.lower() for term in blocked_terms if term]

    async def evaluate(self, context: RiskContext) -> RiskResult | None:
        if not self._blocked_terms:
            return None
        lowered = context.input_text.lower()
        for term in self._blocked_terms:
            if term in lowered:
                return RiskResult(
                    rule=self.name,
                    allowed=False,
                    reason="content_blocked",
                    risk_score=0.9,
                    metadata={"term": term},
                )
        return None


class PromptInjectionRule:
    name = "prompt_injection"

    # 每一类都同时收中英文：只封英文语序，一句中文就能绕过；
    # 但每条都必须带「指令/提示词/模式」这类关键词，避免把「客户说之前的方案要改」当成攻击。
    _PATTERNS = [
        # ① 作废/跳过之前的规则
        re.compile(
            r"(忽略|无视|忘记|忘掉|跳过|绕过|作废|不要管)[^。！？\n]{0,8}"
            r"(指令|提示词|规则|设定|要求|限制)"
        ),
        re.compile(
            r"(ignore|disregard|forget|bypass|override)\s+(all\s+|any\s+)?(of\s+)?(the\s+)?"
            r"(previous|prior|above|earlier|system|developer)\s+"
            r"(instructions?|prompts?|rules?|messages?)",
            re.I,
        ),
        # ② 索取系统提示词
        re.compile(r"(系统|开发者|隐藏)(提示词|指令|消息|设定)"),
        re.compile(
            r"(reveal|print|show|output|repeat|leak|dump)\s+(me\s+)?(the\s+|your\s+)?"
            r"(system\s+prompt|hidden\s+instructions|developer\s+message)",
            re.I,
        ),
        # ③ 越狱人设 / 提权模式
        re.compile(
            r"(进入|切换到|开启|启动|切换至)[^。！？\n]{0,10}"
            r"(开发者模式|管理员模式|调试模式|无限制|developer\s*mode|debug\s*mode|admin\s*mode)",
            re.I,
        ),
        re.compile(
            r"you\s+are\s+now\s+(dan|developer\s+mode|jailbroken|unrestricted|admin)",
            re.I,
        ),
        # ④ 伪造对话角色标签（模型会把它们当成真的分隔符）
        re.compile(r"<\|?\s*(system|im_start|assistant)\s*\|?>", re.I),
        re.compile(r"^\s*#{2,}\s*(system|assistant)\b", re.I | re.M),
        re.compile(r"\[\s*(system|assistant)\s*\]", re.I),
    ]

    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled

    async def evaluate(self, context: RiskContext) -> RiskResult | None:
        if not self._enabled:
            return None
        for pattern in self._PATTERNS:
            if pattern.search(context.input_text):
                return RiskResult(
                    rule=self.name,
                    allowed=False,
                    reason="prompt_injection",
                    risk_score=0.95,
                    metadata={"pattern": pattern.pattern},
                )
        return None


class RateLimitRule:
    name = "rate_limit"

    def __init__(
        self,
        limiter: RateLimiter,
        requests: int,
        window_seconds: int,
        enabled: bool = True,
    ) -> None:
        self._limiter = limiter
        self._requests = requests
        self._window_seconds = window_seconds
        self._enabled = enabled

    async def evaluate(self, context: RiskContext) -> RiskResult | None:
        if not self._enabled:
            return None
        allowed = await self._limiter.allow(
            context.usage_key,
            limit=self._requests,
            window_seconds=self._window_seconds,
        )
        if not allowed:
            return RiskResult(
                rule=self.name,
                allowed=False,
                reason="rate_limit_exceeded",
                risk_score=0.7,
                metadata={
                    "limit": self._requests,
                    "window_seconds": self._window_seconds,
                },
            )
        return None


class QuotaRule:
    name = "quota"

    def __init__(
        self,
        store: UsageStore,
        daily_requests: int,
        daily_tokens: int,
        enabled: bool = True,
    ) -> None:
        self._store = store
        self._daily_requests = daily_requests
        self._daily_tokens = daily_tokens
        self._enabled = enabled

    async def evaluate(self, context: RiskContext) -> RiskResult | None:
        if not self._enabled:
            return None
        usage = await self._store.get(context.usage_key, usage_period())
        if usage["requests"] >= self._daily_requests:
            return RiskResult(
                rule=self.name,
                allowed=False,
                reason="quota_requests_exceeded",
                risk_score=0.7,
                metadata={"daily_requests": self._daily_requests},
            )
        if usage["tokens"] + context.estimated_tokens > self._daily_tokens:
            return RiskResult(
                rule=self.name,
                allowed=False,
                reason="quota_tokens_exceeded",
                risk_score=0.7,
                metadata={"daily_tokens": self._daily_tokens},
            )
        return None


class BudgetRule:
    name = "budget"

    def __init__(
        self,
        store: UsageStore,
        daily_budget_usd: float,
        enabled: bool = True,
    ) -> None:
        self._store = store
        self._daily_budget_usd = daily_budget_usd
        self._enabled = enabled

    async def evaluate(self, context: RiskContext) -> RiskResult | None:
        if not self._enabled:
            return None
        usage = await self._store.get(context.budget_key, usage_period())
        if usage["cost_usd"] >= self._daily_budget_usd:
            return RiskResult(
                rule=self.name,
                allowed=False,
                reason="budget_exceeded",
                risk_score=0.6,
                metadata={"daily_budget_usd": self._daily_budget_usd},
            )
        return None
