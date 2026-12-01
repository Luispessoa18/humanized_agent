"""API v1: Conexões com sistemas externos (CRM etc.). A credencial é SÓ de escrita: nunca volta."""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import connectors
from .deps import api_key_auth, get_db
from .hosts import UrlNotAllowed, check_url
from .models import Agent, ApiKey, Connection, Tool

router = APIRouter(prefix="/v1", tags=["v1"])

NAME = re.compile(r"^[a-z][a-z0-9_-]{0,59}$")
CRED_REF = re.compile(r"^env:[A-Z][A-Z0-9_]{1,63}$")


class ConnectionIn(BaseModel):
    base_url: str = Field(max_length=300)
    auth_type: Literal["none", "bearer", "header", "basic", "query"] = "bearer"
    auth_name: str | None = Field(default=None, max_length=60, description="Cabeçalho/parâmetro (header|query) ou usuário (basic)")
    credential: str | None = Field(default=None, max_length=500, description="Chave do sistema externo. Só escrita: nunca é devolvida.")
    credential_ref: str | None = Field(default=None, description="Alternativa: env:NOME_DA_VARIAVEL")
    clear_credential: bool = False
    extra_headers: dict[str, str] | None = None
    enabled: bool = True


class TestIn(BaseModel):
    path: str = Field(default="/", max_length=300)


def view(c: Connection) -> dict:
    """Nunca inclui a credencial (nem cifrada)."""
    return {"name": c.name, "base_url": c.base_url, "auth_type": c.auth_type, "auth_name": c.auth_name,
            "has_credential": bool(c.credential_enc or c.credential_ref), "credential_hint": c.credential_hint,
            "credential_ref": c.credential_ref, "extra_headers": c.extra_headers, "enabled": c.enabled}


def _conn(db: Session, key: ApiKey, name: str) -> Connection:
    c = db.scalar(select(Connection).where(Connection.workspace_id == key.workspace_id, Connection.name == name))
    if not c:
        raise HTTPException(404, "Conexão não encontrada")
    return c


def apply_connection(c: Connection, body: ConnectionIn, request: Request) -> None:
    vault: connectors.Vault = request.app.state.engine.vault
    p = urlparse(body.base_url)
    if p.query or p.fragment:
        raise HTTPException(422, "A URL base não pode ter ? nem #; coloque parâmetros no caminho de cada ferramenta")
    try:
        check_url(body.base_url, allow_private=request.app.state.settings.allow_private_urls)
    except UrlNotAllowed as e:
        raise HTTPException(422, str(e)) from e
    if body.auth_type in ("header", "query") and not body.auth_name:
        raise HTTPException(422, "Informe o nome do cabeçalho ou do parâmetro que leva a chave (auth_name)")
    if body.credential_ref and not CRED_REF.match(body.credential_ref):
        raise HTTPException(422, "credential_ref deve ser env:NOME_DA_VARIAVEL")
    headers = body.extra_headers or {}
    if len(headers) > 10 or any(k.lower() in connectors.FORBIDDEN_HEADERS or not re.fullmatch(r"[A-Za-z0-9-]{1,60}", k)
                                 or len(v) > 200 for k, v in headers.items()):
        raise HTTPException(422, "Cabeçalhos extras inválidos (não use Authorization/Cookie: a chave vai em 'credential')")
    c.base_url, c.auth_type, c.auth_name, c.enabled = body.base_url.rstrip("/"), body.auth_type, body.auth_name, body.enabled
    c.extra_headers = headers
    if body.clear_credential:
        c.credential_enc = c.credential_hint = c.credential_ref = None
    if body.credential:
        c.credential_enc = vault.encrypt(body.credential)
        c.credential_hint = body.credential[-4:] if len(body.credential) >= 12 else "••••"
        c.credential_ref = None
    elif body.credential_ref:
        c.credential_ref, c.credential_enc, c.credential_hint = body.credential_ref, None, None
    if c.auth_type != "none" and not (c.credential_enc or c.credential_ref):
        raise HTTPException(422, "Informe a credencial (credential) ou uma referência (credential_ref)")


@router.get("/connections")
def list_connections(key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(select(Connection).where(Connection.workspace_id == key.workspace_id).order_by(Connection.name))
    return [view(c) for c in rows]


@router.put("/connections/{name}")
def put_connection(name: str, body: ConnectionIn, request: Request, key: ApiKey = Depends(api_key_auth),
                   db: Session = Depends(get_db, scope="function")):
    if not NAME.match(name):
        raise HTTPException(422, "Nome inválido: minúsculas, números, _ e -")
    c = db.scalar(select(Connection).where(Connection.workspace_id == key.workspace_id, Connection.name == name))
    if not c:
        c = Connection(workspace_id=key.workspace_id, name=name, base_url=body.base_url)
        db.add(c)
    apply_connection(c, body, request)
    db.flush()
    return view(c)


def in_use(db: Session, ws: str, name: str) -> list[str]:
    users = [f"ferramenta {t.name}" for t in db.scalars(select(Tool).where(Tool.workspace_id == ws, Tool.kind == "http"))
             if (t.http_spec or {}).get("connection") == name]
    users += [f"agente {a.name}" for a in db.scalars(select(Agent).where(Agent.workspace_id == ws))
              if (a.crm_context or {}).get("connection") == name]
    return users


@router.delete("/connections/{name}", status_code=204)
def delete_connection(name: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    c = _conn(db, key, name)
    users = in_use(db, key.workspace_id, name)
    if users:
        raise HTTPException(409, "Em uso por: " + ", ".join(users))
    db.delete(c)


@router.post("/connections/{name}/test")
def test_connection(name: str, body: TestIn, request: Request, key: ApiKey = Depends(api_key_auth),
                    db: Session = Depends(get_db, scope="function")):
    """GET no caminho informado. Devolve só o código HTTP: o corpo da resposta nunca é exposto."""
    c = _conn(db, key, name)
    eng = request.app.state.engine
    try:
        method, url, headers, params, _ = connectors.build_request(
            c, connectors.secret_of(c, eng.vault), {"method": "GET", "path": body.path},
            {"args": {}, "contact": {}, "conversation": {}})
        check_url(url, allow_private=request.app.state.settings.allow_private_urls)
    except (connectors.ConnectorError, UrlNotAllowed) as e:
        return {"ok": False, "status_code": None, "message": str(e)[:150]}
    client = eng.host_client or httpx.Client(timeout=10, follow_redirects=False)
    try:
        r = client.request("GET", url, headers=headers, params=params or None)
    except httpx.HTTPError:
        return {"ok": False, "status_code": None, "message": "Não foi possível conectar."}
    finally:
        if eng.host_client is None:
            client.close()
    return {"ok": r.status_code < 400, "status_code": r.status_code,
            "message": "Autenticação recusada: confira a chave." if r.status_code in (401, 403) else ""}


# ── Chaves dos provedores de IA (uma por provedor, usadas por todos os agentes) ──────────────

from .ai.providers import PROVIDERS  # noqa: E402


class ProviderKeyIn(BaseModel):
    credential: str | None = Field(default=None, max_length=500, description="Chave do provedor. Só escrita.")
    base_url: str | None = Field(default=None, max_length=200, description="Endereço (9router, personalizado, local). Opcional nos demais.")
    clear_credential: bool = False


def provider_key_view(provider: str, row) -> dict:  # noqa: ANN001
    return {"provider": provider, "has_key": bool(row and row.credential_enc),
            "credential_hint": row.credential_hint if row else None, "base_url": row.base_url if row else None}


def save_provider_key(db: Session, request: Request, workspace_id: str, provider: str, body: ProviderKeyIn):
    from .models import ProviderKey, utcnow

    if provider not in PROVIDERS:
        raise HTTPException(404, "Provedor desconhecido")
    secret = (body.credential or "").strip()
    if secret and (len(secret) < 8 or re.search(r"\s", secret)):
        raise HTTPException(422, "A chave parece inválida (muito curta ou com espaços/quebras de linha)")
    if body.base_url:
        try:
            check_url(body.base_url, allow_private=request.app.state.settings.allow_private_urls)
        except UrlNotAllowed as e:
            raise HTTPException(422, str(e)) from e
    row = db.scalar(select(ProviderKey).where(ProviderKey.workspace_id == workspace_id, ProviderKey.provider == provider))
    if not row:
        row = ProviderKey(workspace_id=workspace_id, provider=provider)
        db.add(row)
    if body.clear_credential:
        row.credential_enc = row.credential_hint = None
    if secret:
        row.credential_enc = request.app.state.engine.vault.encrypt(secret)
        row.credential_hint = secret[-4:]
    if body.base_url is not None:
        row.base_url = body.base_url.strip().rstrip("/") or None
    row.updated_at = utcnow()
    db.flush()
    return row


@router.get("/provider-keys")
def list_provider_keys(key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    from .models import ProviderKey

    rows = {r.provider: r for r in db.scalars(select(ProviderKey).where(ProviderKey.workspace_id == key.workspace_id))}
    return [provider_key_view(p, rows.get(p)) for p in PROVIDERS]


@router.put("/provider-keys/{provider}")
def put_provider_key(provider: str, body: ProviderKeyIn, request: Request, key: ApiKey = Depends(api_key_auth),
                     db: Session = Depends(get_db, scope="function")):
    return provider_key_view(provider, save_provider_key(db, request, key.workspace_id, provider, body))


@router.delete("/provider-keys/{provider}", status_code=204)
def delete_provider_key(provider: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    from .models import ProviderKey

    row = db.scalar(select(ProviderKey).where(ProviderKey.workspace_id == key.workspace_id, ProviderKey.provider == provider))
    if not row:
        raise HTTPException(404, "Nenhuma chave guardada para este provedor")
    db.delete(row)
