"""API REST v1 para sistemas hospedeiros (autenticação por chave de API)."""

from __future__ import annotations

import base64
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import media as media_store, service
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


class MediaIn(BaseModel):
    base64: str = Field(description="Arquivo em base64 (até 16 MB)", max_length=23_000_000)
    mime: str = Field(max_length=100, description="Ex.: image/jpeg, application/pdf, audio/ogg")
    filename: str | None = Field(default=None, max_length=200)
    #: Áudio como mensagem de voz (webm é convertido para ogg/opus).
    ptt: bool = False


class MessageIn(BaseModel):
    channel_id: str
    to: str = Field(description="Telefone com DDI, ex.: +5511999990000")
    text: str = Field(default="", max_length=4000, description="Texto (ou legenda do arquivo)")
    media: MediaIn | None = None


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
        "media": service.public_media(m.media),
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


@router.post("/channels/{channel_id}/logout")
def logout_channel(
    channel_id: str,
    key: ApiKey = Depends(api_key_auth),
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    """Desconecta o número (sai do WhatsApp). Para trocar de número, depois chame `start` e leia o novo QR."""
    ch = _own_channel(db, key, channel_id)
    if ch.kind != "baileys":
        raise HTTPException(409, "Só canais de WhatsApp (QR code) se desconectam")
    try:
        state = sidecar.logout(ch.id)
    except SidecarError as e:
        raise HTTPException(502, str(e)) from e
    ch.status = state.get("status", "logged_out")
    ch.phone = None
    return {**_channel(ch), "qr": None}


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


@router.get("/media/{message_id}")
def get_media(message_id: str, request: Request, key: ApiKey = Depends(api_key_auth),
              db: Session = Depends(get_db, scope="function")):
    """Arquivo de uma mensagem (comprovante, áudio, PDF) do seu workspace, em base64."""
    msg = db.get(Message, message_id)
    if not msg or msg.workspace_id != key.workspace_id or not msg.media:
        raise HTTPException(404, "Arquivo não encontrado")
    path = media_store.path_for(request.app.state.settings.media_dir, msg.workspace_id, msg.id)
    if not path.is_file():
        raise HTTPException(404, "Arquivo não encontrado")
    return {**service.public_media(msg.media), "base64": base64.b64encode(path.read_bytes()).decode()}


@router.post("/messages", status_code=201)
def send_message(
    body: MessageIn,
    request: Request,
    key: ApiKey = Depends(api_key_auth),
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    ch = _own_channel(db, key, body.channel_id)
    phone = service.normalize_phone(body.to)
    if not phone:
        raise HTTPException(422, "Telefone inválido")
    if not body.text.strip() and not body.media:
        raise HTTPException(422, "Envie texto ou arquivo")
    contact = service.upsert_contact(db, key.workspace_id, phone=phone)
    conv = service.get_conversation(db, ch, contact)
    try:
        if body.media:
            try:
                data = media_store.decode(body.media.base64)
            except media_store.MediaError as e:
                raise HTTPException(422, str(e)) from e
            msg = service.send_media(db, sidecar, conv, data=data, mime=body.media.mime,
                                     filename=body.media.filename, caption=body.text, ptt=body.media.ptt,
                                     sender=f"api:{key.prefix}", media_dir=request.app.state.settings.media_dir)
        else:
            msg = service.send_text(db, sidecar, conv, body.text, sender=f"api:{key.prefix}")
    except service.SendError as e:
        db.commit()  # preserva a mensagem com status "failed"
        raise HTTPException(409, str(e)) from e
    return {**_message(msg), "conversation_id": conv.id}
