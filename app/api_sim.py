"""API v1 do simulador: o sistema hospedeiro testa o agente por API, com memória entre as mensagens.

Mesmo motor das conversas reais, no canal `sim`: nada sai para WhatsApp nem para webhooks e não há
espera de humanização. Com `real_tools`, as ferramentas `host` são chamadas de verdade com
`simulation: true` no envelope, para o hospedeiro não executar escritas."""

from __future__ import annotations

import random

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import service
from .api_agents import _own_agent
from .deps import api_key_auth, get_db
from .models import AgentRun, ApiKey, Contact, Conversation, Message, utcnow
from .panel_sim import _sim_channel, cleanup_conversation

router = APIRouter(prefix="/v1", tags=["v1"])


class SimStartIn(BaseModel):
    external_id: str | None = Field(default=None, max_length=120, description="Contato já sincronizado (id no seu sistema)")
    phone: str | None = Field(default=None, max_length=30, description="Ou o telefone de um contato existente")
    name: str | None = Field(default=None, max_length=160, description="Nome do contato de teste (número desconhecido)")
    real_tools: bool = Field(default=False, description="Chama as ferramentas de verdade, com `simulation: true` no envelope")


class SimMessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


def _sim(db: Session, key: ApiKey, conv_id: str) -> Conversation:
    conv = db.get(Conversation, conv_id)
    if not conv or conv.workspace_id != key.workspace_id or conv.channel.kind != "sim":
        raise HTTPException(404, "Simulação não encontrada")
    return conv


def _contact_view(c: Contact) -> dict:
    return {"external_id": c.external_id, "name": c.name, "phone": c.phone}


@router.post("/agents/{agent_id}/simulations", status_code=201)
def start_simulation(agent_id: str, body: SimStartIn, key: ApiKey = Depends(api_key_auth),
                     db: Session = Depends(get_db, scope="function")):
    """Abre uma conversa de teste. Contato existente (por `external_id` ou `phone`) ou um número desconhecido."""
    agent = _own_agent(db, key, agent_id)
    contact = None
    if body.external_id:
        contact = db.scalar(select(Contact).where(Contact.workspace_id == key.workspace_id,
                                                  Contact.external_id == body.external_id))
    elif body.phone:
        phone = service.normalize_phone(body.phone)
        contact = db.scalar(select(Contact).where(Contact.workspace_id == key.workspace_id, Contact.phone == phone)) if phone else None
    if (body.external_id or body.phone) and not contact:
        raise HTTPException(404, "Contato não encontrado: sincronize antes (POST /v1/contacts)")
    if not contact:  # desconhecido: nasce e morre com o teste
        phone = "+5500" + "".join(random.choice("0123456789") for _ in range(9))
        contact = Contact(workspace_id=key.workspace_id, phone=phone, name=body.name, attributes={"_sim": True}, tags=[])
        db.add(contact)
        db.flush()
    ch = _sim_channel(db, agent)
    old = db.scalar(select(Conversation).where(Conversation.channel_id == ch.id, Conversation.contact_id == contact.id))
    if old:
        cleanup_conversation(db, old)
    conv = Conversation(workspace_id=key.workspace_id, channel_id=ch.id, contact_id=contact.id,
                        meta={"sim": True, "real_tools": body.real_tools, "ignore_hours": True})
    db.add(conv)
    db.flush()
    return {"conversation_id": conv.id, "agent_id": agent.id, "real_tools": body.real_tools,
            "contact": _contact_view(contact)}


@router.post("/simulations/{conversation_id}/messages")
def simulation_message(conversation_id: str, body: SimMessageIn, request: Request,
                       key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    """Manda uma mensagem do cliente e devolve, na hora, o que o agente respondeu (com a trilha da decisão)."""
    conv = _sim(db, key, conversation_id)
    now = utcnow()
    msg = Message(workspace_id=conv.workspace_id, conversation_id=conv.id, direction="in", text=body.text.strip(),
                  status="received", created_at=now)
    db.add(msg)
    conv.last_text, conv.last_message_at = body.text[:200], now
    if conv.mode == "bot":
        conv.bot_due_at = now
    db.commit()
    request.app.state.engine.run_conversation(conv.id)  # mesmo caminho da conversa real
    db.expire_all()
    conv = _sim(db, key, conversation_id)
    replies = db.scalars(select(Message).where(Message.conversation_id == conv.id, Message.direction == "out",
                                               Message.created_at >= now).order_by(Message.created_at, Message.id)).all()
    run = db.scalar(select(AgentRun).where(AgentRun.conversation_id == conv.id, AgentRun.created_at >= now)
                    .order_by(AgentRun.created_at.desc()).limit(1))
    tools = [s for s in (run.trace if run else []) if s.get("step") == "tool"]
    return {"conversation_id": conv.id, "mode": conv.mode, "handoff_reason": conv.handoff_reason if conv.mode == "human" else None,
            "replies": [m.text for m in replies],
            "tool_calls": [{"tool": str(s.get("name")), "status": str(s.get("status"))} for s in tools],
            "status": run.status if run else None}


@router.delete("/simulations/{conversation_id}", status_code=204)
def delete_simulation(conversation_id: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    cleanup_conversation(db, _sim(db, key, conversation_id))
