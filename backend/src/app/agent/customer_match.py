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

import re
from collections.abc import Sequence

# 「张总」「王姐」「陈先生」：姓 + 称谓。销售在微信上很少打全名。
_TITLE = re.compile(r"([\u4e00-\u9fa5])(?:总|哥|姐|先生|女士)")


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


def resolve_customer(text: str, names: Sequence[str]) -> str | None:
    """读路径用：先认全名，再认「姓 + 称谓」。

    为什么要放宽到称谓：销售在微信里就写「张总保单到期了」，很少打全名。
    只按全名匹配，这类问句会认不出人，最后变成「请告诉我客户是谁」。

    为什么只放宽在读路径：写路径（出单/撤待办）认错人是要动库的，
    「张总」在有两个姓张的客户时会歧义，代价不对称，所以写路径仍然只认全名。

    姓必须唯一命中才返回：库里有两「李」时，「李姐」一律认不出，
    宁可追问一句，不猜。
    """

    exact = extract_customer_name(text, names)
    if exact is not None:
        return exact
    for surname in _TITLE.findall(text):
        candidates = [name for name in names if name.startswith(surname)]
        if len(candidates) == 1:
            return candidates[0]
    return None
