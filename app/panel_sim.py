"""Simulador de conversa do painel: testa o agente sem WhatsApp, como um cliente cadastrado ou desconhecido.

Usa o MESMO motor das conversas reais (fluxo, conhecimento, CRM, ferramentas, decisões). Diferenças de
segurança: o canal é `sim` (nada sai para WhatsApp nem para webhooks) e as ferramentas são SIMULADAS,
a menos que quem testa ligue "ferramentas reais" (escritas ainda pedem aprovação, como na vida real)."""

from __future__ import annotations

import random
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import service
from .deps import get_db, panel_auth
from .models import (
    Agent, AgentRun, Channel, Contact, Conversation, Message, PendingAction, utcnow,
)
from .panel import csrf_check, htmx_redirect, render, workspace
from .panel_agents import _note

router = APIRouter(include_in_schema=False, dependencies=[Depends(panel_auth)])


def _sim_channel(db: Session, agent: Agent) -> Channel:
    ch = db.scalar(select(Channel).where(Channel.workspace_id == agent.workspace_id, Channel.kind == "sim",
                                         Channel.agent_id == agent.id))
    if not ch:
        ch = Channel(workspace_id=agent.workspace_id, name=f"Simulador · {agent.name}", kind="sim",
                     status="connected", agent_id=agent.id)
        db.add(ch)
        db.flush()
    return ch


def cleanup_conversation(db: Session, conv: Conversation) -> None:
    """Apaga a conversa de teste e o que dependia dela. O contato só some se foi criado pelo simulador."""
    contact = conv.contact
    cid = conv.id
    db.execute(delete(PendingAction).where(PendingAction.conversation_id == cid))
    db.execute(delete(AgentRun).where(AgentRun.conversation_id == cid))
    db.execute(delete(Message).where(Message.conversation_id == cid))
    db.delete(conv)
    db.flush()
    if (contact.attributes or {}).get("_sim") and not db.scalar(select(Conversation.id).where(Conversation.contact_id == contact.id)):
        db.delete(contact)


def _sim_conv(db: Session, conv_id: str) -> Conversation:
    conv = db.get(Conversation, conv_id)
    if not conv or conv.workspace_id != workspace(db).id or conv.channel.kind != "sim":
        raise HTTPException(404, "Conversa de teste não encontrada")
    return conv


def _parse_tags(raw: str) -> list[str]:
    return list(dict.fromkeys(t.strip()[:40] for t in re.split(r"[,\n]", raw or "") if t.strip()))[:30]


def _parse_attrs(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (raw or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()[:200]
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_ .-]{0,39}", k) and v:
                out[k] = v
    return dict(list(out.items())[:30])


@router.get("/simulator")
def simulator_page(request: Request, db: Session = Depends(get_db, scope="function")):
    ws = workspace(db)
    agents = db.scalars(select(Agent).where(Agent.workspace_id == ws.id).order_by(Agent.name)).all()
    contacts = [c for c in db.scalars(select(Contact).where(Contact.workspace_id == ws.id)
                                      .order_by(Contact.created_at.desc()).limit(200)) if not (c.attributes or {}).get("_sim")]
    tests = db.scalars(select(Conversation).join(Channel, Conversation.channel_id == Channel.id)
                       .where(Conversation.workspace_id == ws.id, Channel.kind == "sim")
                       .order_by(Conversation.last_message_at.desc()).limit(10)).all()
    return render(request, "simulator.html", agents=agents, contacts=contacts, tests=tests, active="simulator")


@router.post("/simulator/start", dependencies=[Depends(csrf_check)])
async def simulator_start(request: Request, db: Session = Depends(get_db, scope="function")):
    f = await request.form()
    ws = workspace(db)
    agent = db.get(Agent, f.get("agent_id") or "")
    if not agent or agent.workspace_id != ws.id:
        return _note(request, "Escolha um agente.", ok=False)
    ch = _sim_channel(db, agent)
    name = (f.get("name") or "").strip()[:160] or None
    if f.get("who") == "registered":
        if f.get("contact_id"):
            contact = db.get(Contact, f["contact_id"])
            if not contact or contact.workspace_id != ws.id:
                return _note(request, "Contato não encontrado.", ok=False)
        else:
            phone = service.normalize_phone(f.get("phone") or "")
            ext = (f.get("external_id") or "").strip()[:120] or None
            if not (phone or ext):
                return _note(request, "Informe ao menos o telefone ou o id no seu sistema (external_id).", ok=False)
            contact = service.upsert_contact(db, ws.id, phone=phone, name=name, external_id=ext)
            if f.get("tags"):
                contact.tags = _parse_tags(f["tags"])
            attrs = _parse_attrs(f.get("attrs") or "")
            if attrs:
                contact.attributes = {**(contact.attributes or {}), **attrs}
    else:  # desconhecido: nasce e morre com o teste, sem cadastro nem tags
        phone = "+5500" + "".join(random.choice("0123456789") for _ in range(9))
        contact = Contact(workspace_id=ws.id, phone=phone, name=name, attributes={"_sim": True}, tags=[])
        db.add(contact)
        db.flush()
    old = db.scalar(select(Conversation).where(Conversation.channel_id == ch.id, Conversation.contact_id == contact.id))
    if old:
        cleanup_conversation(db, old)
    conv = Conversation(workspace_id=ws.id, channel_id=ch.id, contact_id=contact.id,
                        meta={"sim": True, "real_tools": bool(f.get("real_tools")), "ignore_hours": bool(f.get("ignore_hours"))})
    db.add(conv)
    db.flush()
    return htmx_redirect(f"/simulator/{conv.id}")


def _context(db: Session, conv: Conversation) -> dict:
    msgs = db.scalars(select(Message).where(Message.conversation_id == conv.id)
                      .order_by(Message.created_at.desc(), Message.id).limit(100)).all()
    last_run = db.scalar(select(AgentRun).where(AgentRun.conversation_id == conv.id).order_by(AgentRun.created_at.desc()).limit(1))
    pend = db.scalars(select(PendingAction).where(PendingAction.conversation_id == conv.id)
                      .order_by(PendingAction.created_at.desc())).all()
    runs = db.scalars(select(AgentRun).where(AgentRun.conversation_id == conv.id)).all()
    agent = db.get(Agent, conv.channel.agent_id)
    return {"conv": conv, "messages": msgs, "run": last_run, "pending": pend, "agent": agent,
            "cost": sum(r.cost_usd for r in runs), "turns": len(runs),
            "attrs": {k: v for k, v in (conv.contact.attributes or {}).items() if not k.startswith("_")}}


@router.get("/simulator/{conv_id}")
def simulator_chat(conv_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    conv = _sim_conv(db, conv_id)
    return render(request, "simulator_chat.html", **_context(db, conv), active="simulator")


@router.get("/simulator/{conv_id}/body")
def simulator_body(conv_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    return render(request, "_sim_body.html", **_context(db, _sim_conv(db, conv_id)))


@router.post("/simulator/{conv_id}/send", dependencies=[Depends(csrf_check)])
async def simulator_send(conv_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    conv = _sim_conv(db, conv_id)
    text = ((await request.form()).get("text") or "").strip()[:4000]
    if text:
        now = utcnow()
        db.add(Message(workspace_id=conv.workspace_id, conversation_id=conv.id, direction="in", text=text,
                       status="received", created_at=now))
        conv.last_text, conv.last_message_at = text[:200], now
        if conv.mode == "bot":
            conv.bot_due_at = now  # sem espera: o simulador responde na hora
        db.commit()
        request.app.state.engine.run_conversation(conv.id)  # mesmo caminho da conversa real
        db.expire_all()
    return render(request, "_sim_body.html", **_context(db, _sim_conv(db, conv_id)))


@router.post("/simulator/{conv_id}/mode", dependencies=[Depends(csrf_check)])
def simulator_mode(conv_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    conv = _sim_conv(db, conv_id)
    service.set_mode(db, conv, "bot")
    conv.bot_due_at = None  # volta à IA a partir da PRÓXIMA mensagem do teste
    return render(request, "_sim_body.html", **_context(db, conv))


@router.post("/simulator/{conv_id}/reset", dependencies=[Depends(csrf_check)])
def simulator_reset(conv_id: str, db: Session = Depends(get_db, scope="function")):
    cleanup_conversation(db, _sim_conv(db, conv_id))
    return htmx_redirect("/simulator")
