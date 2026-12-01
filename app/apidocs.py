"""Documentação OpenAPI 3.1 completa da API v1: guia, esquemas de resposta, exemplos, curl e webhooks.

Cada operação REAL do app precisa ter uma entrada em CATALOG (um teste confere): rota nova sem documentação
quebra a suíte. O resultado é servido em /openapi.json, /docs (Swagger UI) e /redoc, e exportado em docs/openapi.json.
Todos os exemplos usam dados FICTÍCIOS: nunca coloque aqui chaves, telefones ou endereços reais."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, Field, TypeAdapter

from . import webhooks
from .apidocs_guide import DESCRIPTION

VERSION = "1.0.0"

TAGS = [
    {"name": "Sistema", "description": "Saúde do serviço."},
    {"name": "Canais", "description": "Por onde as mensagens passam: WhatsApp por QR code (`baileys`) ou o seu sistema (`external`)."},
    {"name": "Mensagens e conversas", "description": "Receber mensagens do seu sistema, enviar, ler conversas e trocar entre IA e atendente humano."},
    {"name": "Contatos", "description": "Clientes, ligados ao seu cadastro por `external_id`, com tags e campos vindos do CRM."},
    {"name": "Agentes", "description": "A IA: prompt, personalidade, horário, provedor, ferramentas, fluxo, leitura do CRM e a trilha de decisões."},
    {"name": "Conhecimento", "description": "O que cada agente sabe sobre o produto. Só o que está **aprovado** chega à IA."},
    {"name": "Fluxos", "description": "Roteiros em blocos que rodam antes da IA."},
    {"name": "Simulador", "description": "Conversas de teste por API, com memória entre as mensagens, sem WhatsApp."},
    {"name": "Ferramentas", "description": "Ações que a IA pode pedir ao seu sistema (`host`) ou direto ao CRM (`http`)."},
    {"name": "Conexões", "description": "Sistemas externos (CRM, ERP) e a chave deles, guardada cifrada."},
    {"name": "Chaves de IA", "description": "Chave do provedor de IA (Claude, ChatGPT, Gemini, OpenRouter, 9router, personalizado compatível com OpenAI, local), guardada uma vez por provedor."},
    {"name": "Aprovações", "description": "Ações sensíveis pedidas pela IA que esperam uma pessoa decidir."},
    {"name": "Webhooks", "description": "Cadastro dos endereços que recebem eventos. O formato dos eventos está na seção **Webhooks** ao final."},
]

# ── Esquemas de resposta ─────────────────────────────────────────────────────


class ErrorOut(BaseModel):
    detail: str = Field(description="Mensagem em português", examples=["Chave de API inválida"])


class OkOut(BaseModel):
    ok: bool = True


class ChannelOut(BaseModel):
    id: str
    name: str
    kind: Literal["baileys", "external", "sim"] = Field(description="`sim` é o simulador do painel (não aparece aqui normalmente)")
    status: Literal["disconnected", "connecting", "qr", "connected", "logged_out"]
    phone: str | None = Field(description="Número conectado (E.164), quando `connected`")


class ChannelState(ChannelOut):
    qr: str | None = Field(description="QR code como `data:image/png;base64,…` enquanto `status = qr`")


class ChannelAgentOut(ChannelOut):
    agent_id: str | None


class ContactOut(BaseModel):
    id: str
    external_id: str | None = Field(description="Id do cliente no SEU sistema")
    name: str | None
    phone: str | None
    tags: list[str] = []
    attributes: dict[str, str | int | float | bool] = {}


class MediaMeta(BaseModel):
    id: str = Field(description="Id do arquivo (igual ao id da mensagem): baixe em `GET /v1/media/{id}`")
    kind: Literal["image", "audio", "video", "document"]
    mime: str
    filename: str | None
    size: int = Field(description="Bytes")
    sha256: str


class MediaOut(MediaMeta):
    base64: str = Field(description="Conteúdo do arquivo em base64 (até 16 MB)")


class MessageOut(BaseModel):
    id: str
    direction: Literal["in", "out"] = Field(description="`in` = do cliente · `out` = para o cliente")
    text: str = Field(description="Texto. Com arquivo: a legenda ou um aviso como `[A pessoa enviou uma imagem…]`")
    media: MediaMeta | None = Field(default=None, description="Arquivo da mensagem (comprovante, áudio, PDF)")
    status: Literal["received", "pending", "sent", "delivered", "read", "failed"]
    sender: str | None = Field(description="Quem enviou: `painel`, `api:<prefixo da chave>` ou `agent:<id>`")
    created_at: str


class SentMessage(MessageOut):
    conversation_id: str


class ConversationOut(BaseModel):
    id: str
    channel_id: str
    contact: ContactOut
    last_text: str | None
    last_message_at: str | None
    unread: int


class ModeOut(BaseModel):
    id: str
    mode: Literal["bot", "human"]


class InboundAccepted(BaseModel):
    accepted: bool = True
    duplicate: bool = Field(description="`true` se este `message_id` já tinha sido recebido (nada novo foi processado)")


class AgentSummary(BaseModel):
    id: str
    name: str
    enabled: bool
    provider: str
    model: str
    allowed_tools: list[str]


class AgentOut(BaseModel):
    id: str
    name: str
    enabled: bool
    provider: Literal["anthropic", "openai", "gemini", "openrouter", "9router", "custom", "local", "fake"]
    model: str
    credential_ref: str | None
    base_url: str | None
    system_prompt: str
    personality: str
    handoff_message: str
    use_profile_name: bool = Field(description="`false`: a IA não chama o cliente pelo nome do perfil do WhatsApp (pode ser apelido); usa só o nome do contato vindo do seu sistema (`external_id`)")
    temperature: float
    max_tokens: int
    allowed_tools: list[str] = Field(description="`[]` nenhuma · `[\"*\"]` todas · ou nomes de ferramentas")
    humanization: dict[str, Any] = Field(description="Leitura e digitação como uma pessoa: `wait_seconds`, `typing`, `chars_per_second`, `typing_jitter`, `min_typing_seconds`, `max_typing_seconds`, `max_balloons` e `read_delay` (`enabled`, `idle_after_seconds`, `cold_min/cold_max`, `warm_min/warm_max`)")
    schedule: dict[str, Any] = Field(description="`enabled`, `timezone`, `days` (`mon`…`sun` → `[\"08:00\",\"18:00\"]`), `out_of_hours_message`")
    flow_id: str | None
    crm_context: dict[str, Any] = Field(description="`connection`, `path`, `query`, `fields` (rótulo → caminho), `ttl_seconds`; `{}` = desligado")


class AgentRunOut(BaseModel):
    id: str
    conversation_id: str
    status: Literal["ok", "handoff", "error", "skipped", "discarded", "flow"]
    input: str | None = Field(description="O que o cliente escreveu neste turno")
    reply: str | None
    trace: list[dict[str, Any]] = Field(description="Passos do turno em ordem (`step`: knowledge, crm, flow, model, tool, handoff, guard, schedule)")
    tokens_in: int
    tokens_out: int
    cost_usd: float
    error: str | None
    created_at: str


class KnowledgeOut(BaseModel):
    id: str
    agent_id: str
    ref: str | None = Field(description="Id no seu sistema (para sincronizar sem duplicar)")
    title: str
    answer: str
    keywords: str
    status: Literal["draft", "approved", "archived"]
    source: Literal["manual", "api", "import"]
    uses: int = Field(description="Quantas vezes a IA usou este item")
    approved_by: str | None


class KnowledgeUpsertOut(KnowledgeOut):
    outcome: Literal["created", "updated", "unchanged"]


class KnowledgeHit(KnowledgeOut):
    score: float = Field(description="0 a 1: o quanto a pergunta cobre o item")


class KnowledgeImportOut(BaseModel):
    created: int
    updated: int
    unchanged: int
    status: Literal["draft", "approved"]


class FlowItem(BaseModel):
    id: str
    name: str
    definition: dict[str, Any]


class FlowRef(BaseModel):
    id: str
    name: str


class ToolOut(BaseModel):
    name: str
    description: str
    input_schema: dict[str, Any]
    url: str | None
    kind: Literal["host", "http"]
    http: dict[str, Any] | None
    requires_confirmation: bool
    enabled: bool


class ToolPutOut(ToolOut):
    secret: str | None = Field(default=None, description="Só em `kind=host`, **só na criação**: valida a assinatura das chamadas. Guarde agora.")


class ConnectionOut(BaseModel):
    name: str
    base_url: str
    auth_type: Literal["none", "bearer", "header", "basic", "query"]
    auth_name: str | None
    has_credential: bool
    credential_hint: str | None = Field(description="Últimos 4 caracteres da chave (a chave em si nunca é devolvida)")
    credential_ref: str | None
    extra_headers: dict[str, str]
    enabled: bool


class ConnectionTestOut(BaseModel):
    ok: bool
    status_code: int | None
    message: str


class ProviderKeyOut(BaseModel):
    provider: Literal["anthropic", "openai", "gemini", "openrouter", "9router", "custom", "local"]
    has_key: bool
    credential_hint: str | None
    base_url: str | None


class WebhookOut(BaseModel):
    id: str
    url: str
    events: list[str]
    enabled: bool


class WebhookCreated(BaseModel):
    id: str
    url: str
    events: list[str]
    secret: str | None = Field(default=None, description="Valida a assinatura `X-WA-Signature`. **Só aparece agora**: guarde. Não vem se você mandou o seu `secret`.")


class PendingOut(BaseModel):
    id: str
    tool: str
    arguments: dict[str, Any]
    status: Literal["pending", "done", "failed", "rejected"]
    conversation_id: str
    result: dict[str, Any] | None
    created_at: str


# ── Eventos de webhook (WA-agent → seu sistema) ──────────────────────────────


class ContactRef(BaseModel):
    id: str
    external_id: str | None
    name: str | None
    phone: str | None
    tags: list[str] = []


class _Envelope(BaseModel):
    id: str = Field(description="Id da entrega (igual a `X-WA-Delivery`): use para ignorar duplicados")
    created_at: str
    workspace_id: str


class MessageReceivedData(BaseModel):
    conversation_id: str
    channel_id: str
    message_id: str
    mode: Literal["bot", "human"]
    text: str
    media: MediaMeta | None = Field(default=None, description="Arquivo recebido: baixe em `GET /v1/media/{id}`")
    contact: ContactRef


class MessageSendData(BaseModel):
    conversation_id: str
    channel_id: str
    message_id: str
    text: str = Field(description="O que **você** deve enviar ao cliente (canal `external`)")
    media: MediaMeta | None = Field(default=None, description="Arquivo a enviar (baixe em `GET /v1/media/{id}`)")
    sender: str
    contact: ContactRef


class HandoffData(BaseModel):
    conversation_id: str
    channel_id: str
    contact: ContactRef
    reason: str


class PendingCreatedData(BaseModel):
    id: str
    tool: str
    conversation_id: str
    contact: ContactRef


class PendingDecidedData(BaseModel):
    id: str
    tool: str
    status: Literal["done", "failed", "rejected"]
    conversation_id: str
    result: dict[str, Any] | None


class ChannelStatusData(BaseModel):
    channel_id: str
    status: str
    phone: str | None


class EventMessageReceived(_Envelope):
    event: Literal["message.received"]
    data: MessageReceivedData


class EventMessageSend(_Envelope):
    event: Literal["message.send"]
    data: MessageSendData


class EventHandoff(_Envelope):
    event: Literal["conversation.handoff"]
    data: HandoffData


class EventPendingCreated(_Envelope):
    event: Literal["pending_action.created"]
    data: PendingCreatedData


class EventPendingDecided(_Envelope):
    event: Literal["pending_action.decided"]
    data: PendingDecidedData


class EventChannelStatus(_Envelope):
    event: Literal["channel.status"]
    data: ChannelStatusData


class ToolActor(BaseModel):
    workspace_id: str
    id: str = Field(description="Id interno do contato (o modelo não escolhe isto)")
    external_id: str | None
    name: str | None
    phone: str | None
    tags: list[str] = []


class ToolCallBody(BaseModel):
    tool: str
    arguments: dict[str, Any] = Field(description="Já validados pelo `input_schema` da ferramenta")
    conversation_id: str
    channel_id: str
    actor: ToolActor
    simulation: bool | None = Field(default=None, description="`true` em testes do simulador com ferramentas reais: **não execute escritas**")


class SimContact(BaseModel):
    external_id: str | None
    name: str | None
    phone: str | None


class SimOut(BaseModel):
    conversation_id: str
    agent_id: str
    real_tools: bool
    contact: SimContact


class SimToolCall(BaseModel):
    tool: str
    status: str


class SimTurnOut(BaseModel):
    conversation_id: str
    mode: str = Field(description="`bot` ou `human` (depois de transferir, o agente não responde mais nesta simulação)")
    handoff_reason: str | None
    replies: list[str] = Field(description="Mensagens que o agente enviou neste turno (balões), em ordem")
    tool_calls: list[SimToolCall]
    status: str | None = Field(description="Resultado do turno (`ok`, `flow`, `handoff`, `error`…) ou null se a IA não rodou")


class ToolDeliver(BaseModel):
    text: str = Field(max_length=1000, description="Enviado ao cliente como está (ex.: \"Envie seus documentos por este link: https://…\")")
    redacted: str | None = Field(default=None, max_length=300, description="O que fica no histórico e na IA no lugar do texto")


class ToolCallResponse(BaseModel):
    status: str = Field(description="`ok` (padrão) ou outro texto de estado; o modelo lê isto")
    data: Any | None = Field(default=None, description="O que a IA pode usar. Devolva só o necessário.")
    message: str | None = None
    deliver: ToolDeliver | None = Field(default=None, description="Opcional: texto que o WA-agent envia ao cliente direto no chat, "
                                        "sem passar pelo modelo (ex.: link com token). O histórico e a IA veem só `redacted`.")


# ── Exemplos (todos fictícios) ───────────────────────────────────────────────

CH = {"id": "7a1c0f7e-3a55-4d4a-9a53-2d0f7b5e9c11", "name": "Portal", "kind": "external", "status": "connected", "phone": None}
CT = {"id": "b29a8368-d547-4292-b0ea-a0e41a323f1f", "external_id": "lead-42", "name": "Maria Souza",
      "phone": "+5511988887777", "tags": ["vip", "b2b"], "attributes": {"Plano": "Enterprise", "Limite": 5000}}
MSG = {"id": "fb8a6d5d-1633-44bb-9776-41157386230a", "direction": "out", "text": "Seu pedido 123 já foi enviado!", "status": "sent",
       "sender": "agent:42236fe1-9e3d-41aa-aa0f-5d6076a12b16", "created_at": "2026-11-17T13:53:59+00:00"}
AGENT = {"id": "42236fe1-9e3d-41aa-aa0f-5d6076a12b16", "name": "Ana", "enabled": True, "provider": "openrouter",
         "model": "openai/gpt-4o-mini", "credential_ref": None, "base_url": None,
         "system_prompt": "Você é a Ana, atendente da Loja X. Responda curto e simpático.", "personality": "calorosa e objetiva",
         "handoff_message": "Claro! Vou chamar alguém da nossa equipe pra continuar com você por aqui.", "use_profile_name": True,
         "temperature": 0.3,
         "max_tokens": 1024, "allowed_tools": ["*"],
         "humanization": {"wait_seconds": 4, "typing": True, "chars_per_second": 4, "typing_jitter": 0.3, "min_typing_seconds": 1.5,
                          "max_typing_seconds": 25, "max_balloons": 3,
                          "read_delay": {"enabled": True, "idle_after_seconds": 300, "cold_min": 30, "cold_max": 90, "warm_min": 2, "warm_max": 6}},
         "schedule": {"enabled": True, "timezone": "America/Sao_Paulo", "days": {"mon": ["08:00", "18:00"], "tue": ["08:00", "18:00"]},
                      "out_of_hours_message": "Estamos fora do horário. Voltamos amanhã às 8h!"},
         "flow_id": None,
         "crm_context": {"connection": "crm", "path": "/contacts/{contact.external_id}",
                         "fields": {"Etapa": "stage.name", "Tags": "tags.*.name"}, "ttl_seconds": 300}}
KB = {"id": "0c4e7b52-83d1-4f3c-8a53-6f1a1b1f2e90", "agent_id": AGENT["id"], "ref": "art-101", "title": "Prazo de saque",
      "answer": "O saque é liberado em até 1 dia útil.", "keywords": "retirada sacar", "status": "approved", "source": "api",
      "uses": 12, "approved_by": "api:wak_Ab12Cd"}
TOOL_SCHEMA = {"type": "object", "properties": {"order": {"type": "string", "description": "Número do pedido"}},
               "required": ["order"], "additionalProperties": False}
FLOW_DEF = {"name": "Triagem", "trigger": {"on": "first_message"}, "start": "menu", "nodes": {
    "menu": {"type": "menu", "text": "Olá, {{contact.first_name}}! Como posso ajudar?",
             "options": [{"label": "Dúvidas", "next": "ia"}, {"label": "Falar com uma pessoa", "next": "pessoa"}]},
    "ia": {"type": "ai", "instructions": "Responda dúvidas com base no conhecimento aprovado."},
    "pessoa": {"type": "handoff", "message": "Já chamo alguém da equipe.", "reason": "Cliente pediu uma pessoa"}}}
PENDING = {"id": "9d1f3a52-5a1e-4a2e-8f0b-0a8f9b6c3d11", "tool": "mudar_etapa", "arguments": {"stage": "negociacao"}, "status": "pending",
           "conversation_id": "5b0c9e7a-0f0e-4c63-9a41-0d3f1e2a7c55", "result": None, "created_at": "2026-11-17T14:02:11+00:00"}
RUN = {"id": "c8d3b1a4-7e8f-4d2a-b6a1-5c0e2f9a1d33", "conversation_id": PENDING["conversation_id"], "status": "ok",
       "input": "Quanto tempo demora a entrega?", "reply": "Entregamos em até 3 dias úteis para capitais.",
       "trace": [{"step": "crm", "note": "consultado", "fields": ["Etapa", "Tags"]},
                 {"step": "knowledge", "query": "Quanto tempo demora a entrega?", "hits": [{"id": KB["id"], "title": "Prazo de entrega", "score": 0.5}]},
                 {"step": "model", "stop_reason": "end_turn", "tokens_in": 1701, "tokens_out": 24, "text": "Entregamos em até 3 dias úteis…", "tools_requested": []}],
       "tokens_in": 1701, "tokens_out": 24, "cost_usd": 0.0, "error": None, "created_at": "2026-11-17T14:01:02+00:00"}
CONN = {"name": "crm", "base_url": "https://api.seucrm.example/v1", "auth_type": "bearer", "auth_name": None, "has_credential": True,
        "credential_hint": "f6a2", "credential_ref": None, "extra_headers": {"X-Tenant": "acme"}, "enabled": True}
PKEY = {"provider": "9router", "has_key": True, "credential_hint": "x9a3", "base_url": "http://router.example.com:20128/v1"}
HOOK = {"id": "3f6b1b8e-0b1f-4f3a-9d0c-1f7a6f6e2a77", "url": "https://seu-sistema.example/hooks/wa", "events": ["message.send", "conversation.handoff"], "enabled": True}
_ENV = {"id": "04440b48-6091-4180-9248-049ddfc57f74", "created_at": "2026-11-17T13:53:59+00:00", "workspace_id": "6b31c0f6-12e0-4856-9862-acb7da0830ff"}
_CONTACT_REF = {"id": CT["id"], "external_id": "lead-42", "name": "Maria Souza", "phone": "+5511988887777", "tags": ["vip"]}


# ── Catálogo das operações ───────────────────────────────────────────────────

PARAMS = {
    "agent_id": "Id do agente (UUID)", "channel_id": "Id do canal (UUID)", "conversation_id": "Id da conversa (UUID)", "message_id": "Id da mensagem com arquivo (UUID)",
    "entry_id": "Id do item de conhecimento (UUID)", "pa_id": "Id da ação pendente (UUID)", "webhook_id": "Id do webhook (UUID)",
    "name": "Nome (minúsculas, números, `_` e `-`)", "ref": "Id do item no SEU sistema (letras, números e `_ . : / # -`, até 120)",
    "provider": "`anthropic`, `openai`, `gemini`, `openrouter`, `9router`, `custom` ou `local`", "limit": "Máximo de itens (1 a 200)",
    "status": "Filtra por estado",
}

CATALOG: dict[tuple[str, str], dict[str, Any]] = {}


def op(method: str, path: str, id_: str, tag: str, summary: str, desc: str, *, ok: Any = None, ex: Any = None,
       status: int = 200, req: Any = None, errors: dict[int, str] | None = None, public: bool = False) -> None:
    CATALOG[(method, path)] = {"id": id_, "tag": tag, "summary": summary, "desc": desc.strip(), "ok": ok, "ex": ex,
                               "status": status, "req": req, "errors": errors or {}, "public": public}


op("GET", "/health", "health", "Sistema", "Saúde do serviço", "Responde `{\"ok\": true}` quando o servidor está de pé. Não exige chave.",
   ok=OkOut, ex={"ok": True}, public=True)

# Canais
op("GET", "/v1/channels", "channels_list", "Canais", "Lista os canais", "Todos os canais do workspace (QR code e externos).",
   ok=list[ChannelOut], ex=[CH])
op("POST", "/v1/channels", "channels_create", "Canais", "Cria um canal",
   "Use `kind: \"external\"` quando o **seu sistema** já tem a conexão com o WhatsApp (API oficial): ele nasce `connected` e você usa "
   "`POST /v1/inbound` + webhook `message.send`. Use `kind: \"baileys\"` para conectar um número por **QR code** "
   "(depois chame `POST /v1/channels/{id}/start`).", ok=ChannelOut, ex=CH, status=201, req={"name": "Portal", "kind": "external"})
op("GET", "/v1/channels/{channel_id}", "channels_get", "Canais", "Vê um canal (e o QR code)",
   "Para canal `baileys`, consulta o sidecar e devolve o `status` atual e, enquanto `status = qr`, o QR code como imagem (data URL). "
   "Canais `external` não usam sidecar: devolvem `qr: null`.", ok=ChannelState, ex={**CH, "qr": None})
op("POST", "/v1/channels/{channel_id}/start", "channels_start", "Canais", "Inicia a sessão do WhatsApp (QR code)",
   "Só para `baileys`. Devolve o QR code para ler em *WhatsApp → Aparelhos conectados*. Consulte `GET /v1/channels/{id}` até `connected`.",
   ok=ChannelState, ex={**CH, "kind": "baileys", "status": "qr", "qr": "data:image/png;base64,iVBORw0KGgo…"},
   errors={409: "Canal externo não usa QR code", 502: "O sidecar do WhatsApp não respondeu"})
op("POST", "/v1/channels/{channel_id}/logout", "channels_logout", "Canais", "Desconecta o número do WhatsApp",
   "Só para `baileys`. Sai do WhatsApp e limpa o número do canal; para conectar outro número, chame `POST /v1/channels/{id}/start` e leia o novo QR.",
   ok=ChannelState, ex={**CH, "kind": "baileys", "status": "logged_out", "phone": None, "qr": None},
   errors={409: "Só canais de WhatsApp (QR code) se desconectam", 502: "O sidecar do WhatsApp não respondeu"})
op("POST", "/v1/channels/{channel_id}/agent", "channels_set_agent", "Canais", "Liga um agente ao canal",
   "As mensagens deste canal passam a ser atendidas pelo agente. `agent_id: null` desliga a IA do canal.",
   ok=ChannelAgentOut, ex={**CH, "agent_id": AGENT["id"]}, req={"agent_id": AGENT["id"]})

# Contatos, mensagens e conversas
op("POST", "/v1/contacts", "contacts_upsert", "Contatos", "Cria ou atualiza um contato (push do CRM)",
   "Identifica o contato por `external_id` ou, na falta, por `phone`. Use para **empurrar do CRM** o que o agente deve saber: "
   "`tags` (**substitui** a lista) e `attributes` (**mescla**; `null` remove o campo). Esses dados entram na conversa como "
   "**dados**, não como instruções, e viram variáveis nos fluxos (`{{tags}}`).\n\nLimites: 30 tags (40 caracteres), 30 campos (valor até 200).",
   ok=ContactOut, ex=CT, req={"external_id": "lead-42", "phone": "+55 11 98888-7777", "name": "Maria Souza", "tags": ["vip", "b2b"],
                              "attributes": {"Plano": "Enterprise", "Limite": 5000, "Antigo": None}},
   errors={422: "Informe `external_id` ou `phone`; nome de campo/valor inválido"})
op("POST", "/v1/inbound", "inbound", "Mensagens e conversas", "Entrega ao agente uma mensagem recebida (canal externo)",
   "O **seu sistema** recebeu uma mensagem do cliente e a repassa aqui. É **idempotente por `message_id`**. "
   "O agente responde de forma assíncrona (junta mensagens seguidas, pensa, usa ferramentas) e a resposta chega no webhook "
   "**`message.send`**: é você quem envia ao cliente. Use `external_id` para ligar ao seu cadastro.",
   ok=InboundAccepted, ex={"accepted": True, "duplicate": False}, status=202,
   req={"channel_id": CH["id"], "message_id": "wamid.HBgM123", "phone": "+5511988887777", "text": "Oi, quero saber do meu pedido",
        "name": "Maria", "external_id": "lead-42"},
   errors={409: "O canal não é do tipo `external`"})
op("POST", "/v1/messages", "messages_send", "Mensagens e conversas", "Envia uma mensagem ativa",
   "Envia um texto ou um **arquivo** (`media`: imagem, PDF, áudio; até 16 MB em base64) a um telefone pelo canal. Com arquivo, "
   "`text` vira a legenda. `media.ptt: true` manda o áudio como **mensagem de voz** (webm é convertido para ogg/opus). "
   "Cria o contato/conversa se não existirem. Só para canal `baileys` conectado.",
   ok=SentMessage, ex={**MSG, "conversation_id": PENDING["conversation_id"], "sender": "api:wak_Ab12Cd"}, status=201,
   req={"channel_id": CH["id"], "to": "+5511988887777", "text": "Olá! Seu pedido saiu para entrega."},
   errors={409: "O canal não está conectado / falha ao enviar", 422: "Sem texto nem arquivo / arquivo inválido"})
op("GET", "/v1/media/{message_id}", "media_get", "Mensagens e conversas", "Baixa o arquivo de uma mensagem",
   "Comprovantes, áudios e PDFs que o cliente mandou (ou que foram enviados) ficam guardados no WA-agent. A mensagem e o webhook "
   "`message.received` trazem `media` com os metadados; aqui vem o conteúdo em base64, com o `sha256` para conferir.",
   ok=MediaOut, ex={"id": MSG["id"], "kind": "image", "mime": "image/jpeg", "filename": None, "size": 48213,
                    "sha256": "9f2b5c0e" * 8, "base64": "/9j/4AAQSkZJRgABAQ…"},
   errors={404: "Mensagem sem arquivo ou de outro workspace"})
op("GET", "/v1/conversations", "conversations_list", "Mensagens e conversas", "Lista as conversas",
   "Mais recentes primeiro. Não inclui conversas de teste do simulador.",
   ok=list[ConversationOut], ex=[{"id": PENDING["conversation_id"], "channel_id": CH["id"], "contact": CT,
                                  "last_text": "Seu pedido 123 já foi enviado!", "last_message_at": "2026-11-17T13:53:59+00:00", "unread": 0}])
op("GET", "/v1/conversations/{conversation_id}/messages", "conversations_messages", "Mensagens e conversas", "Lê as mensagens de uma conversa",
   "Todas as mensagens da conversa, da mais antiga para a mais nova (até `limit`, padrão 100, máximo 500). `direction: in` é do cliente, `out` é para o cliente; "
   "`sender` diz quem respondeu: `agent:<id>` (a IA), `painel` (uma pessoa no painel) ou `api:<chave>`.", ok=list[MessageOut], ex=[{**MSG, "direction": "in", "text": "Cadê meu pedido 123?", "status": "received", "sender": None}, MSG])
op("PUT", "/v1/conversations/{conversation_id}/mode", "conversations_mode", "Mensagens e conversas", "Assume a conversa ou devolve à IA",
   "`human`: uma pessoa assumiu e a IA para de responder. `bot`: devolve à IA, que responde o que ficou sem resposta.",
   ok=ModeOut, ex={"id": PENDING["conversation_id"], "mode": "human"}, req={"mode": "human"})

# Agentes
op("GET", "/v1/agents", "agents_list", "Agentes", "Lista os agentes", "Resumo de cada agente do workspace (id, nome, se está ativo, provedor, modelo e ferramentas permitidas). Para a configuração completa use `GET /v1/agents/{agent_id}`.", ok=list[AgentSummary],
   ex=[{k: AGENT[k] for k in ("id", "name", "enabled", "provider", "model", "allowed_tools")}])
op("POST", "/v1/agents", "agents_create", "Agentes", "Cria um agente",
   "Defina a persona (`system_prompt`, `personality`), o provedor/modelo e, se quiser, horário, humanização, ferramentas, fluxo e leitura do CRM. "
   "A chave do provedor vem de **Chaves de IA** (`PUT /v1/provider-keys/{provider}`), não daqui.\n\n"
   "**Horário** (`schedule`): fora dele a IA não responde e envia a mensagem de ausência uma vez.\n"
   "**Humanização** (já vem com o padrão abaixo; o `PATCH` aceita só o que você quiser mudar):\n"
   "- *Leitura*: o agente \"lê\" antes de responder e marca a mensagem como lida. Se a conversa estava **parada** há mais de `idle_after_seconds` "
   "(padrão 300), ele demora de `cold_min` a `cold_max` s (padrão **30 a 90 s**, sorteado); com o **chat aberto** demora só de `warm_min` a "
   "`warm_max` s (padrão **2 a 6 s**).\n"
   "- *Digitação*: mostra \"digitando…\" pelo tempo que uma pessoa levaria para escrever a resposta (`chars_per_second`, padrão **4**, com variação de "
   "±`typing_jitter`, padrão 30%, entre `min_typing_seconds` e `max_typing_seconds`). O tempo que o modelo já levou pensando é descontado.\n"
   "- `wait_seconds` (0–60) junta mensagens seguidas; `max_balloons` (1–6) divide respostas longas. Em canal `external` o atraso vale, mas não há "
   "\"digitando…\" (quem envia é o seu sistema).\n"
   "**CRM** (`crm_context`): a cada atendimento o WA-agent faz `GET` na conexão e lê **só** os campos listados em `fields` "
   "(`stage.name`, `tags.*.name`, `custom.plan`…).", ok=AgentOut, ex=AGENT, status=201,
   req={"name": "Ana", "provider": "openrouter", "model": "openai/gpt-4o-mini",
        "system_prompt": "Você é a Ana, atendente da Loja X. Responda curto e simpático.", "personality": "calorosa e objetiva",
        "allowed_tools": ["*"], "humanization": {"wait_seconds": 4, "max_balloons": 3},
        "schedule": {"enabled": True, "timezone": "America/Sao_Paulo", "days": {"mon": ["08:00", "18:00"]}},
        "crm_context": {"connection": "crm", "path": "/contacts/{contact.external_id}",
                        "fields": {"Etapa": "stage.name", "Tags": "tags.*.name"}, "ttl_seconds": 300}},
   errors={422: "Dados inválidos (horário, humanização, conexão/fluxo inexistente, 9router sem endereço, `credential_ref` que não seja `env:NOME`)"})
op("GET", "/v1/agents/{agent_id}", "agents_get", "Agentes", "Vê um agente", "Configuração completa: prompt, personalidade, horário, humanização, provedor/modelo, ferramentas permitidas, fluxo e leitura do CRM. A chave do provedor nunca aparece aqui.", ok=AgentOut, ex=AGENT)
op("PATCH", "/v1/agents/{agent_id}", "agents_update", "Agentes", "Ajusta um agente (ativar, desativar, horário, prompt…)",
   "Só os campos enviados mudam. `enabled: false` **desativa** a IA nesse agente (as conversas ficam sem resposta automática). "
   "`crm_context: {}` desliga a leitura do CRM; `flow_id: null` tira o fluxo.", ok=AgentOut, ex={**AGENT, "enabled": False},
   req={"enabled": False, "personality": "mais formal", "schedule": {"enabled": True, "days": {"mon": ["09:00", "17:00"]}}},
   errors={422: "Dados inválidos"})
op("GET", "/v1/agents/{agent_id}/runs", "agents_runs", "Agentes", "Trilha de decisões do agente",
   "Cada turno da IA: o que o cliente escreveu, o que foi consultado (CRM, conhecimento), o que o modelo pediu, ferramentas, "
   "transferência, travas de segurança, tokens e custo. É a base da tela **Decisões** do painel.",
   ok=list[AgentRunOut], ex=[RUN])

# Conhecimento
op("GET", "/v1/agents/{agent_id}/knowledge", "knowledge_list", "Conhecimento", "Lista o conhecimento do agente",
   "Filtre por `status` (`draft`, `approved`, `archived`) ou por `ref`.", ok=list[KnowledgeOut], ex=[KB])
op("POST", "/v1/agents/{agent_id}/knowledge", "knowledge_create", "Conhecimento", "Ensina algo ao agente",
   "Entra como **rascunho** (a IA ainda não usa). Envie `approve: true` para entrar já **aprovado**. "
   "Com `ref` (id no seu sistema) você poderá atualizar depois sem duplicar; `ref` repetido responde 409 (use o `PUT` por `ref`).",
   ok=KnowledgeOut, ex=KB, status=201,
   req={"title": "Prazo de saque", "answer": "O saque é liberado em até 1 dia útil.", "keywords": "retirada sacar", "ref": "art-101", "approve": True},
   errors={409: "Já existe item com este `ref`"})
op("PUT", "/v1/agents/{agent_id}/knowledge/{ref}", "knowledge_upsert", "Conhecimento", "Cria ou atualiza pelo `ref` (sincronização)",
   "Ideal para espelhar uma base de artigos: repetir a chamada é seguro. `outcome` diz o que aconteceu. "
   "**Mudou o conteúdo → volta a rascunho**, a menos que envie `approve: true`.", ok=KnowledgeUpsertOut, ex={**KB, "outcome": "updated"},
   req={"title": "Prazo de saque", "answer": "O saque é liberado em até 1 dia útil.", "keywords": "retirada sacar", "approve": True},
   errors={422: "`ref` inválido"})
op("POST", "/v1/agents/{agent_id}/knowledge/import", "knowledge_import", "Conhecimento", "Importa vários itens de uma vez",
   "Até 200 por chamada. Itens com `ref` são atualizados (sem duplicar); sem `ref`, sempre criam. `approve: true` aprova tudo.",
   ok=KnowledgeImportOut, ex={"created": 2, "updated": 1, "unchanged": 7, "status": "approved"}, status=201,
   req={"approve": True, "entries": [{"ref": "art-1", "title": "Taxa do PIX", "answer": "A taxa do PIX é 0,99%."},
                                     {"ref": "art-2", "title": "Prazo de saque", "answer": "Até 1 dia útil.", "keywords": "retirada"}]})
op("POST", "/v1/agents/{agent_id}/knowledge/search", "knowledge_search", "Conhecimento", "Testa o que o agente sabe",
   "Simula a busca da IA: devolve só itens **aprovados**, com a pontuação. Use para conferir se uma pergunta de cliente seria coberta.",
   ok=list[KnowledgeHit], ex=[{**KB, "score": 0.83}], req={"query": "Qual o prazo para sacar?"})
op("PATCH", "/v1/knowledge/{entry_id}", "knowledge_update", "Conhecimento", "Edita um item",
   "Editar um item **aprovado** o devolve a rascunho (precisa aprovar de novo).", ok=KnowledgeOut, ex={**KB, "status": "draft", "approved_by": None},
   req={"answer": "O saque é liberado em até 2 dias úteis."})
op("POST", "/v1/knowledge/{entry_id}/approve", "knowledge_approve", "Conhecimento", "Aprova um item", "Marca o item como **aprovado**: a partir de agora a IA pode usar este conteúdo nas respostas. Registra quem aprovou (`approved_by`). Aprovar um item já aprovado não muda nada.",
   ok=KnowledgeOut, ex=KB)
op("POST", "/v1/knowledge/{entry_id}/archive", "knowledge_archive", "Conhecimento", "Arquiva um item",
   "A IA para de usar, mas o item fica guardado.", ok=KnowledgeOut, ex={**KB, "status": "archived"})
op("DELETE", "/v1/knowledge/{entry_id}", "knowledge_delete", "Conhecimento", "Apaga um item de vez",
   "Irreversível. Para só parar de usar, prefira arquivar.", status=204)

# Fluxos
op("GET", "/v1/flows", "flows_list", "Fluxos", "Lista os fluxos", "Todos os fluxos do workspace, com a definição completa (blocos, gatilho e bloco inicial). Veja `PUT /v1/flows/{name}` para o formato.", ok=list[FlowItem],
   ex=[{"id": "d6f3a52b-1f8c-4a53-bb0e-1a0a64f1b7d2", "name": "Triagem", "definition": FLOW_DEF}])
op("PUT", "/v1/flows/{name}", "flows_put", "Fluxos", "Cria ou atualiza um fluxo",
   "Roteiro em blocos que roda **antes** da IA. Tipos: `message`, `question` (guarda em `var`), `menu`, `condition`, `tool`, `ai`, "
   "`handoff`, `end`. Textos aceitam `{{contact.first_name}}`, variáveis do fluxo e do CRM (`{{tags}}`, `{{crm_etapa}}`). "
   "Gatilho: `first_message` ou `keyword`. É validado (blocos inexistentes, tipos, expressões) antes de salvar. "
   "Ligue o fluxo a um agente com `flow_id`.", ok=FlowRef, ex={"id": "d6f3a52b-1f8c-4a53-bb0e-1a0a64f1b7d2", "name": "Triagem"},
   req={"definition": FLOW_DEF}, errors={422: "Fluxo inválido (a mensagem diz o bloco e o problema)"})
op("DELETE", "/v1/flows/{name}", "flows_delete", "Fluxos", "Apaga um fluxo", "Apaga o fluxo. Os agentes que o usavam ficam sem fluxo (`flow_id: null`) e passam a ser atendidos direto pela IA. Conversas no meio do fluxo seguem com a IA.", status=204)

# Ferramentas
op("GET", "/v1/tools", "tools_list", "Ferramentas", "Lista as ferramentas", "Todas as ferramentas do workspace, dos dois tipos: `host` (chama a sua URL) e `http` (chama o seu CRM por uma conexão). O `secret` das ferramentas `host` não é devolvido aqui.", ok=list[ToolOut],
   ex=[{"name": "consultar_pedido", "description": "Consulta o status de um pedido", "input_schema": TOOL_SCHEMA,
        "url": "https://seu-sistema.example/tools/pedido", "kind": "host", "http": None, "requires_confirmation": False, "enabled": True}])
op("PUT", "/v1/tools/{name}", "tools_put", "Ferramentas", "Registra ou atualiza uma ferramenta",
   "**`kind: \"host\"`** (padrão): quando a IA pede, o WA-agent faz `POST` na sua `url`, assinado (veja *Webhooks → tool_call*). "
   "O `secret` aparece **só na criação**. Ou mande o seu (`secret`, ≥ 32 caracteres, só escrita): ele substitui o atual e não é devolvido.\n\n"
   "**`kind: \"http\"`**: chamada direta ao seu CRM, **sem código**, por uma **Conexão**: `{\"connection\", \"method\", \"path\", \"query\", \"body\", "
   "\"response_fields\"}`. No caminho/corpo use `{args.campo}` (declarado no `input_schema`), `{contact.external_id}`, "
   "`{contact.phone}`, `{contact.phone_digits}`, `{contact.name}`, `{contact.id}`, `{conversation.id}`. Um valor único como `\"{args.score}\"` "
   "mantém o tipo (número, booleano). `response_fields` limita **o que o modelo lê** (liste sempre, para não vazar dado pessoal).\n\n"
   "**Aprovação**: se `requires_confirmation` não for enviado, ferramentas `http` que **escrevem** (`POST/PUT/PATCH/DELETE`) pedem aprovação humana; "
   "`false` dispensa explicitamente. Argumentos fora do `input_schema` são recusados antes de qualquer chamada.",
   ok=ToolPutOut, ex={"name": "mudar_etapa", "description": "Move o lead para outra etapa do funil", "input_schema": {
       "type": "object", "properties": {"stage": {"type": "string", "enum": ["novo", "negociacao", "fechado"]}}, "required": ["stage"], "additionalProperties": False},
       "url": "https://api.seucrm.example/v1", "kind": "http", "http": {"connection": "crm", "method": "POST", "path": "/leads/{contact.external_id}/stage",
                                                                       "body": {"stage": "{args.stage}"}, "response_fields": {"etapa": "stage"}},
       "requires_confirmation": True, "enabled": True},
   req={"kind": "http", "description": "Move o lead para outra etapa do funil",
        "input_schema": {"type": "object", "properties": {"stage": {"type": "string", "enum": ["novo", "negociacao", "fechado"]}},
                         "required": ["stage"], "additionalProperties": False},
        "http": {"connection": "crm", "method": "POST", "path": "/leads/{contact.external_id}/stage", "body": {"stage": "{args.stage}"},
                 "response_fields": {"etapa": "stage"}}},
   errors={422: "Nome/`input_schema` inválido, conexão inexistente, `{args.x}` não declarado, caminho com `..` ou `//`, URL não permitida"})
op("DELETE", "/v1/tools/{name}", "tools_delete", "Ferramentas", "Apaga uma ferramenta", "Remove a ferramenta. A IA deixa de poder pedi-la imediatamente; fluxos que a usam em um bloco `tool` passam a receber erro nesse bloco.", status=204)

# Conexões
op("GET", "/v1/connections", "connections_list", "Conexões", "Lista as conexões", "A chave **nunca** é devolvida: só `has_credential` e os 4 últimos caracteres.",
   ok=list[ConnectionOut], ex=[CONN])
op("PUT", "/v1/connections/{name}", "connections_put", "Conexões", "Cadastra ou atualiza uma conexão",
   "Cadastre o sistema externo **uma vez**: endereço e como a chave é enviada (`auth_type`: `bearer`, `header` + `auth_name` ex. `X-API-Key`, "
   "`query` + `auth_name`, `basic` + usuário em `auth_name`, `none`). A `credential` fica **cifrada**, é só de escrita e nunca volta. "
   "Atualizar **sem** `credential` mantém a existente; `clear_credential: true` apaga. Alternativa sem guardar nada: `credential_ref: \"env:CRM_TOKEN\"`. "
   "`extra_headers` são cabeçalhos fixos **não secretos** (nunca `Authorization`). O destino das chamadas é sempre este `base_url`.",
   ok=ConnectionOut, ex=CONN,
   req={"base_url": "https://api.seucrm.example/v1", "auth_type": "bearer", "credential": "crm_live_xxxxxxxxxxxxxxxxxxxxf6a2",
        "extra_headers": {"X-Tenant": "acme"}},
   errors={422: "URL com `?`/`#` ou não permitida, falta `auth_name`, cabeçalho proibido, credencial ausente"})
op("DELETE", "/v1/connections/{name}", "connections_delete", "Conexões", "Apaga uma conexão", "Recusa (409) se ferramentas ou agentes ainda a usam.",
   status=204, errors={409: "Em uso por: ferramenta X, agente Y"})
op("POST", "/v1/connections/{name}/test", "connections_test", "Conexões", "Testa a conexão",
   "Faz um `GET` no `path` e devolve **só** o código HTTP (nunca o corpo da resposta). `401/403` indicam chave errada.",
   ok=ConnectionTestOut, ex={"ok": True, "status_code": 200, "message": ""}, req={"path": "/me"})

# Simulador
op("POST", "/v1/agents/{agent_id}/simulations", "simulations_start", "Simulador", "Abre uma conversa de teste",
   "Conversa no canal de **simulação**: mesmo motor das conversas reais, sem WhatsApp, sem webhooks e sem esperas. Use um contato "
   "já sincronizado (`external_id` ou `phone`) ou nenhum (número desconhecido). Com `real_tools`, as ferramentas `host` são chamadas "
   "de verdade com `simulation: true` no envelope (o seu sistema não deve executar escritas); sem, são simuladas. "
   "Abrir de novo para o mesmo contato apaga a simulação anterior.",
   ok=SimOut, ex={"conversation_id": PENDING["conversation_id"], "agent_id": AGENT["id"], "real_tools": True,
                  "contact": {"external_id": "lead-42", "name": "Maria Souza", "phone": "+5511988887777"}}, status=201,
   req={"external_id": "lead-42", "real_tools": True}, errors={404: "Agente ou contato não encontrado"})
op("POST", "/v1/simulations/{conversation_id}/messages", "simulations_message", "Simulador", "Manda uma mensagem na simulação",
   "Responde na hora com o que o agente mandou neste turno. O agente **lembra** das mensagens anteriores da simulação, como numa conversa real.",
   ok=SimTurnOut, ex={"conversation_id": PENDING["conversation_id"], "mode": "bot", "handoff_reason": None,
                      "replies": ["Entendi, Maria.", "Qual é o ID da transação?"], "tool_calls": [], "status": "ok"},
   req={"text": "meu pix não caiu"}, errors={404: "Simulação não encontrada"})
op("DELETE", "/v1/simulations/{conversation_id}", "simulations_delete", "Simulador", "Apaga a simulação",
   "Apaga a conversa de teste (e o contato de teste, se foi criado por ela).", status=204)

# Chaves de IA
op("GET", "/v1/provider-keys", "provider_keys_list", "Chaves de IA", "Situação das chaves dos provedores",
   "Os 4 provedores, com `has_key` e os 4 últimos caracteres. A chave nunca é devolvida.", ok=list[ProviderKeyOut],
   ex=[{"provider": "anthropic", "has_key": False, "credential_hint": None, "base_url": None},
       {"provider": "openrouter", "has_key": False, "credential_hint": None, "base_url": None}, PKEY,
       {"provider": "local", "has_key": False, "credential_hint": None, "base_url": None}])
op("PUT", "/v1/provider-keys/{provider}", "provider_keys_put", "Chaves de IA", "Guarda a chave de um provedor",
   "Cole a chave **uma vez**: todos os agentes daquele provedor passam a usá-la. Fica cifrada e só de escrita. `base_url` é o endereço "
   "(obrigatório para `9router` e `custom`; OpenAI, Gemini e OpenRouter já têm padrão). Enviar só `base_url` mantém a chave. "
   "Ordem de uso: `credential_ref` do agente (variável de ambiente) > chave guardada > variável padrão (`OPENROUTER_API_KEY`…).",
   ok=ProviderKeyOut, ex=PKEY, req={"credential": "sk-xxxxxxxxxxxxxxxxxxxxxxxxx", "base_url": "http://router.example.com:20128/v1"},
   errors={422: "Chave curta/com espaços ou endereço não permitido"})
op("DELETE", "/v1/provider-keys/{provider}", "provider_keys_delete", "Chaves de IA", "Remove a chave guardada", "Os agentes voltam a depender da variável de ambiente.",
   status=204)

# Webhooks
op("GET", "/v1/webhooks", "webhooks_list", "Webhooks", "Lista os endereços de webhook", "Lista os endereços cadastrados para receber eventos, com os eventos assinados e se estão ativos. O `secret` nunca é devolvido: ele só aparece na criação.", ok=list[WebhookOut], ex=[HOOK])
op("POST", "/v1/webhooks", "webhooks_create", "Webhooks", "Cadastra um endereço de webhook",
   "`events`: `*` (todos) ou uma lista de: " + ", ".join(f"`{e}`" for e in webhooks.EVENTS) + ". O `secret` aparece **só agora**: "
   "use-o para validar `X-WA-Signature`. Ou mande o seu (`secret`, ≥ 32 caracteres): aí ele não é devolvido. Formato dos eventos: seção **Webhooks** ao final.", ok=WebhookCreated,
   ex={**{k: HOOK[k] for k in ("id", "url", "events")}, "secret": "whsec_Xk2xxxxxxxxxxxxxxxxxxxx"}, status=201,
   req={"url": "https://seu-sistema.example/hooks/wa", "events": ["message.send", "conversation.handoff"]},
   errors={422: "Evento inexistente ou URL não permitida"})
op("DELETE", "/v1/webhooks/{webhook_id}", "webhooks_delete", "Webhooks", "Desativa um webhook", "Desativa o endereço: ele não recebe mais eventos novos. O histórico de entregas é preservado, e entregas pendentes para ele são descartadas.", status=204)

# Aprovações
op("GET", "/v1/pending-actions", "pending_list", "Aprovações", "Lista ações aguardando decisão",
   "Por padrão `status=pending`. Outros: `done`, `failed`, `rejected`.", ok=list[PendingOut], ex=[PENDING])
op("POST", "/v1/pending-actions/{pa_id}/approve", "pending_approve", "Aprovações", "Aprova e executa a ação",
   "Executa a ferramenta agora (no seu sistema ou no CRM). `status` vira `done` ou `failed` e `result` traz a resposta.",
   ok=PendingOut, ex={**PENDING, "status": "done", "result": {"status": "ok", "data": {"etapa": "negociacao"}}}, errors={409: "Ação já decidida"})
op("POST", "/v1/pending-actions/{pa_id}/reject", "pending_reject", "Aprovações", "Rejeita a ação",
   "Recusa a ação: a ferramenta **não** é executada e a IA não faz nada no sistema. O evento `pending_action.decided` avisa o seu sistema com `status: rejected`.", ok=PendingOut, ex={**PENDING, "status": "rejected"}, errors={409: "Ação já decidida"})

# ── Webhooks documentados (OpenAPI 3.1 `webhooks`) ───────────────────────────

WEBHOOK_DOCS: dict[str, dict[str, Any]] = {
    "message.received": {"model": EventMessageReceived, "summary": "Cliente mandou uma mensagem",
                         "desc": "Para cada mensagem recebida (WhatsApp ou `/v1/inbound`). Útil para registrar no CRM.",
                         "ex": {**_ENV, "event": "message.received", "data": {"conversation_id": PENDING["conversation_id"], "channel_id": CH["id"],
                                                                              "message_id": MSG["id"], "mode": "bot", "text": "Oi, cadê meu pedido?", "contact": _CONTACT_REF}}},
    "message.send": {"model": EventMessageSend, "summary": "Envie esta mensagem ao cliente (canal `external`)",
                     "desc": "**Em canal `external`, é assim que a resposta da IA chega até você**: envie `data.text` ao cliente pelo seu WhatsApp. "
                             "Responda `2xx` só depois de aceitar a entrega; em falha, o evento é reenviado.",
                     "ex": {**_ENV, "event": "message.send", "data": {"conversation_id": PENDING["conversation_id"], "channel_id": CH["id"], "message_id": MSG["id"],
                                                                      "text": "Seu pedido 123 já foi enviado! 🚚", "sender": MSG["sender"], "contact": _CONTACT_REF}}},
    "conversation.handoff": {"model": EventHandoff, "summary": "A IA transferiu a conversa para uma pessoa",
                             "desc": "O cliente pediu um humano, o assunto é sensível ou houve falha. A IA para de responder nesta conversa "
                                     "(modo `human`). Bom momento para mover o lead de etapa ou avisar a equipe.",
                             "ex": {**_ENV, "event": "conversation.handoff", "data": {"conversation_id": PENDING["conversation_id"], "channel_id": CH["id"],
                                                                                      "contact": _CONTACT_REF, "reason": "Cliente pediu atendimento humano"}}},
    "pending_action.created": {"model": EventPendingCreated, "summary": "Uma ação aguarda aprovação",
                               "desc": "A IA pediu uma ação sensível. Aprove em `POST /v1/pending-actions/{id}/approve` ou no painel.",
                               "ex": {**_ENV, "event": "pending_action.created", "data": {"id": PENDING["id"], "tool": "mudar_etapa",
                                                                                         "conversation_id": PENDING["conversation_id"], "contact": _CONTACT_REF}}},
    "pending_action.decided": {"model": EventPendingDecided, "summary": "Uma ação foi aprovada ou rejeitada",
                               "desc": "`status`: `done` (executada), `failed` ou `rejected`.",
                               "ex": {**_ENV, "event": "pending_action.decided", "data": {"id": PENDING["id"], "tool": "mudar_etapa", "status": "done",
                                                                                         "conversation_id": PENDING["conversation_id"], "result": {"status": "ok"}}}},
    "channel.status": {"model": EventChannelStatus, "summary": "Mudou a conexão de um canal de WhatsApp",
                       "desc": "`connected`, `logged_out` ou `disconnected`.",
                       "ex": {**_ENV, "event": "channel.status", "data": {"channel_id": CH["id"], "status": "connected", "phone": "+5511900000000"}}},
}

TOOL_CALL_EXAMPLE = {"tool": "consultar_pedido", "arguments": {"order": "123"}, "conversation_id": PENDING["conversation_id"], "channel_id": CH["id"],
                     "actor": {"workspace_id": _ENV["workspace_id"], "id": CT["id"], "external_id": "lead-42", "name": "Maria Souza",
                               "phone": "+5511988887777", "tags": ["vip"]}}

SIG_HEADERS = [
    {"name": "X-WA-Signature", "in": "header", "required": True, "schema": {"type": "string", "example": "sha256=9f2c…"},
     "description": "`sha256=` + HMAC-SHA256 hexadecimal do **corpo bruto** usando o `secret`. **Valide antes de confiar.**"},
    {"name": "X-WA-Event", "in": "header", "required": False, "schema": {"type": "string"}, "description": "Nome do evento."},
    {"name": "X-WA-Delivery", "in": "header", "required": False, "schema": {"type": "string"}, "description": "Id da entrega (use para ignorar duplicados)."},
]


# ── Montagem ─────────────────────────────────────────────────────────────────


def _schema(tp: Any, components: dict) -> dict:
    s = TypeAdapter(tp).json_schema(ref_template="#/components/schemas/{model}")
    components.update(s.pop("$defs", {}))
    return s


def _curl(method: str, path: str, req: Any, public: bool) -> str:
    url = "$WA" + re.sub(r"\{(\w+)\}", lambda m: "$" + m.group(1).upper(), path)
    parts = [f'curl -X {method} "{url}"']
    if not public:
        parts.append('-H "Authorization: Bearer $KEY"')
    if req is not None:
        parts += ['-H "Content-Type: application/json"', "-d '" + json.dumps(req, ensure_ascii=False) + "'"]
    return " \\\n  ".join(parts)


def _json_content(schema: dict, example: Any) -> dict:
    return {"application/json": {"schema": schema, "example": example}}


def _err(example: str) -> dict:
    return {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorOut"}, "example": {"detail": example}}}


ERROR_TEXT = {401: "Chave de API ausente ou inválida", 404: "Não encontrado (ou pertence a outro workspace)", 409: "Conflito de estado",
              422: "Dados inválidos", 502: "Sidecar do WhatsApp indisponível"}


def build_openapi(app: FastAPI) -> dict:
    spec = get_openapi(title="Hidrachat API", version=VERSION, openapi_version="3.1.0", routes=app.routes, tags=TAGS,
                       summary="API do agente de IA para WhatsApp: configure, integre ao CRM e opere.", description=DESCRIPTION)
    comps = spec.setdefault("components", {}).setdefault("schemas", {})
    comps["ErrorOut"] = _schema(ErrorOut, comps) | {"title": "Error"}
    spec["components"]["securitySchemes"] = {"ApiKey": {
        "type": "http", "scheme": "bearer", "bearerFormat": "wak_…",
        "description": "Chave de API do workspace (`wak_…`), criada no painel em *Chaves de API*. Envie `Authorization: Bearer wak_…`."}}
    spec["security"] = [{"ApiKey": []}]

    for path, item in spec["paths"].items():
        for method, o in item.items():
            meta = CATALOG.get((method.upper(), path))
            if not meta:
                continue
            o["tags"], o["summary"], o["operationId"] = [meta["tag"]], meta["summary"], meta["id"]
            o["description"] = meta["desc"]
            for p in o.get("parameters", []):
                text = PARAMS.get(p["name"], "")
                if text:
                    p.setdefault("description", text)
            if meta["req"] is not None and "requestBody" in o:
                o["requestBody"]["content"]["application/json"]["example"] = meta["req"]
                o["requestBody"]["required"] = True
            responses: dict[str, Any] = {}
            code = str(meta["status"])
            if meta["status"] == 204:
                responses[code] = {"description": "Sem conteúdo (feito)."}
            else:
                responses[code] = {"description": {"200": "Sucesso", "201": "Criado", "202": "Aceito para processamento"}[code],
                                   "content": _json_content(_schema(meta["ok"], comps), meta["ex"])}
            if not meta["public"]:
                responses["401"] = {"description": ERROR_TEXT[401], "content": _err("Chave de API inválida")}
                if "{" in path or meta["id"].endswith(("_get", "_start")):
                    responses["404"] = {"description": ERROR_TEXT[404], "content": _err("Recurso não encontrado")}
            for status, text in sorted(meta["errors"].items()):
                responses[str(status)] = {"description": text, "content": _err(text)}
            if "422" in o.get("responses", {}):
                responses["422"] = {"description": meta["errors"].get(422) or ERROR_TEXT[422],
                                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/HTTPValidationError"}}}}
            o["responses"] = dict(sorted(responses.items()))
            o["security"] = [] if meta["public"] else [{"ApiKey": []}]
            o["x-codeSamples"] = [{"lang": "Shell", "label": "curl", "source": _curl(method.upper(), path, meta["req"], meta["public"])}]

    # Webhooks (OpenAPI 3.1): o que o WA-agent ENVIA ao seu sistema
    hooks: dict[str, Any] = {}
    for name, d in WEBHOOK_DOCS.items():
        hooks[name] = {"post": {
            "tags": ["Webhooks"], "operationId": "webhook_" + name.replace(".", "_"), "summary": d["summary"],
            "description": d["desc"] + "\n\nCabeçalhos assinados; valide `X-WA-Signature` (veja o guia). Responda `2xx` em poucos segundos; "
                                       "falhas são reenviadas (30 s, 5 min, 30 min, 3 h).",
            "parameters": SIG_HEADERS,
            "requestBody": {"required": True, "content": _json_content(_schema(d["model"], comps), d["ex"])},
            "responses": {"200": {"description": "Recebido. Qualquer `2xx` confirma a entrega."}}, "security": []}}
    hooks["tool_call"] = {"post": {
        "tags": ["Webhooks"], "operationId": "webhook_tool_call", "summary": "Chamada de uma ferramenta `host` (WA-agent → seu sistema)",
        "description": "Quando a IA pede uma ferramenta `kind: \"host\"`, o WA-agent chama a `url` cadastrada, assinado com o **`secret` da ferramenta**. "
                       "`arguments` já foram validados pelo `input_schema`. **`actor` é quem o WA-agent identificou; o modelo não o controla**: aplique "
                       "o seu controle de acesso a partir dele. Responda `{\"status\":\"ok\",\"data\":{…}}` com **só o necessário**: o modelo lê tudo. "
                       "Erros (HTTP ≥ 400 ou corpo inválido) viram uma mensagem genérica para o modelo (o corpo do erro não é repassado). "
                       "Para entregar algo que o modelo **não** pode ver (ex.: link com token), devolva `deliver: {text, redacted}`: o WA-agent "
                       "envia `text` ao cliente no chat e guarda/mostra à IA só `redacted`.",
        "parameters": SIG_HEADERS[:1],
        "requestBody": {"required": True, "content": _json_content(_schema(ToolCallBody, comps), TOOL_CALL_EXAMPLE)},
        "responses": {"200": {"description": "Resultado da ferramenta", "content": _json_content(
            _schema(ToolCallResponse, comps), {"status": "ok", "data": {"pedido": "123", "status": "enviado", "previsao": "2 dias úteis"}})}},
        "security": []}}
    spec["webhooks"] = hooks
    return spec


def install(app: FastAPI) -> None:
    """Troca o gerador padrão do FastAPI pelo documentado (com cache)."""
    def openapi() -> dict:
        if not app.openapi_schema:
            app.openapi_schema = build_openapi(app)
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]
