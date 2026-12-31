"""Application factory. Run with `uvicorn app.main:create_app --factory`."""

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app import web
from app.agents.prompts import PROMPT_VERSION
from app.agents.refunds import REFUND_PROMPT_VERSION
from app.api import health
from app.api.v1.router import router as v1_router
from app.core.config import Environment, Settings, get_settings
from app.core.logging import configure_logging, request_id_var
from app.db import POOL_TIMEOUT_SECONDS, build_engine, build_session_factory
from app.schemas.error import error_responses
from app.services.chat_models import build_chat_model
from app.services.draft_limits import DraftLimits
from app.services.drafts import DraftModel
from app.services.errors import DomainError, LimitReachedError, ServiceBusyError
from app.services.knowledge_search import build_search_engine
from app.services.payment_provider import SimulatedPaymentProvider
from app.services.refund_runs import refund_rules
from app.services.sign_in_limit import SignInLimits

logger = logging.getLogger(__name__)


async def _log_request(request: Request, call_next):
    request_id = str(uuid4())
    token = request_id_var.set(request_id)
    started = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Answers can hold cases and people. No browser or proxy may keep a copy, so the
        # back button on a shared computer shows nothing.
        # Only the files of the web app, which hold no data, say something else.
        response.headers.setdefault("Cache-Control", "no-store")
        return response
    finally:
        # The query string is left out because it may carry personal data.
        logger.info(
            "request completed",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status_code": status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            },
        )
        request_id_var.reset(token)


async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's default response echoes the input, which could be a password.
    errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


async def _domain_error(_: Request, exc: DomainError) -> JSONResponse:
    response = JSONResponse({"detail": exc.message, "code": exc.code}, status_code=exc.status)
    if exc.status == HTTPStatus.SERVICE_UNAVAILABLE and exc.code == ServiceBusyError.code:
        response.headers["Retry-After"] = str(POOL_TIMEOUT_SECONDS)
    if isinstance(exc, LimitReachedError):
        response.headers["Retry-After"] = str(exc.retry_after_seconds)
    return response


async def _no_free_connection(request: Request, _: PoolTimeoutError) -> JSONResponse:
    logger.error("no database connection was free")
    return await _domain_error(request, ServiceBusyError())


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    engine = build_engine(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info("application started", extra={"environment": settings.environment.value})
        yield
        engine.dispose()
        logger.info("application stopped")

    is_production = settings.environment is Environment.PRODUCTION
    app = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
        openapi_url=None if is_production else "/openapi.json",
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = build_session_factory(engine)
    # The only provider there is. It never moves real money.
    app.state.payment_provider = SimulatedPaymentProvider(app.state.session_factory)

    app.state.search_engine = build_search_engine(settings)
    # Only to save with a request what will make it. The draft worker asks the model.
    chat = build_chat_model(settings, {})
    app.state.draft_model = chat and DraftModel(chat.provider, chat.model, PROMPT_VERSION)
    app.state.refund_model = chat and DraftModel(chat.provider, chat.model, REFUND_PROMPT_VERSION)
    app.state.refund_rules = refund_rules(settings)
    app.state.draft_limits = DraftLimits.of(settings)
    app.state.sign_in_limits = SignInLimits()

    app.middleware("http")(_log_request)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(DomainError, _domain_error)
    app.add_exception_handler(PoolTimeoutError, _no_free_connection)
    app.include_router(health.router)
    app.include_router(v1_router, responses=error_responses(ServiceBusyError))
    if settings.web_dir:
        web.serve(app, settings.web_dir, https=settings.web_origin.startswith("https:"))
    return app
