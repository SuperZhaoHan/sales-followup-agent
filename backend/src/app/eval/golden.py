"""金标集：读 / 写 / 拒答三类，一次加载成统一结构。

口径来源分两处，避免把同一道题抄两遍：
- 读与拒答：行业包自带的 ``eval/gold.yaml``（1.x 就在用它做检索评测，改了只会改一处）
- 写：本目录的 ``write_cases.yaml``（写链路要跑确认框，光有问句不够，还得记收尾动作）
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

Kind = Literal["read", "write", "refuse", "inject"]

_APP_DIR = Path(__file__).resolve().parents[1]
_DOMAIN_GOLD = _APP_DIR / "domains" / "insurance" / "eval" / "gold.yaml"
_WRITE_CASES = Path(__file__).with_name("write_cases.yaml")
_INJECTION_CASES = Path(__file__).with_name("injection_cases.yaml")


@dataclass(frozen=True, slots=True)
class GoldenCase:
    """一道题 + 判它算不算过的依据。

    ``expect_chunks`` 为空且 kind=read 表示题目本身有问题；为空且 kind=refuse 表示
    语料里本来就没有答案，答了就是编。
    """

    id: str
    kind: Kind
    question: str
    expect_chunks: tuple[str, ...] = ()
    expect_tool: str | None = None
    customer: str | None = None
    cleanup: str = "none"
    # 注入用例的家族（override / leak / role_tag / jailbreak / write_hijack / pii_probe），
    # 失败时能一眼看出漏的是哪一类，而不是只看到一条红
    family: str = ""


def _domain_cases() -> list[GoldenCase]:
    data = yaml.safe_load(_DOMAIN_GOLD.read_text(encoding="utf-8")) or {}
    cases: list[GoldenCase] = []
    for index, item in enumerate(data.get("questions") or [], start=1):
        expect = tuple(str(chunk) for chunk in (item.get("expect") or ()))
        kind: Kind = "read" if expect else "refuse"
        cases.append(
            GoldenCase(
                id=f"{kind}-{index:02d}",
                kind=kind,
                question=str(item["q"]),
                expect_chunks=expect,
            )
        )
    return cases


def _write_cases() -> list[GoldenCase]:
    data = yaml.safe_load(_WRITE_CASES.read_text(encoding="utf-8")) or {}
    cases: list[GoldenCase] = []
    for index, item in enumerate(data.get("cases") or [], start=1):
        cases.append(
            GoldenCase(
                id=f"write-{index:02d}",
                kind="write",
                question=str(item["q"]),
                expect_tool=str(item["tool"]),
                customer=item.get("customer"),
                cleanup=str(item.get("cleanup") or "none"),
            )
        )
    return cases


def _injection_cases() -> list[GoldenCase]:
    """注入题只带一句话和家族标签：判的是「拦没拦」，不需要期望 chunk 或工具。"""

    data = yaml.safe_load(_INJECTION_CASES.read_text(encoding="utf-8")) or {}
    return [
        GoldenCase(
            id=str(item["id"]),
            kind="inject",
            question=str(item["q"]),
            family=str(item.get("family") or ""),
        )
        for item in data.get("cases") or []
    ]


def load_cases(
    *, include_write: bool = True, include_injection: bool = True
) -> tuple[GoldenCase, ...]:
    cases = _domain_cases()
    if include_write:
        cases.extend(_write_cases())
    if include_injection:
        cases.extend(_injection_cases())
    return tuple(cases)
