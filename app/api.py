"""API REST v1 para sistemas hospedeiros (autenticação por chave de API)."""

from __future__ import annotations

import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import service
from .deps import api_key_auth, get_db, get_sidecar
from .models import ApiKey, Channel, Contact, Conversation, Message
from .sidecar import SidecarClient, SidecarError

router = APIRouter(prefix="/v1", tags=["v1"], dependencies=[Depends(api_key_auth)])


class ChannelIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    #: baileys = número por QR code; external = o hospedeiro já tem a conexão (ex.: API oficial) e fala com a gente por API/webhook
    kind: Literal["baileys", "external"] = "baileys"


class ContactIn(BaseModel):
    external_id: str | None = Field(default=None, max_length=120)
    name: str | None = Field(default=None, max_length=160)
    phone: str | None = None
    #: Dados do CRM. `tags` SUBSTITUI a lista; `attributes` MESCLA (valor null remove a chave).
    tags: list[str] | None = Field(default=None, max_length=30)
    attributes: dict[str, str | int | float | bool | None] | None = None


class MessageIn(BaseModel):
    channel_id: str
    to: str = Field(description="Telefone com DDI, ex.: +5511999990000")
    text: str = Field(min_length=1, max_length=4000)


def _channel(c: Channel) -> dict:
    return {"id": c.id, "name": c.name, "kind": c.kind, "status": c.status, "phone": c.phone}


def _contact(c: Contact) -> dict:
    return {"id": c.id, "external_id": c.external_id, "name": c.name, "phone": c.phone, "tags": c.tags or [],
            "attributes": {k: v for k, v in (c.attributes or {}).items() if not k.startswith("_")}}


def _message(m: Message) -> dict:
    return {
        "id": m.id,
        "direction": m.direction,
        "text": m.text,
        "status": m.status,
        "sender": m.sender,
        "created_at": m.created_at.isoformat(),
    }


def _own_channel(db: Session, key: ApiKey, channel_id: str) -> Channel:
    ch = db.get(Channel, channel_id)
    if not ch or ch.workspace_id != key.workspace_id:
        raise HTTPException(404, "Canal não encontrado")
    return ch


@router.get("/channels")
def list_channels(key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(select(Channel).where(Channel.workspace_id == key.workspace_id)).all()
    return [_channel(c) for c in rows]


@router.post("/channels", status_code=201)
def create_channel(body: ChannelIn, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    ch = Channel(workspace_id=key.workspace_id, name=body.name.strip(), kind=body.kind,
                 status="connected" if body.kind == "external" else "disconnected")
    db.add(ch)
    db.flush()
    return _channel(ch)


@router.post("/channels/{channel_id}/start")
def start_channel(
    channel_id: str,
    key: ApiKey = Depends(api_key_auth),
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    """Inicia a sessão e devolve o QR code (data URL) enquanto o status for `qr`."""
    ch = _own_channel(db, key, channel_id)
    if ch.kind == "external":
        raise HTTPException(409, "Canal externo não usa QR code")
    try:
        state = sidecar.start(ch.id)
    except SidecarError as e:
        raise HTTPException(502, str(e)) from e
    ch.status = state.get("status", ch.status)
    return {**_channel(ch), "qr": state.get("qr")}


@router.get("/channels/{channel_id}")
def get_channel(
    channel_id: str,
    key: ApiKey = Depends(api_key_auth),
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    ch = _own_channel(db, key, channel_id)
    qr = None
    if ch.kind != "baileys":  # externo/teste não usam o sidecar do WhatsApp
        return {**_channel(ch), "qr": None}
    try:
        state = sidecar.state(ch.id)
        ch.status, qr = state.get("status", ch.status), state.get("qr")
        ch.phone = state.get("phone") or ch.phone
    except SidecarError:
        pass
    return {**_channel(ch), "qr": qr}


@router.post("/contacts")
def upsert_contact(body: ContactIn, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    if not (body.external_id or body.phone):
        raise HTTPException(422, "Informe external_id ou phone")
    c = service.upsert_contact(
        db, key.workspace_id, phone=body.phone, name=body.name, external_id=body.external_id
    )
    if body.tags is not None:
        tags = [t.strip()[:40] for t in body.tags if t.strip()]
        c.tags = list(dict.fromkeys(tags))
    if body.attributes is not None:
        attrs = dict(c.attributes or {})
        for k, v in body.attributes.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_ .-]{0,39}", k):
                raise HTTPException(422, f"Nome de campo inválido: {k!r}")
            if v is None:
                attrs.pop(k, None)
            elif len(str(v)) > 200:
                raise HTTPException(422, f"Valor de {k!r} passa de 200 caracteres")
            else:
                attrs[k] = v
        if len([k for k in attrs if not k.startswith("_")]) > 30:
            raise HTTPException(422, "No máximo 30 campos por contato")
        c.attributes = attrs
    return _contact(c)


@router.get("/conversations")
def list_conversations(
    limit: int = 50, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")
):
    rows = db.scalars(
        select(Conversation)
        .where(Conversation.workspace_id == key.workspace_id,
               Conversation.channel_id.not_in(select(Channel.id).where(Channel.kind == "sim")))
        .order_by(Conversation.last_message_at.desc())
        .limit(min(max(limit, 1), 200))
    ).all()
    return [
        {
            "id": c.id,
            "channel_id": c.channel_id,
            "contact": _contact(c.contact),
            "last_text": c.last_text,
            "last_message_at": c.last_message_at.isoformat() if c.last_message_at else None,
            "unread": c.unread,
        }
        for c in rows
    ]


@router.get("/conversations/{conversation_id}/messages")
def list_messages(
    conversation_id: str,
    limit: int = 100,
    key: ApiKey = Depends(api_key_auth),
    db: Session = Depends(get_db, scope="function"),
):
    conv = db.get(Conversation, conversation_id)
    if not conv or conv.workspace_id != key.workspace_id:
        raise HTTPException(404, "Conversa não encontrada")
    rows = db.scalars(
        select(Message)
        .where(Message.conversation_id == conv.id)
        .order_by(Message.created_at.desc())
        .limit(min(max(limit, 1), 500))
    ).all()
    return [_message(m) for m in reversed(rows)]


@router.post("/messages", status_code=201)
def send_message(
    body: MessageIn,
    key: ApiKey = Depends(api_key_auth),
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    ch = _own_channel(db, key, body.channel_id)
    phone = service.normalize_phone(body.to)
    if not phone:
        raise HTTPException(422, "Telefone inválido")
    contact = service.upsert_contact(db, key.workspace_id, phone=phone)
    conv = service.get_conversation(db, ch, contact)
    try:
        msg = service.send_text(db, sidecar, conv, body.text, sender=f"api:{key.prefix}")
    except service.SendError as e:
        db.commit()  # preserva a mensagem com status "failed"
        raise HTTPException(409, str(e)) from e
    return {**_message(msg), "conversation_id": conv.id}
