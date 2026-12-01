"""Aplicação FastAPI: API v1, eventos do sidecar e painel."""

from __future__ import annotations

import itertools
import logging
import time
from datetime import timedelta
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from . import admin, apidocs, api, api_agents, api_connections, api_knowledge, api_sim, events, panel, panel_agents, panel_c, panel_sim
from .config import Settings, load_settings
from .db import make_engine, make_session_factory, upgrade_schema
from .deps import LoginRequired
from .engine import Engine
from .models import ApiRequest, Base, Workspace, utcnow
from .sidecar import SidecarClient

BASE = Path(__file__).parent
log = logging.getLogger("wa_agent")


def create_app(settings: Settings | None = None, sidecar: SidecarClient | None = None) -> FastAPI:
    settings = settings or load_settings()
    engine = make_engine(settings.database_url)
    upgrade_schema(engine, Base.metadata)  # paliativo até o Alembic (só adiciona colunas/tabelas)
    factory = make_session_factory(engine)
    with factory() as db:
        if not db.scalar(select(Workspace.id)):
            db.add(Workspace(name="Padrão"))
            db.commit()

    app = FastAPI(title="Hidrachat API", version=apidocs.VERSION, docs_url="/docs", redoc_url="/redoc",
                  swagger_ui_parameters={"persistAuthorization": True, "filter": True, "docExpansion": "list",
                                         "displayRequestDuration": True, "tryItOutEnabled": True})
    apidocs.install(app)
    app.state.settings = settings
    app.state.db_engine = engine
    app.state.session_factory = factory
    app.state.sidecar = sidecar or SidecarClient(settings.sidecar_url, settings.sidecar_secret)
    app.state.engine = Engine(factory, app.state.sidecar, settings)

    @app.on_event("startup")
    def _start_worker() -> None:
        if settings.worker_enabled:
            app.state.engine.start()

    @app.on_event("shutdown")
    def _stop_worker() -> None:
        app.state.engine.stop()

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        same_site="lax",
        https_only=settings.is_prod,
        max_age=60 * 60 * 12,
        session_cookie="wa_session",
    )
    @app.middleware("http")
    async def _log_api_requests(request: Request, call_next):  # noqa: ANN202
        """Registra cada chamada a /v1 e /admin/v1 (quem, rota, status, tempo) para o painel admin.
        Nunca guarda corpo, cabeçalhos nem a chave. Falha aqui não derruba a requisição."""
        path = request.url.path
        if not (path.startswith("/v1/") or path.startswith("/admin/v1/")):
            return await call_next(request)
        t0 = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            row = ApiRequest(
                workspace_id=getattr(request.state, "api_workspace_id", None),
                key_prefix=getattr(request.state, "api_key_prefix", None),
                method=request.method[:8], route=(getattr(route, "path", None) or "(rota inexistente)")[:200],
                status=status, duration_ms=int((time.perf_counter() - t0) * 1000),
                ip=(request.client.host if request.client else None))
            try:
                await run_in_threadpool(_save_request, factory, row)
            except Exception:  # pragma: no cover
                log.exception("falha ao registrar requisição")

    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    app.include_router(api.router)
    app.include_router(api_agents.router)
    app.include_router(api_knowledge.router)
    app.include_router(api_connections.router)
    app.include_router(api_sim.router)
    app.include_router(events.router)
    app.include_router(panel.router)
    app.include_router(panel.protected)
    app.include_router(panel_agents.router)
    app.include_router(panel_c.router)
    app.include_router(panel_sim.router)
    app.include_router(admin.api)
    app.include_router(admin.panel)

    @app.get("/", include_in_schema=False)
    def landing(request: Request):
        return panel.render(request, "landing.html", year=utcnow().year)

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, _: LoginRequired):
        if request.headers.get("hx-request"):
            from fastapi.responses import Response

            return Response(status_code=204, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    @app.get("/health")
    def health():
        return {"ok": True}

    return app


_saved = itertools.count(1)


def _save_request(factory, row: ApiRequest) -> None:  # noqa: ANN001
    with factory() as db:
        db.add(row)
        if next(_saved) % 500 == 0:  # faxina de vez em quando: 90 dias de histórico
            db.query(ApiRequest).filter(ApiRequest.created_at < utcnow() - timedelta(days=90)).delete()
        db.commit()


def app_factory() -> FastAPI:  # uvicorn --factory app.main:app_factory
    return create_app()
