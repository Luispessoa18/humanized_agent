"""Dependências do FastAPI: sessão de banco, chave de API, login do painel."""

from __future__ import annotations

from collections.abc import Iterator

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ApiKey, Workspace, utcnow
from .security import hash_key
from .sidecar import SidecarClient


def get_db(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as db:
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise


def get_sidecar(request: Request) -> SidecarClient:
    return request.app.state.sidecar


def api_key_auth(
    request: Request, authorization: str | None = Header(default=None), db: Session = Depends(get_db, scope="function")
) -> ApiKey:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Chave de API ausente")
    key = db.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(token.strip())))
    if not key or key.revoked_at:
        raise HTTPException(401, "Chave de API inválida")
    # Para o registro de requisições (main.py): quem chamou, sem guardar a chave.
    request.state.api_workspace_id = key.workspace_id
    request.state.api_key_prefix = key.prefix
    ws = db.get(Workspace, key.workspace_id)
    if ws is not None and not ws.active:
        raise HTTPException(403, "Conta suspensa. Fale com o suporte do Hidrachat.")
    # Grava o "último uso" no máximo uma vez por minuto: cada escrita disputa o lock do SQLite.
    last = key.last_used_at
    now = utcnow()
    if last is None or (now - (last if last.tzinfo else last.replace(tzinfo=now.tzinfo))).total_seconds() > 60:
        key.last_used_at = now
    return key


class LoginRequired(Exception):
    pass


def panel_auth(request: Request) -> None:
    if not request.session.get("admin"):
        raise LoginRequired()
