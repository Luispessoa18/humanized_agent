"""Modelo de dados da Fase A (docs/00-arquitetura.md §4)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Workspace(Base):
    """Um cliente da plataforma. Tudo (canais, agentes, conversas, chaves) pertence a um workspace."""

    __tablename__ = "workspaces"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120))
    #: Identificador do cliente no sistema que o criou (ex.: slug do portal). Único quando informado
    #: (conferido na API de administração: o SQLite não deixa acrescentar coluna UNIQUE).
    external_ref: Mapped[str | None] = mapped_column(String(120))
    #: Suspenso: a API recusa as chaves dele (403) e a IA não responde nas conversas dele.
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiKey(Base):
    """Chave de API do hospedeiro. Só o hash SHA-256 é guardado; o valor aparece uma vez."""

    __tablename__ = "api_keys"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    prefix: Mapped[str] = mapped_column(String(16))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Channel(Base):
    """Um número de WhatsApp conectado. O id é também o id da sessão no sidecar."""

    __tablename__ = "channels"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(20), default="baileys")
    status: Mapped[str] = mapped_column(String(20), default="disconnected")
    phone: Mapped[str | None] = mapped_column(String(32))
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


from .humanize import DEFAULT_HUMANIZATION  # noqa: E402,F401  (reexporta: o padrão mora em humanize.py)


class Agent(Base):
    """Agente de IA. A credencial é só uma REFERÊNCIA (`env:NOME`); a chave nunca entra no banco."""

    __tablename__ = "agents"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    provider: Mapped[str] = mapped_column(String(20), default="anthropic")  # anthropic | local | fake
    model: Mapped[str] = mapped_column(String(80), default="claude-sonnet-5-5")
    credential_ref: Mapped[str | None] = mapped_column(String(80))  # env:ANTHROPIC_API_KEY
    base_url: Mapped[str | None] = mapped_column(String(200))  # provedor local (OpenAI-compatível)
    system_prompt: Mapped[str] = mapped_column(Text, default="")  # prompt base
    personality: Mapped[str] = mapped_column(Text, default="")  # tom e jeito de falar
    #: Horário de atendimento. {"enabled": bool, "timezone": str, "days": {"mon": ["08:00","18:00"], ...},
    #: "out_of_hours_message": str}. Fora do horário a IA não responde; manda a mensagem de ausência uma vez.
    schedule: Mapped[dict] = mapped_column(JSON, default=dict)
    handoff_message: Mapped[str] = mapped_column(
        Text, default="Claro! Vou chamar alguém da nossa equipe pra continuar com você por aqui."
    )
    #: Chamar o cliente pelo nome do perfil do WhatsApp. Desligado: só o nome vindo do hospedeiro
    #: (contato com `external_id`); o perfil pode ser apelido.
    use_profile_name: Mapped[bool] = mapped_column(Boolean, default=True)
    temperature: Mapped[float] = mapped_column(Float, default=0.3)
    max_tokens: Mapped[int] = mapped_column(Integer, default=1024)
    allowed_tools: Mapped[list] = mapped_column(JSON, default=list)  # [] = nenhuma; ["*"] = todas
    flow_id: Mapped[str | None] = mapped_column(String(36))  # fluxo que roda antes da IA (opcional)
    #: Leitura do CRM a cada turno: {"connection", "method":"GET", "path", "query", "fields": {rótulo: caminho}, "ttl_seconds"}
    crm_context: Mapped[dict] = mapped_column(JSON, default=dict)
    humanization: Mapped[dict] = mapped_column(JSON, default=lambda: __import__("copy").deepcopy(DEFAULT_HUMANIZATION))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Tool(Base):
    """Ferramenta HTTP registrada pelo sistema hospedeiro. O hospedeiro decide o escopo."""

    __tablename__ = "tools"
    __table_args__ = (UniqueConstraint("workspace_id", "name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text)
    input_schema: Mapped[dict] = mapped_column(JSON)
    url: Mapped[str] = mapped_column(String(500))
    secret: Mapped[str] = mapped_column(String(80))  # assina a chamada ao hospedeiro (HMAC)
    #: host = envelope assinado para o hospedeiro; http = chamada direta a uma Conexão (CRM etc.), sem código.
    kind: Mapped[str] = mapped_column(String(8), default="host")
    #: {"connection": nome, "method", "path", "query", "body", "response_fields", "timeout"}
    http_spec: Mapped[dict | None] = mapped_column(JSON)
    requires_confirmation: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PendingAction(Base):
    """Ação de ferramenta que espera aprovação humana antes de ir ao hospedeiro."""

    __tablename__ = "pending_actions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), index=True)
    tool_name: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    result: Mapped[dict | None] = mapped_column(JSON)
    decided_by: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentRun(Base):
    """Um turno da IA: custo, ferramentas usadas e resultado (auditoria e painel)."""

    __tablename__ = "agent_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), index=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    status: Mapped[str] = mapped_column(String(12))  # ok | handoff | error
    #: Provedor e modelo usados no turno (o agente pode mudar depois; o custo fica com o que rodou).
    provider: Mapped[str | None] = mapped_column(String(20))
    model: Mapped[str | None] = mapped_column(String(80), index=True)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    tool_calls: Mapped[list] = mapped_column(JSON, default=list)
    #: Trilha de decisão: passos do turno (modelo, ferramentas, handoff, travas). Alimenta a tela "Decisões".
    trace: Mapped[list] = mapped_column(JSON, default=list)
    input_preview: Mapped[str | None] = mapped_column(String(400))
    reply_preview: Mapped[str | None] = mapped_column(String(400))
    error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class WebhookEndpoint(Base):
    __tablename__ = "webhook_endpoints"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    url: Mapped[str] = mapped_column(String(500))
    secret: Mapped[str] = mapped_column(String(80))
    events: Mapped[list] = mapped_column(JSON, default=lambda: ["*"])
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Delivery(Base):
    """Entrega de evento a um webhook, com reenvio (fila persistente no banco)."""

    __tablename__ = "deliveries"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    endpoint_id: Mapped[str] = mapped_column(ForeignKey("webhook_endpoints.id"), index=True)
    event: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(10), default="pending", index=True)  # pending|done|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    last_error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Contact(Base):
    """Identidade por chave interna; `external_id` liga ao cadastro do sistema hospedeiro."""

    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("workspace_id", "external_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    external_id: Mapped[str | None] = mapped_column(String(120))
    name: Mapped[str | None] = mapped_column(String(160))
    phone: Mapped[str | None] = mapped_column(String(32), index=True)
    jid: Mapped[str | None] = mapped_column(String(80), index=True)
    #: Dados do CRM enviados (push) ou lidos (pull): tags e campos. São DADOS, nunca instruções.
    tags: Mapped[list] = mapped_column(JSON, default=list)
    attributes: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def display(self) -> str:
        return self.name or self.phone or self.jid or "Sem nome"


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (UniqueConstraint("channel_id", "contact_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    channel_id: Mapped[str] = mapped_column(ForeignKey("channels.id"), index=True)
    contact_id: Mapped[str] = mapped_column(ForeignKey("contacts.id"), index=True)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    last_text: Mapped[str | None] = mapped_column(String(200))
    unread: Mapped[int] = mapped_column(Integer, default=0)
    mode: Mapped[str] = mapped_column(String(6), default="bot")  # bot | human
    #: Estado do fluxo em andamento: {"flow_id", "node", "vars", "waiting"}; None = sem fluxo ativo.
    flow_state: Mapped[dict | None] = mapped_column(JSON)
    #: Conversa de teste do painel: {"sim": true, "real_tools": bool, "ignore_hours": bool}. Vazio = conversa real.
    meta: Mapped[dict | None] = mapped_column(JSON)
    handoff_reason: Mapped[str | None] = mapped_column(String(300))
    bot_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    contact: Mapped[Contact] = relationship(lazy="joined")
    channel: Mapped[Channel] = relationship(lazy="joined")


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id"), index=True)
    direction: Mapped[str] = mapped_column(String(3))  # in | out
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), default="received")
    provider_message_id: Mapped[str | None] = mapped_column(String(160), unique=True)
    sender: Mapped[str | None] = mapped_column(String(60))  # painel | api:<chave> | (futuro) agent
    #: Arquivo da mensagem (app/media.py): {id, kind, mime, filename, size, sha256}. None = só texto.
    media: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class KnowledgeEntry(Base):
    """O que um agente sabe sobre o produto. Só entradas APROVADAS por uma pessoa chegam à IA."""

    __tablename__ = "knowledge_entries"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    answer: Mapped[str] = mapped_column(Text)
    keywords: Mapped[str] = mapped_column(String(300), default="")
    #: Chave do sistema de origem (ex.: id do artigo na sua base). Permite sincronizar sem duplicar.
    ref: Mapped[str | None] = mapped_column(String(120), index=True)
    status: Mapped[str] = mapped_column(String(10), default="draft", index=True)  # draft | approved | archived
    source: Mapped[str] = mapped_column(String(10), default="manual")  # manual | api | import
    created_by: Mapped[str | None] = mapped_column(String(60))
    approved_by: Mapped[str | None] = mapped_column(String(60))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    uses: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Flow(Base):
    """Fluxo em blocos (menu, perguntas, condições, ferramentas, IA, transferência)."""

    __tablename__ = "flows"
    __table_args__ = (UniqueConstraint("workspace_id", "name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    definition: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Connection(Base):
    """Sistema externo (CRM, ERP…) com a chave dele. A credencial fica CIFRADA e nunca volta por API/painel."""

    __tablename__ = "connections"
    __table_args__ = (UniqueConstraint("workspace_id", "name"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    base_url: Mapped[str] = mapped_column(String(300))
    auth_type: Mapped[str] = mapped_column(String(8), default="bearer")  # none | bearer | header | basic | query
    auth_name: Mapped[str | None] = mapped_column(String(60))  # nome do cabeçalho/parâmetro (header|query) ou usuário (basic)
    credential_enc: Mapped[str | None] = mapped_column(Text)  # Fernet
    credential_hint: Mapped[str | None] = mapped_column(String(8))  # últimos 4 caracteres, só para o painel
    credential_ref: Mapped[str | None] = mapped_column(String(80))  # alternativa: env:NOME
    extra_headers: Mapped[dict] = mapped_column(JSON, default=dict)  # cabeçalhos fixos NÃO secretos
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProviderKey(Base):
    """Chave (e, se preciso, endereço) de um provedor de IA, guardada UMA vez por workspace e usada por
    todos os agentes daquele provedor. Cifrada; só escrita (nunca volta por API/painel)."""

    __tablename__ = "provider_keys"
    __table_args__ = (UniqueConstraint("workspace_id", "provider"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(ForeignKey("workspaces.id"), index=True)
    provider: Mapped[str] = mapped_column(String(20))
    credential_enc: Mapped[str | None] = mapped_column(Text)
    credential_hint: Mapped[str | None] = mapped_column(String(8))
    base_url: Mapped[str | None] = mapped_column(String(200))  # ex.: endereço do 9router
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiRequest(Base):
    """Uma chamada à API (/v1 e /admin/v1): quem, o quê, resultado e tempo. Alimenta o painel admin.
    Nunca guarda corpo, cabeçalhos nem a chave — só o prefixo dela."""

    __tablename__ = "api_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[str | None] = mapped_column(String(36), index=True)
    key_prefix: Mapped[str | None] = mapped_column(String(16))
    method: Mapped[str] = mapped_column(String(8))
    route: Mapped[str] = mapped_column(String(200), index=True)  # modelo da rota: /v1/agents/{agent_id}
    status: Mapped[int] = mapped_column(Integer, index=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    ip: Mapped[str | None] = mapped_column(String(45))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ModelPrice(Base):
    """Preço por 1M de tokens definido no painel admin. Vence a tabela embutida em ai/providers.py."""

    __tablename__ = "model_prices"
    model: Mapped[str] = mapped_column(String(80), primary_key=True)
    input_per_mtok: Mapped[float] = mapped_column(Float, default=0.0)
    output_per_mtok: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
