from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

EMAIL_PATTERN = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
ID_CARD_PATTERN = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
PHONE_PATTERN = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
BANK_CARD_PATTERN = re.compile(r"(?<!\d)(?:\d[ -]?){13,16}(?!\d)")
# 用户习惯把手机号写成「138 0013 8000」或「138-0013-8000」，只匹配连续 11 位会漏
PHONE_SPACED_PATTERN = re.compile(r"(?<!\d)1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?!\d)")
# 流式输出可能把号码切成几帧，这里认「可能是手机号开头」的尾巴
PHONE_PREFIX_PATTERN = re.compile(r"(?<!\d)1[3-9](?:\d{0,8}|[ -]\d{0,7})$")

REPLACEMENTS = (
    (EMAIL_PATTERN, "[EMAIL]"),
    (ID_CARD_PATTERN, "[ID]"),
    (PHONE_SPACED_PATTERN, "[PHONE]"),
    (PHONE_PATTERN, "[PHONE]"),
    (BANK_CARD_PATTERN, "[CARD]"),
)


def mask_pii(text: str) -> str:
    """Mask common PII before sending text to a third-party model.

    This is a best-effort baseline, not a compliance guarantee. Enable it with
    ``llm.pii_masking_enabled`` and extend the patterns for your domain.
    """

    masked = text
    for pattern, replacement in REPLACEMENTS:
        masked = pattern.sub(replacement, masked)
    return masked


def mask_pii_deep(value: Any) -> Any:
    """把结构里所有字符串逐个遮罩：日志、轨迹、响应体都是嵌套 dict/list。"""

    if isinstance(value, str):
        return mask_pii(value)
    if isinstance(value, Mapping):
        return {key: mask_pii_deep(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_pii_deep(item) for item in value]
    return value


def mask_pii_event(logger: Any, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """structlog 处理器：事件名与每个字段都过一遍遮罩。

    放在 `redact_sensitive` 之后：先按 key 抹掉密钥，再按内容抹掉手机号/证件号，
    两步互不替代——密钥靠 key 认，手机号只能靠内容认。
    """

    del logger, method_name
    return {key: mask_pii_deep(value) for key, value in event_dict.items()}


class StreamMasker:
    """流式输出的遮罩缓冲：手机号被切成几帧时，先把「像是号码开头」的尾巴扣住。

    没有这层缓冲，`186` / `1234` / `5678` 三帧各自看都不是号码，拼起来就是明文。
    """

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, chunk: str) -> str:
        text = self._pending + chunk
        hold = PHONE_PREFIX_PATTERN.search(text)
        cut = hold.start() if hold else len(text)
        self._pending = text[cut:]
        return mask_pii(text[:cut])

    def flush(self) -> str:
        tail, self._pending = self._pending, ""
        return mask_pii(tail)
