"""Regras de domínio: contatos, conversas, entrada e envio de mensagens."""

from __future__ import annotations

import base64
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import humanize, media as media_store, webhooks
from .models import Agent, Channel, Contact, Conversation, Message, utcnow
from .sidecar import SidecarClient


def normalize_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    return f"+{digits}" if len(digits) >= 8 else None


def find_contact(db: Session, workspace_id: str, *, jid: str | None, phone: str | None) -> Contact | None:
    if jid:
        c = db.scalar(select(Contact).where(Contact.workspace_id == workspace_id, Contact.jid == jid))
        if c:
            return c
    if phone:
        return db.scalar(select(Contact).where(Contact.workspace_id == workspace_id, Contact.phone == phone))
    return None


def upsert_contact(
    db: Session,
    workspace_id: str,
    *,
    jid: str | None = None,
    phone: str | None = None,
    name: str | None = None,
    external_id: str | None = None,
) -> Contact:
    phone = normalize_phone(phone)
    c = None
    if external_id:
        c = db.scalar(
            select(Contact).where(Contact.workspace_id == workspace_id, Contact.external_id == external_id)
        )
    c = c or find_contact(db, workspace_id, jid=jid, phone=phone)
    if not c:
        c = Contact(workspace_id=workspace_id)
        db.add(c)
    c.external_id = external_id or c.external_id
    c.jid = jid or c.jid
    c.phone = phone or c.phone
    c.name = name or c.name
    db.flush()
    return c


def get_conversation(db: Session, channel: Channel, contact: Contact) -> Conversation:
    conv = db.scalar(
        select(Conversation).where(Conversation.channel_id == channel.id, Conversation.contact_id == contact.id)
    )
    if not conv:
        conv = Conversation(workspace_id=channel.workspace_id, channel_id=channel.id, contact_id=contact.id)
        db.add(conv)
        db.flush()
    return conv


def _touch(conv: Conversation, text: str, when: datetime) -> None:
    conv.last_message_at = when
    conv.last_text = text[:200]


def _parse_ts(value: str | None) -> datetime:
    if not value:
        return utcnow()
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return utcnow()


def schedule_reply(conv: Conversation, agent: Agent, prior: datetime | None) -> None:
    """Define QUANDO a IA responde: junta mensagens seguidas e, só no primeiro turno, sorteia o tempo de leitura
    (30-90 s se a conversa estava parada; 2-6 s com o chat aberto). Mensagens que chegam enquanto a resposta já
    está agendada só empurram o prazo de "juntar" (o tempo de leitura NÃO é sorteado de novo)."""
    hz = humanize.effective(agent.humanization)
    now = utcnow()
    debounce = now + timedelta(seconds=float(hz["wait_seconds"]))
    if conv.bot_due_at is not None:
        conv.bot_due_at = max(humanize.aware(conv.bot_due_at), debounce)
        return
    last = humanize.aware(prior)
    kind, read = humanize.plan_read(hz, (now - last).total_seconds() if last else None)
    conv.meta = {**(conv.meta or {}), "plan": {"kind": kind, "read_seconds": read}}
    conv.bot_due_at = debounce + timedelta(seconds=read)


def send_media(
    db: Session, sidecar: SidecarClient, conv: Conversation, *, data: bytes, mime: str,
    filename: str | None, caption: str, ptt: bool, sender: str, media_dir: str,
) -> Message:
    """Envia um arquivo (imagem, PDF, áudio/voz). O arquivo fica guardado como os recebidos."""
    channel, contact = conv.channel, conv.contact
    msg = Message(workspace_id=conv.workspace_id, conversation_id=conv.id, direction="out",
                  text=caption.strip()[:4000], status="pending", sender=sender)
    db.add(msg)
    db.flush()
    msg.media = media_store.store(media_dir, conv.workspace_id, msg.id, data, mime, filename)
    if not msg.text:
        msg.text = {"image": "[imagem]", "audio": "[áudio]", "video": "[vídeo]"}.get(
            msg.media["kind"], f"[documento] {msg.media.get('filename') or ''}".strip())
    if channel.kind == "sim":
        msg.status = "sent"
        _touch(conv, msg.text, utcnow())
        return msg
    if channel.kind == "external":
        msg.status = "sent"
        webhooks.emit(db, conv.workspace_id, "message.send",
                      {"conversation_id": conv.id, "channel_id": channel.id, "message_id": msg.id,
                       "text": caption, "media": public_media(msg.media), "sender": sender,
                       "contact": {"id": contact.id, "external_id": contact.external_id,
                                   "name": contact.name, "phone": contact.phone, "tags": contact.tags or []}})
        _touch(conv, msg.text, utcnow())
        return msg
    if channel.status != "connected":
        raise SendError("O canal não está conectado.")
    to = contact.jid or contact.phone
    if not to:
        raise SendError("Contato sem telefone.")
    payload = {"base64": base64.b64encode(data).decode(), "mime": msg.media["mime"],
               "filename": msg.media.get("filename") or "arquivo", "ptt": bool(ptt)}
    if caption.strip() and msg.media["kind"] != "audio":
        payload["caption"] = caption.strip()[:1024]
    try:
        provider_id = sidecar.send_media(channel.id, to, payload)
    except Exception as e:  # noqa: BLE001 — qualquer falha de transporte vira "failed"
        msg.status = "failed"
        _touch(conv, msg.text, utcnow())
        db.flush()
        raise SendError("Falha ao enviar o arquivo pelo WhatsApp.") from e
    msg.status = "sent"
    if provider_id:
        msg.provider_message_id = f"wa:{channel.id}:{provider_id}"
    _touch(conv, msg.text, utcnow())
    db.flush()
    return msg


# ── Eventos do sidecar ───────────────────────────────────────────────────────


def ingest_connection(db: Session, channel: Channel, ev: dict) -> None:
    before = channel.status
    channel.status = str(ev.get("status") or channel.status)
    if channel.status == "connected":
        channel.phone = ev.get("phone") or channel.phone
    elif channel.status == "logged_out":
        channel.phone = None
    if channel.status != before and channel.status in ("connected", "logged_out", "disconnected"):
        webhooks.emit(db, channel.workspace_id, "channel.status",
                      {"channel_id": channel.id, "status": channel.status, "phone": channel.phone})


def ingest_message(db: Session, channel: Channel, ev: dict, media_dir: str | None = None) -> Message | None:
    """Idempotente por id do provedor. Devolve a mensagem criada ou None se repetida. Mídia (base64
    em `ev.media.data`) é gravada em disco; a IA lê um aviso no lugar do arquivo."""
    pid = f"wa:{channel.id}:{ev['messageId']}"
    if db.scalar(select(Message.id).where(Message.provider_message_id == pid)):
        return None
    contact = upsert_contact(
        db,
        channel.workspace_id,
        jid=ev.get("jid"),
        phone=ev.get("phone"),
        name=ev.get("pushName"),
        external_id=ev.get("external_id"),
    )
    conv = get_conversation(db, channel, contact)
    prior = db.scalar(select(Message.created_at).where(Message.conversation_id == conv.id)
                      .order_by(Message.created_at.desc()).limit(1))
    when = _parse_ts(ev.get("timestamp"))
    msg = Message(
        workspace_id=channel.workspace_id,
        conversation_id=conv.id,
        direction="in",
        text=str(ev.get("text") or ""),
        status="received",
        provider_message_id=pid,
        created_at=when,
    )
    db.add(msg)
    raw_media = ev.get("media") if isinstance(ev.get("media"), dict) else None
    if raw_media and raw_media.get("data") and media_dir:
        try:
            data = media_store.decode(str(raw_media["data"]))
            db.flush()  # id da mensagem = nome do arquivo
            msg.media = media_store.store(media_dir, channel.workspace_id, msg.id, data,
                                          str(raw_media.get("mime") or ""), raw_media.get("filename"))
            caption = re.sub(r"^\[[^\]]+\]\s*", "", msg.text).strip() or None
            msg.text = media_store.text_for_ai(msg.media, caption)
        except (media_store.MediaError, OSError):
            pass  # segue com o marcador de texto do sidecar
    _touch(conv, msg.text, when)
    conv.unread += 1
    agent = db.get(Agent, channel.agent_id) if channel.agent_id else None
    if conv.mode == "bot" and agent and agent.enabled:
        # Junta mensagens seguidas: cada nova empurra o prazo (fila persistente, sobrevive a reinício).
        schedule_reply(conv, agent, prior)
    if channel.kind != "sim":
      webhooks.emit(db, channel.workspace_id, "message.received",
                  {"conversation_id": conv.id, "channel_id": channel.id, "message_id": msg.id,
                   "mode": conv.mode, "text": msg.text, "media": public_media(msg.media),
                   "contact": {"id": contact.id, "external_id": contact.external_id,
                               "name": contact.name, "phone": contact.phone, "tags": contact.tags or []}})
    db.flush()
    return msg


def public_media(meta: dict | None) -> dict | None:
    """Metadados da mídia para a API/webhook (o arquivo se baixa por `GET /v1/media/{id}`)."""
    if not meta:
        return None
    return {k: meta.get(k) for k in ("id", "kind", "mime", "filename", "size", "sha256")}


_RANK = {"pending": 0, "sent": 1, "delivered": 2, "read": 3}


def ingest_status(db: Session, channel: Channel, ev: dict) -> None:
    msg = db.scalar(
        select(Message).where(Message.provider_message_id == f"wa:{channel.id}:{ev.get('messageId')}")
    )
    new = ev.get("status")
    if msg and new in _RANK and _RANK.get(msg.status, 0) < _RANK[new]:
        msg.status = new


def set_mode(db: Session, conv: Conversation, mode: str) -> None:
    """Humano assume (`human`) ou devolve à IA (`bot`). Ao devolver, responde o que ficou sem resposta."""
    if mode not in ("bot", "human"):
        raise ValueError("modo inválido")
    conv.mode = mode
    conv.bot_due_at = None
    if mode == "human":
        return
    conv.handoff_reason = None
    last = db.scalar(select(Message).where(Message.conversation_id == conv.id).order_by(Message.created_at.desc()).limit(1))
    agent = db.get(Agent, conv.channel.agent_id) if conv.channel.agent_id else None
    if last and last.direction == "in" and agent and agent.enabled:
        conv.bot_due_at = utcnow()


# ── Envio ────────────────────────────────────────────────────────────────────


class SendError(Exception):
    pass


def send_text(
    db: Session, sidecar: SidecarClient, conv: Conversation, text: str, sender: str,
    stored_text: str | None = None,
) -> Message:
    """Envia `text`. `stored_text` (opcional) é o que fica gravado no histórico no lugar do texto real:
    usado quando o texto leva uma credencial (link com token) que não pode ficar no banco nem voltar à IA."""
    text = text.strip()
    if not text or len(text) > 4000:
        raise SendError("Mensagem vazia ou maior que 4000 caracteres.")
    real, text = text, (stored_text or text).strip()
    channel, contact = conv.channel, conv.contact
    if channel.kind == "sim":  # simulador do painel: só grava; nada sai para WhatsApp nem webhook
        msg = Message(workspace_id=conv.workspace_id, conversation_id=conv.id, direction="out", text=text,
                      status="sent", sender=sender)
        db.add(msg)
        _touch(conv, text, utcnow())
        db.flush()
        return msg
    if channel.kind == "external":
        # O hospedeiro tem a própria conexão (ex.: API oficial): entregamos o texto por webhook.
        msg = Message(workspace_id=conv.workspace_id, conversation_id=conv.id, direction="out", text=text,
                      status="sent", sender=sender)
        db.add(msg)
        db.flush()
        webhooks.emit(db, conv.workspace_id, "message.send",
                      {"conversation_id": conv.id, "channel_id": channel.id, "message_id": msg.id, "text": real,
                       "sender": sender, "contact": {"id": contact.id, "external_id": contact.external_id,
                                                     "name": contact.name, "phone": contact.phone, "tags": contact.tags or []}})
        _touch(conv, text, utcnow())
        return msg
    if channel.status != "connected":
        raise SendError("O canal não está conectado.")
    to = contact.jid or contact.phone
    if not to:
        raise SendError("Contato sem telefone.")
    msg = Message(
        workspace_id=conv.workspace_id,
        conversation_id=conv.id,
        direction="out",
        text=text,
        status="pending",
        sender=sender,
    )
    db.add(msg)
    try:
        provider_id = sidecar.send(channel.id, to, real)
    except Exception as e:  # noqa: BLE001 — qualquer falha de transporte vira "failed"
        msg.status = "failed"
        _touch(conv, text, utcnow())
        db.flush()
        raise SendError("Falha ao enviar pelo WhatsApp.") from e
    msg.status = "sent"
    if provider_id:
        msg.provider_message_id = f"wa:{channel.id}:{provider_id}"
    _touch(conv, text, utcnow())
    db.flush()
    return msg
