"""只给测试用的错误探针路由：把四类异常从 HTTP 层打出去，验「错误信封」是否统一。

为什么放在 ``tests/`` 而不是 ``src/``：这四条路径没有业务含义，只为在集成测试里
触发全局异常处理器。放进 ``src`` 就得决定「生产要不要注册它」，而答案是不需要。

路径统一挂在 ``/v1/probe`` 下，名字叫探针不叫 demo —— 它测的是错误处理，不是演示功能。
"""

from __future__ import annotations

from fastapi import APIRouter

from app.core.errors import ValidationError
from app.domain.errors import InsufficientBalanceError
from app.risk.errors import RiskDeniedError

router = APIRouter(prefix="/probe", tags=["probe"])


@router.get("/business-error")
async def business_error() -> dict[str, str]:
    raise InsufficientBalanceError(details={"required": 100, "available": 10})


@router.get("/validation-error")
async def validation_error() -> dict[str, str]:
    raise ValidationError(details={"field": "amount", "reason": "must be positive"})


@router.get("/risk-error")
async def risk_error() -> dict[str, str]:
    raise RiskDeniedError(details={"reasons": ["probe"]})


@router.get("/internal-error")
async def internal_error() -> dict[str, str]:
    raise RuntimeError("intentional probe failure")
