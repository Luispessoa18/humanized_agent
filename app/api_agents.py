"""API v1 da Fase B: agentes, ferramentas do hospedeiro, webhooks, modo da conversa e aprovações."""

from __future__ import annotations

import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from jsonschema import Draft202012Validator, SchemaError
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import service, webhooks
from .api import _channel, _own_channel
from .deps import api_key_auth, get_db
from .hosts import UrlNotAllowed, check_url, new_secret
from .models import Agent, ApiKey, Conversation, PendingAction, Tool, WebhookEndpoint

router = APIRouter(prefix="/v1", tags=["v1"])

TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


class ToolIn(BaseModel):
    description: str = Field(min_length=1, max_length=1000)
    input_schema: dict
    #: host: URL do seu sistema (recebe o envelope assinado). http: ignorado (usa a Conexão).
    url: str | None = Field(default=None, max_length=500)
    kind: Literal["host", "http"] = "host"
    #: kind=http → {"connection", "method", "path", "query", "body", "response_fields", "timeout"}
    http: dict | None = None
    #: None = padrão: pede aprovação em chamadas http que escrevem (POST/PUT/PATCH/DELETE).
    requires_confirmation: bool | None = None
    enabled: bool = True
    #: kind=host: segredo da assinatura definido pelo hospedeiro (só escrita; troca o atual). Sem ele,
    #: o WA-agent gera um e devolve só na criação.
    secret: str | None = Field(default=None, min_length=32, max_length=200)


class WebhookIn(BaseModel):
    url: str = Field(max_length=500)
    events: list[str] = Field(default_factory=lambda: ["*"])
    #: Segredo da assinatura definido pelo hospedeiro (só escrita). Sem ele, o WA-agent gera um.
    secret: str | None = Field(default=None, min_length=32, max_length=200)


class ModeIn(BaseModel):
    mode: Literal["bot", "human"]


class ChannelAgentIn(BaseModel):
    agent_id: str | None = None


def _tool(t: Tool) -> dict:
    return {"name": t.name, "description": t.description, "input_schema": t.input_schema, "url": t.url,
            "kind": t.kind, "http": t.http_spec, "requires_confirmation": t.requires_confirmation,
            "enabled": t.enabled}


def _pending(p: PendingAction) -> dict:
    return {"id": p.id, "tool": p.tool_name, "arguments": p.arguments, "status": p.status,
            "conversation_id": p.conversation_id, "result": p.result, "created_at": p.created_at.isoformat()}


def validate_tool(name: str, body: ToolIn, request: Request) -> None:
    if not TOOL_NAME.match(name) or name == "handoff_to_human":
        raise HTTPException(422, "Nome inválido: use letras minúsculas, números e _ (não pode ser handoff_to_human)")
    try:
        Draft202012Validator.check_schema(body.input_schema)
    except SchemaError as e:
        raise HTTPException(422, f"input_schema inválido: {e.message[:150]}") from e
    if body.input_schema.get("type") != "object":
        raise HTTPException(422, "input_schema precisa ser type: object")
    if body.kind == "http":
        return  # validado por validate_http (precisa do banco)
    if not body.url:
        raise HTTPException(422, "Informe a url do seu sistema (ferramenta kind=host)")
    try:
        check_url(body.url, allow_private=request.app.state.settings.allow_private_urls)
    except UrlNotAllowed as e:
        raise HTTPException(422, str(e)) from e


def validate_http(db: Session, workspace_id: str, body: ToolIn) -> tuple[dict, str]:
    """Valida uma ferramenta http: conexão existente, caminho, {args.x} declarados, campos de resposta."""
    from . import connectors
    from .models import Connection

    spec = dict(body.http or {})
    conn = db.scalar(select(Connection).where(Connection.workspace_id == workspace_id,
                                              Connection.name == spec.get("connection")))
    if not conn:
        raise HTTPException(422, "Conexão não encontrada: cadastre em PUT /v1/connections/{nome}")
    try:
        clean = connectors.validate_spec(spec, body.input_schema)
    except connectors.ConnectorError as e:
        raise HTTPException(422, str(e)) from e
    return {"connection": conn.name, **clean}, conn.base_url


@router.get("/agents")
def list_agents(key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(select(Agent).where(Agent.workspace_id == key.workspace_id)).all()
    return [{"id": a.id, "name": a.name, "enabled": a.enabled, "provider": a.provider, "model": a.model,
             "allowed_tools": a.allowed_tools} for a in rows]


@router.post("/channels/{channel_id}/agent")
def set_channel_agent(channel_id: str, body: ChannelAgentIn, key: ApiKey = Depends(api_key_auth),
                      db: Session = Depends(get_db, scope="function")):
    ch = _own_channel(db, key, channel_id)
    if body.agent_id:
        a = db.get(Agent, body.agent_id)
        if not a or a.workspace_id != key.workspace_id:
            raise HTTPException(404, "Agente não encontrado")
    ch.agent_id = body.agent_id
    return {**_channel(ch), "agent_id": ch.agent_id}


@router.get("/tools")
def list_tools(key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(select(Tool).where(Tool.workspace_id == key.workspace_id).order_by(Tool.name))
    return [_tool(t) for t in rows]


@router.put("/tools/{name}")
def put_tool(name: str, body: ToolIn, request: Request, key: ApiKey = Depends(api_key_auth),
             db: Session = Depends(get_db, scope="function")):
    """Registra ou atualiza uma ferramenta. O `secret` (para validar a assinatura das chamadas)
    só aparece na criação."""
    validate_tool(name, body, request)
    spec, url = (validate_http(db, key.workspace_id, body) if body.kind == "http" else (None, body.url))
    t = db.scalar(select(Tool).where(Tool.workspace_id == key.workspace_id, Tool.name == name))
    created = t is None
    if created:
        t = Tool(workspace_id=key.workspace_id, name=name, secret=new_secret("tsec"))
        db.add(t)
    if body.secret and body.kind == "host":
        t.secret = body.secret
    t.description, t.input_schema, t.url = body.description, body.input_schema, url
    t.kind, t.http_spec = body.kind, spec
    confirm = body.requires_confirmation
    if confirm is None:  # escrever num sistema externo pede aprovação, a menos que você diga o contrário
        confirm = body.kind == "http" and spec["method"] != "GET"
    t.requires_confirmation, t.enabled = confirm, body.enabled
    db.flush()
    show = created and body.kind == "host" and not body.secret
    return {**_tool(t), **({"secret": t.secret} if show else {})}


@router.delete("/tools/{name}", status_code=204)
def delete_tool(name: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    t = db.scalar(select(Tool).where(Tool.workspace_id == key.workspace_id, Tool.name == name))
    if not t:
        raise HTTPException(404, "Ferramenta não encontrada")
    db.delete(t)


@router.get("/webhooks")
def list_webhooks(key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(select(WebhookEndpoint).where(WebhookEndpoint.workspace_id == key.workspace_id)).all()
    return [{"id": w.id, "url": w.url, "events": w.events, "enabled": w.enabled} for w in rows]


@router.post("/webhooks", status_code=201)
def create_webhook(body: WebhookIn, request: Request, key: ApiKey = Depends(api_key_auth),
                   db: Session = Depends(get_db, scope="function")):
    bad = [e for e in body.events if e != "*" and e not in webhooks.EVENTS]
    if bad or not body.events:
        raise HTTPException(422, f"Eventos válidos: {', '.join(webhooks.EVENTS)} ou *")
    try:
        check_url(body.url, allow_private=request.app.state.settings.allow_private_urls)
    except UrlNotAllowed as e:
        raise HTTPException(422, str(e)) from e
    w = WebhookEndpoint(workspace_id=key.workspace_id, url=body.url, events=body.events,
                        secret=body.secret or new_secret("whsec"))
    db.add(w)
    db.flush()
    return {"id": w.id, "url": w.url, "events": w.events, **({} if body.secret else {"secret": w.secret})}


@router.delete("/webhooks/{webhook_id}", status_code=204)
def delete_webhook(webhook_id: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    w = db.get(WebhookEndpoint, webhook_id)
    if not w or w.workspace_id != key.workspace_id:
        raise HTTPException(404, "Webhook não encontrado")
    w.enabled = False  # preserva o histórico de entregas


@router.put("/conversations/{conversation_id}/mode")
def put_mode(conversation_id: str, body: ModeIn, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    conv = db.get(Conversation, conversation_id)
    if not conv or conv.workspace_id != key.workspace_id:
        raise HTTPException(404, "Conversa não encontrada")
    service.set_mode(db, conv, body.mode)
    return {"id": conv.id, "mode": conv.mode}


@router.get("/pending-actions")
def list_pending(status: str = "pending", key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(
        select(PendingAction)
        .where(PendingAction.workspace_id == key.workspace_id, PendingAction.status == status)
        .order_by(PendingAction.created_at.desc()).limit(100)
    ).all()
    return [_pending(p) for p in rows]


def _decide(approve: bool, pa_id: str, request: Request, key: ApiKey, db: Session) -> dict:
    pa = db.get(PendingAction, pa_id)
    if not pa or pa.workspace_id != key.workspace_id:
        raise HTTPException(404, "Ação não encontrada")
    try:
        request.app.state.engine.decide(db, pa, approve=approve, by=f"api:{key.prefix}")
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    return _pending(pa)


@router.post("/pending-actions/{pa_id}/approve")
def approve_pending(pa_id: str, request: Request, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    return _decide(True, pa_id, request, key, db)


@router.post("/pending-actions/{pa_id}/reject")
def reject_pending(pa_id: str, request: Request, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    return _decide(False, pa_id, request, key, db)


# ── Agentes: criar, ajustar, ativar/desativar, decisões ──────────────────────

CRED_REF = re.compile(r"^env:[A-Z][A-Z0-9_]{1,63}$")


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    enabled: bool = True
    provider: Literal["anthropic", "openai", "gemini", "openrouter", "9router", "custom", "local", "fake"] = "anthropic"
    model: str = Field(default="claude-sonnet-5-5", max_length=80)
    credential_ref: str | None = None
    base_url: str | None = Field(default=None, max_length=200)
    system_prompt: str = Field(default="", max_length=8000)
    personality: str = Field(default="", max_length=2000)
    handoff_message: str | None = Field(default=None, max_length=500)
    #: false: a IA não usa o nome do perfil do WhatsApp (pode ser apelido) — só o do seu cadastro.
    use_profile_name: bool = True
    temperature: float = Field(default=0.3, ge=0, le=1)
    max_tokens: int = Field(default=1024, ge=64, le=4096)
    allowed_tools: list[str] = Field(default_factory=list)
    humanization: dict | None = None
    schedule: dict | None = None
    flow_id: str | None = None
    #: {"connection", "path", "query", "fields": {rótulo: caminho}, "ttl_seconds"}; {} desliga
    crm_context: dict | None = None


class AgentPatch(AgentIn):
    name: str | None = Field(default=None, min_length=1, max_length=120)  # type: ignore[assignment]
    enabled: bool | None = None  # type: ignore[assignment]
    provider: Literal["anthropic", "openai", "gemini", "openrouter", "9router", "custom", "local", "fake"] | None = None  # type: ignore[assignment]
    model: str | None = Field(default=None, max_length=80)  # type: ignore[assignment]
    system_prompt: str | None = Field(default=None, max_length=8000)  # type: ignore[assignment]
    personality: str | None = Field(default=None, max_length=2000)  # type: ignore[assignment]
    use_profile_name: bool | None = None  # type: ignore[assignment]
    temperature: float | None = Field(default=None, ge=0, le=1)  # type: ignore[assignment]
    max_tokens: int | None = Field(default=None, ge=64, le=4096)  # type: ignore[assignment]
    allowed_tools: list[str] | None = None  # type: ignore[assignment]


class InboundIn(BaseModel):
    channel_id: str
    message_id: str = Field(min_length=1, max_length=120, description="Id da mensagem no sistema de origem (idempotência)")
    phone: str
    text: str = Field(min_length=1, max_length=4000)
    name: str | None = Field(default=None, max_length=160)
    external_id: str | None = Field(default=None, max_length=120)
    timestamp: str | None = None


def agent_view(a: Agent) -> dict:
    return {"id": a.id, "name": a.name, "enabled": a.enabled, "provider": a.provider, "model": a.model,
            "credential_ref": a.credential_ref, "base_url": a.base_url, "system_prompt": a.system_prompt,
            "personality": a.personality, "handoff_message": a.handoff_message,
            "use_profile_name": a.use_profile_name is not False, "temperature": a.temperature,
            "max_tokens": a.max_tokens, "allowed_tools": a.allowed_tools, "humanization": a.humanization,
            "schedule": a.schedule, "flow_id": a.flow_id, "crm_context": a.crm_context}


def check_provider(db: Session, workspace_id: str, data: dict, current: Agent | None = None) -> None:
    """9router e personalizado não têm endereço padrão: precisa estar no agente ou junto da chave do provedor."""
    from .models import ProviderKey

    provider = data.get("provider") or (current.provider if current else None)
    from .ai.providers import NEEDS_URL

    if provider not in NEEDS_URL:
        return
    base = data.get("base_url") if "base_url" in data else (current.base_url if current else None)
    if base:
        return
    row = db.scalar(select(ProviderKey).where(ProviderKey.workspace_id == workspace_id, ProviderKey.provider == provider))
    if not (row and row.base_url):
        raise HTTPException(422, f"{provider} precisa do endereço: informe em Chaves de IA (ex.: https://api.exemplo.com/v1)")


def check_flow(db: Session, workspace_id: str, flow_id: str | None) -> None:
    from .models import Flow

    if flow_id:
        f = db.get(Flow, flow_id)
        if not f or f.workspace_id != workspace_id:
            raise HTTPException(422, "Fluxo não encontrado")


def check_crm(db: Session, workspace_id: str, data: dict) -> None:
    """Valida e normaliza `crm_context` (em `data`). Vazio = desligado."""
    from . import connectors
    from .models import Connection

    cfg = data.get("crm_context")
    if cfg is None:
        return
    if not cfg:
        data["crm_context"] = {}
        return
    conn = db.scalar(select(Connection).where(Connection.workspace_id == workspace_id,
                                              Connection.name == cfg.get("connection")))
    if not conn:
        raise HTTPException(422, "crm_context: conexão não encontrada")
    fields = cfg.get("fields")
    if not isinstance(fields, dict) or not fields or not all(isinstance(k, str) and isinstance(v, str) for k, v in fields.items()):
        raise HTTPException(422, "crm_context: informe 'fields' como {rótulo: caminho}, ex.: {\"Etapa\": \"stage.name\"}")
    try:
        clean = connectors.validate_spec({"method": "GET", "path": cfg.get("path", ""), "query": cfg.get("query"),
                                          "response_fields": fields}, None, require_response_fields=True)
        ttl = int(cfg.get("ttl_seconds", 300))
    except (connectors.ConnectorError, ValueError) as e:
        raise HTTPException(422, f"crm_context: {e}") from e
    if any("args" == s for s, _ in connectors.placeholders([clean["path"], clean["query"]])):
        raise HTTPException(422, "crm_context: use só {contact.*} no caminho (não há argumentos)")
    data["crm_context"] = {"connection": conn.name, "path": clean["path"], "query": clean["query"],
                           "fields": fields, "ttl_seconds": min(max(ttl, 0), 3600)}


def apply_agent(a: Agent, data: dict, request: Request) -> None:
    """Valida e aplica campos. A credencial é só referência `env:NOME`; chave nunca é aceita aqui."""
    from . import humanize
    from .ai.schedule import validate_schedule

    if data.get("credential_ref"):
        if not CRED_REF.match(data["credential_ref"]):
            raise HTTPException(422, "credential_ref deve ser uma referência no formato env:NOME_DA_VARIAVEL (a chave não é guardada aqui)")
    if data.get("base_url"):
        try:
            check_url(data["base_url"], allow_private=request.app.state.settings.allow_private_urls)
        except UrlNotAllowed as e:
            raise HTTPException(422, str(e)) from e
    if data.get("schedule") is not None:
        try:
            data["schedule"] = validate_schedule(data["schedule"])
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    if data.get("humanization") is not None:
        try:  # parcial: mescla com o que o agente já tem e valida os limites
            data["humanization"] = humanize.validate(data["humanization"], a.humanization)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    for k, v in data.items():
        if k in ("humanization", "schedule") and v is None:
            continue
        setattr(a, k, v)


@router.post("/agents", status_code=201)
def create_agent(body: AgentIn, request: Request, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    from . import humanize

    a = Agent(workspace_id=key.workspace_id, humanization=humanize.effective(None), schedule={})
    data = body.model_dump(exclude_unset=True)
    if not data.get("handoff_message"):
        data.pop("handoff_message", None)
    check_flow(db, key.workspace_id, data.get("flow_id"))
    check_crm(db, key.workspace_id, data)
    check_provider(db, key.workspace_id, data)
    apply_agent(a, data, request)
    db.add(a)
    db.flush()
    return agent_view(a)


@router.get("/agents/{agent_id}")
def get_agent(agent_id: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    return agent_view(_own_agent(db, key, agent_id))


@router.patch("/agents/{agent_id}")
def patch_agent(agent_id: str, body: AgentPatch, request: Request, key: ApiKey = Depends(api_key_auth),
                db: Session = Depends(get_db, scope="function")):
    """Ativar/desativar, horário, prompt base, personalidade, ferramentas permitidas, humanização."""
    a = _own_agent(db, key, agent_id)
    data = body.model_dump(exclude_unset=True)
    check_flow(db, key.workspace_id, data.get("flow_id"))
    check_crm(db, key.workspace_id, data)
    check_provider(db, key.workspace_id, data, a)
    apply_agent(a, data, request)
    return agent_view(a)


def _own_agent(db: Session, key: ApiKey, agent_id: str) -> Agent:
    a = db.get(Agent, agent_id)
    if not a or a.workspace_id != key.workspace_id:
        raise HTTPException(404, "Agente não encontrado")
    return a


@router.get("/agents/{agent_id}/runs")
def agent_runs(agent_id: str, limit: int = 30, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    """Trilha de decisões: o que a IA recebeu, que ferramentas pediu, se transferiu, custo."""
    from .models import AgentRun

    _own_agent(db, key, agent_id)
    rows = db.scalars(select(AgentRun).where(AgentRun.agent_id == agent_id, AgentRun.workspace_id == key.workspace_id)
                      .order_by(AgentRun.created_at.desc()).limit(min(max(limit, 1), 100))).all()
    return [{"id": r.id, "conversation_id": r.conversation_id, "status": r.status, "input": r.input_preview,
             "reply": r.reply_preview, "trace": r.trace, "tokens_in": r.input_tokens, "tokens_out": r.output_tokens,
             "cost_usd": r.cost_usd, "error": r.error, "created_at": r.created_at.isoformat()} for r in rows]


@router.post("/inbound", status_code=202)
def inbound(body: InboundIn, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    """Mensagem recebida pelo sistema hospedeiro (canal `external`). A resposta da IA volta pelo
    webhook `message.send`. Idempotente por `message_id`."""
    ch = _own_channel(db, key, body.channel_id)
    if ch.kind != "external":
        raise HTTPException(409, "Este canal não é do tipo external")
    phone = service.normalize_phone(body.phone)
    if not phone:
        raise HTTPException(422, "Telefone inválido")
    ev = {"messageId": body.message_id, "phone": phone, "pushName": body.name, "text": body.text,
          "external_id": body.external_id, "timestamp": body.timestamp}
    msg = service.ingest_message(db, ch, ev)
    return {"accepted": True, "duplicate": msg is None}
