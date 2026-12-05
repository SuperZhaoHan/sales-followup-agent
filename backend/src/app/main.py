from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent.context_budget import ContextBudget
from app.agent.runtime import build_agent_runtime
from app.api.v1.chat import router as chat_router
from app.api.v1.demo import router as demo_router
from app.api.v1.summary import router as summary_router
from app.api.v1.tasks import router as tasks_router
from app.core.config import AppConfig, load_config
from app.core.exception_handlers import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware, SecurityHeadersMiddleware
from app.domains import load_domain
from app.llm.factory import build_llm_gateway
from app.observability.health import router as health_router
from app.observability.metrics import router as metrics_router
from app.observability.tracing import setup_tracing
from app.retrieval.factory import build_embedder_from_settings, build_vector_store
from app.risk.engine import build_risk_engine
from app.risk.input_gate import build_input_gate
from app.security.secrets.factory import build_secret_resolver, validate_required_secrets
from app.tools.bootstrap import bootstrap_domain, min_score_from

logger = structlog.get_logger(__name__)


def create_app(settings: AppConfig | None = None) -> FastAPI:
    settings = settings or load_config()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        # 第一个动作就是加载行业包：配置写错就死在这里，别等到第一个请求才炸
        domain = load_domain(settings.app.domain)
        secrets = build_secret_resolver(settings)
        await validate_required_secrets(settings, secrets)
        # 密钥校验通过之后才碰外部资源：配错了不该先建出一个空库
        embedder = await build_embedder_from_settings(settings.embedding, secrets)
        # 存储后端在此决定：memory（默认）还是 pgvector（真库）
        vector_store = build_vector_store(settings.retrieval, dim=settings.embedding.dim)
        boot = bootstrap_domain(
            domain,
            str(settings.app.store_dsn),
            embedder,
            min_score=settings.retrieval.min_score,
            vector_store=vector_store,
            indexing=settings.retrieval.indexing,
        )
        # 工具没登记，模型点名也调不到
        tools = boot.tools
        risk = build_risk_engine(settings)
        # 入口闸只装纯内容规则：注入/超长/黑名单词。带状态的限流、配额、预算仍留在网关。
        input_gate = build_input_gate(
            max_input_chars=settings.risk.max_input_chars,
            injection_enabled=settings.risk.prompt_injection_enabled,
            blocked_terms=tuple(settings.risk.blocked_terms),
            enabled=settings.risk.enabled,
        )
        llm = await build_llm_gateway(settings, secrets, risk)
        # 图的运行时：checkpoint 存哪由配置决定，内存 saver 会在启动日志里告警
        agent = await build_agent_runtime(
            store=boot.store,
            retriever=boot.retriever,
            gateway=llm,
            checkpoint_dsn=settings.agent.checkpoint_dsn,
            ttl_seconds=settings.agent.confirm_ttl_seconds,
            model=settings.llm.model,
            max_tokens=settings.llm.max_tokens,
            min_score=min_score_from(domain, settings.retrieval.min_score),
            intents=dict(domain.intents),
            max_history_turns=settings.agent.max_history_turns,
            max_steps=settings.agent.max_steps,
            max_cost_usd_per_task=settings.agent.max_cost_usd_per_task,
            assumed_call_cost_usd=settings.agent.assumed_call_cost_usd,
            context_budget=ContextBudget(
                total_chars=settings.agent.context_budget_chars,
                tool_chars=settings.agent.tool_output_chars,
                retrieval_chars=settings.agent.retrieval_context_chars,
                per_hit_chars=settings.agent.per_hit_chars,
                history_chars=settings.agent.history_context_chars,
            ),
        )

        application.state.domain = domain
        application.state.store = boot.store
        application.state.retriever = boot.retriever
        application.state.secrets = secrets
        application.state.risk = risk
        application.state.input_gate = input_gate
        application.state.llm = llm
        application.state.agent = agent
        application.state.ready = True

        logger.info(
            "app_started",
            env=settings.env,
            domain=domain.name,
            templates=len(domain.templates),
            rules=domain.rule_count,
            provider=settings.llm.provider,
            embedding=f"{settings.embedding.provider}:{settings.embedding.model}",
            model=settings.llm.model,
            checkpointer=agent.saver_kind,
            risk_enabled=settings.risk.enabled,
            contacts=boot.store.contact_count(),
            chunks=boot.retriever.size,
            # 「这次启动算了几条向量」必须在日志里可见：否则又退回「每次都全量」而无人察觉
            index_mode=settings.retrieval.indexing,
            index_embedded=boot.retriever.last_stats.embedded if boot.retriever.last_stats else 0,
            tools=tools,
        )
        try:
            yield
        finally:
            application.state.ready = False
            application.state.agent = None
            await agent.aclose()
            boot.store.close()
            await llm.aclose()
            await risk.aclose()
            logger.info("app_stopped", env=settings.env)

    app = FastAPI(
        title=settings.app.name,
        version=settings.app.version,
        docs_url="/docs" if settings.server.docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.server.docs_enabled else None,
        lifespan=lifespan,
    )

    app.state.settings = settings
    app.state.ready = False
    app.state.domain = None
    app.state.secrets = None
    app.state.risk = None
    app.state.llm = None

    if settings.server.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.server.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    app.add_middleware(SecurityHeadersMiddleware, settings=settings)
    app.add_middleware(RequestContextMiddleware, settings=settings)

    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(chat_router, prefix="/v1")
    app.include_router(summary_router, prefix="/v1")
    app.include_router(tasks_router, prefix="/v1")
    if settings.env in {"local", "test"}:
        app.include_router(demo_router, prefix="/v1")

    if settings.observability.metrics_enabled:
        app.include_router(metrics_router)

    setup_tracing(settings, app)
    return app
