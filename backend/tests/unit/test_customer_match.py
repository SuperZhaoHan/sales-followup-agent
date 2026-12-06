"""从一句话里认人：只做「已知名字表 + 子串匹配」，规则可断言、错了能解释。"""

from __future__ import annotations

from app.agent.customer_match import extract_customer_name, resolve_customer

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


def test_title_matches_when_surname_is_unique() -> None:
    """「张总」这种称呼：姓唯一命中才认，销售在微信里基本这么写。"""

    assert resolve_customer("张总说续保太贵了", ("张伟", "李娜", "王芳")) == "张伟"


def test_title_is_ambiguous_when_two_share_surname() -> None:
    """两个姓李的，就认不出来：宁可多问一句，也不要给错人的档案。"""

    assert resolve_customer("李姐怎么看", ("张伟", "李娜", "李强")) is None


def test_full_name_beats_title() -> None:
    """全名和称呼同时出现，以全名为准。"""

    assert resolve_customer("张伟跟我说，张总那边再等等", ("张伟", "张敏")) == "张伟"
