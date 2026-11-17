"""Aplicação FastAPI: API v1, eventos do sidecar e painel."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from . import apidocs, api, api_agents, api_connections, api_knowledge, events, panel, panel_agents, panel_c, panel_sim
from .config import Settings, load_settings
from .db import make_engine, make_session_factory, upgrade_schema
from .deps import LoginRequired
from .engine import Engine
from .models import Base, Workspace
from .sidecar import SidecarClient

BASE = Path(__file__).parent


def create_app(settings: Settings | None = None, sidecar: SidecarClient | None = None) -> FastAPI:
    settings = settings or load_settings()
    engine = make_engine(settings.database_url)
    upgrade_schema(engine, Base.metadata)  # paliativo até o Alembic (só adiciona colunas/tabelas)
    factory = make_session_factory(engine)
    with factory() as db:
        if not db.scalar(select(Workspace.id)):
            db.add(Workspace(name="Padrão"))
            db.commit()

    app = FastAPI(title="WA-agent API", version=apidocs.VERSION, docs_url="/docs", redoc_url="/redoc",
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
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    app.include_router(api.router)
    app.include_router(api_agents.router)
    app.include_router(api_knowledge.router)
    app.include_router(api_connections.router)
    app.include_router(events.router)
    app.include_router(panel.router)
    app.include_router(panel.protected)
    app.include_router(panel_agents.router)
    app.include_router(panel_c.router)
    app.include_router(panel_sim.router)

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


def app_factory() -> FastAPI:  # uvicorn --factory app.main:app_factory
    return create_app()
