"""从一句话里认出客户名：先做「已知名字表 + 子串匹配」，不引入 NER 模型。

为什么不用模型抽取：
- 客户名本来就在库里，名单是有限集合，匹配就能解决 90% 的句子；
- 模型抽名字不可断言、每次多一次调用，而且抽错时你无法解释为什么。

已知失败面（写下来，不藏）：
- 同一句出现两个客户名，只认最早出现的那个；
- 客户说"我那个朋友"这种代称认不出；
- 重名（两个"张伟"）会认错人，需要上层再校验。
"""

from __future__ import annotations

from collections.abc import Sequence


def extract_customer_name(text: str, names: Sequence[str]) -> str | None:
    """返回句子里出现的客户名；一个都没出现返回 ``None``。

    取「位置最靠前」的那个：中文句子里主语通常在动作前面，
    "给张伟转告李娜"应该认张伟，而不是认更长的李娜。
    """
    hits = [(text.find(name), -len(name), name) for name in names if len(name) >= 2]
    hits = [hit for hit in hits if hit[0] >= 0]
    if not hits:
        return None
    return min(hits)[2]
