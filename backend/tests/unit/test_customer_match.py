"""从一句话里认人：只做「已知名字表 + 子串匹配」，规则可断言、错了能解释。"""

from __future__ import annotations

from app.agent.customer_match import extract_customer_name

NAMES = ("张伟民", "张伟", "李娜", "王芳")


def test_earliest_name_wins() -> None:
    """两个名字同句：认最靠前的那个（中文句子主语在动作前面）。"""

    assert extract_customer_name("给张伟转告李娜，让她回电话", NAMES) == "张伟"


def test_long_name_is_not_stolen_by_short_one() -> None:
    """同位置命中时长的优先，否则"张伟民"会被"张伟"截胡。"""

    assert extract_customer_name("张伟民的保单快到期了", NAMES) == "张伟民"


def test_no_known_name_returns_none() -> None:
    """句子里没有已知客户，就别硬猜：返回 None，让上游退回「知识/闲聊」路径。"""

    assert extract_customer_name("免赔额是什么意思", NAMES) is None
