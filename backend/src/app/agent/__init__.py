"""Agent 引擎。

对外暴露四件东西：状态形状（``state``）、停机判据（``stop``）、最小循环（``loop``）、
规划器（``planner``）。生产链路的读写编排由 ``graph`` 承担，``loop`` 保留为可复现的最小实现。
"""

from __future__ import annotations

from app.agent.intent import classify_intent
from app.agent.loop import Decision, Planner, ToolExecutor, run_agent
from app.agent.state import Intent, TaskStage
from app.agent.stop import Limits, check_stop

__all__ = [
    "Decision",
    "Intent",
    "Limits",
    "Planner",
    "TaskStage",
    "ToolExecutor",
    "check_stop",
    "classify_intent",
    "run_agent",
]
