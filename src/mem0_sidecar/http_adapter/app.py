import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress

import anyio
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from mem0_sidecar.config import SidecarSettings, load_settings
from mem0_sidecar.core.memory_ops import (
    MemoryReadValidationError,
    MutationConflictError,
)
from mem0_sidecar.http_adapter.capability_routes import capability_router
from mem0_sidecar.http_adapter.category_routes import category_router
from mem0_sidecar.http_adapter.client_auth import ClientAuthVerifier
from mem0_sidecar.http_adapter.consolidation_routes import consolidation_router
from mem0_sidecar.http_adapter.dependencies import require_operator_principal
from mem0_sidecar.http_adapter.entity_routes import entity_router
from mem0_sidecar.http_adapter.event_routes import event_router
from mem0_sidecar.http_adapter.export_routes import export_router
from mem0_sidecar.http_adapter.extraction_policy_routes import extraction_policy_router
from mem0_sidecar.http_adapter.memory_routes import memory_router
from mem0_sidecar.http_adapter.oss_memory_routes import oss_memory_router
from mem0_sidecar.http_adapter.ranking_routes import ranking_router
from mem0_sidecar.mem0_client.client import Mem0RestClient, Mem0UpstreamError
from mem0_sidecar.observability import RequestLoggingMiddleware, configure_logging
from mem0_sidecar.store.database import create_engine_from_url, create_session_factory
from mem0_sidecar.store.models import Base
from mem0_sidecar.store.repositories import ProjectRepository
from mem0_sidecar.workers.add_recovery import AddRecoveryWorker
from mem0_sidecar.workers.consolidation import ConsolidationRuntime
from mem0_sidecar.workers.direct_write_sync import DirectWriteSyncWorker

logger = logging.getLogger(__name__)


async def _run_supervised_loop(
    *,
    name: str,
    loop: Callable[[asyncio.Event], Awaitable[None]],
    stop: asyncio.Event,
    retry_seconds: float,
) -> None:
    while not stop.is_set():
        try:
            await loop(stop)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s failed; restarting", name)
        else:
            if stop.is_set():
                return
            logger.error("%s exited unexpectedly; restarting", name)
        try:
            await asyncio.wait_for(stop.wait(), timeout=retry_seconds)
        except TimeoutError:
            pass


def create_app(
    settings: SidecarSettings | None = None,
    *,
    session_factory=None,
    mem0_client=None,
    client_auth_verifier=None,
) -> FastAPI:
    settings = settings or load_settings()
    configure_logging(settings)

    if session_factory is None:
        engine = create_engine_from_url(settings.database_url)
        Base.metadata.create_all(engine)
        session_factory = create_session_factory(engine)

    with session_factory() as session:
        ProjectRepository(session).upsert_default_project(
            project_id=settings.default_project_id,
            name=settings.default_project_id,
            mem0_base_url=settings.mem0_base_url,
        )
        session.commit()

    if mem0_client is None:
        mem0_client = Mem0RestClient(
            base_url=settings.mem0_base_url,
            api_key=settings.mem0_api_key,
            api_key_header_name=settings.mem0_api_key_header_name,
            api_key_prefix=settings.mem0_api_key_prefix,
            extra_headers=settings.mem0_extra_headers,
            request_timeout_seconds=settings.mem0_request_timeout_seconds,
            connect_timeout_seconds=settings.mem0_connect_timeout_seconds,
            verify_tls=settings.mem0_verify_tls,
            ca_bundle=settings.mem0_ca_bundle,
            memories_path=settings.mem0_memories_path,
            search_path=settings.mem0_search_path,
        )
    if client_auth_verifier is None:
        client_auth_verifier = ClientAuthVerifier(
            enabled=settings.client_auth_enabled,
            base_url=settings.mem0_base_url,
            admin_api_key=settings.mem0_api_key,
            auth_path=settings.client_auth_path,
            timeout_seconds=settings.client_auth_timeout_seconds,
            allow_bootstrap_admin=settings.client_auth_allow_bootstrap_admin,
            verify_tls=settings.mem0_verify_tls,
            ca_bundle=settings.mem0_ca_bundle,
        )

    @asynccontextmanager
    async def worker_lifespan(app: FastAPI):
        recovery_stop = anyio.Event()
        recovery_worker = AddRecoveryWorker(
            session_factory=session_factory,
            mem0_client=mem0_client,
        )
        recovery_task = asyncio.create_task(
            recovery_worker.run_forever(recovery_stop),
            name="mem0-add-recovery",
        )
        app.state.add_recovery_task = recovery_task
        task = None
        stop = None
        consolidation_tasks: list[asyncio.Task[None]] = []
        consolidation_stop = None
        if settings.direct_write_sync_enabled:
            stop = asyncio.Event()
            worker = DirectWriteSyncWorker(
                settings=settings,
                session_factory=session_factory,
                mem0_client=mem0_client,
            )
            task = asyncio.create_task(
                worker.run_forever(stop),
                name="mem0-direct-write-sync",
            )
            app.state.direct_write_sync_stop = stop
            app.state.direct_write_sync_task = task
        if settings.consolidation_enabled:
            consolidation_stop = asyncio.Event()
            runtime = ConsolidationRuntime(
                settings=settings,
                session_factory=session_factory,
                mem0_client=mem0_client,
            )
            scheduler_task = asyncio.create_task(
                _run_supervised_loop(
                    name="consolidation scheduler",
                    loop=runtime.scheduler_loop,
                    stop=consolidation_stop,
                    retry_seconds=settings.worker_poll_interval_seconds,
                ),
                name="mem0-consolidation-scheduler",
            )
            worker_task = asyncio.create_task(
                _run_supervised_loop(
                    name="consolidation worker",
                    loop=runtime.worker_loop,
                    stop=consolidation_stop,
                    retry_seconds=settings.worker_poll_interval_seconds,
                ),
                name="mem0-consolidation-worker",
            )
            consolidation_tasks.extend((scheduler_task, worker_task))
            app.state.consolidation_stop = consolidation_stop
            app.state.consolidation_scheduler_task = scheduler_task
            app.state.consolidation_worker_task = worker_task
        try:
            yield
        finally:
            recovery_stop.set()
            recovery_task.cancel()
            with suppress(asyncio.CancelledError):
                await recovery_task
            if stop is not None:
                stop.set()
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if consolidation_stop is not None:
                consolidation_stop.set()
            for consolidation_task in consolidation_tasks:
                consolidation_task.cancel()
            for consolidation_task in consolidation_tasks:
                with suppress(asyncio.CancelledError):
                    await consolidation_task

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            if isinstance(mem0_client, Mem0RestClient):
                await stack.enter_async_context(mem0_client.connection_pool())
            if not settings.reviewed_dedicated_ingress:
                await stack.enter_async_context(worker_lifespan(app))
            yield

    app = FastAPI(title="Mem0 Platform Sidecar", lifespan=lifespan)
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.mem0_client = mem0_client
    app.state.client_auth_verifier = client_auth_verifier
    app.state.memory_cursor_secret = (
        settings.memory_cursor_secret.get_secret_value().encode()
        if settings.memory_cursor_secret is not None
        else secrets.token_bytes(32)
    )
    app.add_middleware(
        RequestLoggingMiddleware,
        request_id_header=settings.request_id_header,
    )
    if settings.reviewed_fixture_enabled != settings.reviewed_dedicated_ingress:
        raise ValueError("Reviewed visibility requires dedicated ingress")
    if settings.reviewed_dedicated_ingress:
        if settings.direct_write_sync_enabled or settings.consolidation_enabled:
            raise ValueError("Shared index workers are incompatible with reviewed ingress")
        @app.middleware("http")
        async def restrict_reviewed_ingress(request, call_next):
            if request.method != "POST" or request.scope["path"] not in {
                "/search", "/reviewed/submit", "/reviewed/receipt", "/reviewed/discover"
            }:
                return JSONResponse(status_code=404, content={"detail":"Not found"})
            return await call_next(request)
    if settings.reviewed_fixture_enabled:
        from .reviewed import reviewed_router
        app.include_router(reviewed_router(settings))
    app.include_router(memory_router)
    app.include_router(oss_memory_router)
    protected = [Depends(require_operator_principal)]
    app.include_router(capability_router, dependencies=protected)
    app.include_router(event_router, dependencies=protected)
    app.include_router(entity_router, dependencies=protected)
    app.include_router(category_router, dependencies=protected)
    app.include_router(consolidation_router, dependencies=protected)
    app.include_router(export_router, dependencies=protected)
    app.include_router(extraction_policy_router, dependencies=protected)
    app.include_router(ranking_router, dependencies=protected)

    @app.exception_handler(MemoryReadValidationError)
    async def read_validation_handler(
        _request: Request, exc: MemoryReadValidationError
    ) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(MutationConflictError)
    async def mutation_conflict_handler(
        _request: Request,
        exc: MutationConflictError,
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(Mem0UpstreamError)
    async def upstream_error_handler(
        _request: Request,
        _exc: Mem0UpstreamError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=502,
            content={"detail": "Mem0 upstream request failed"},
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "mem0-platform-sidecar"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        try:
            with app.state.session_factory() as session:
                session.execute(text("SELECT 1"))
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "status": "error",
                    "service": "mem0-platform-sidecar",
                    "database": "unavailable",
                },
            ) from exc

        return {
            "status": "ok",
            "service": "mem0-platform-sidecar",
            "database": "ok",
        }

    return app
