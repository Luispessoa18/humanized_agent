"""Painel web (HTML no servidor com Jinja2 + HTMX). Login único do administrador."""

from __future__ import annotations

import secrets
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import service
from .deps import get_db, get_sidecar, panel_auth
from .models import ApiKey, Channel, Conversation, Message, Workspace, utcnow
from .security import generate_api_key, same_secret
from .sidecar import SidecarClient, SidecarError

templates = Jinja2Templates(directory=str(__import__("pathlib").Path(__file__).parent / "templates"))
router = APIRouter(include_in_schema=False)
protected = APIRouter(include_in_schema=False, dependencies=[Depends(panel_auth)])

STATUS_LABEL = {
    "disconnected": "Desconectado",
    "connecting": "Conectando…",
    "qr": "Aguardando leitura do QR code",
    "connected": "Conectado",
    "logged_out": "Desconectado pelo celular",
}


def _localtime(value, fmt: str = "%d/%m %H:%M"):
    if not value:
        return ""
    from datetime import timezone

    tz = ZoneInfo(__import__("os").environ.get("WA_TIMEZONE", "America/Sao_Paulo"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(tz).strftime(fmt)


templates.env.filters["localtime"] = _localtime
templates.env.globals["STATUS_LABEL"] = STATUS_LABEL


def csrf_token(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


def csrf_check(request: Request) -> None:
    sent = request.headers.get("x-csrf", "")
    if not same_secret(sent, request.session.get("csrf", "")):
        raise HTTPException(403, "Token CSRF inválido")


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx["csrf"] = csrf_token(request)
    return templates.TemplateResponse(request, name, ctx)


def workspace(db: Session) -> Workspace:
    ws = db.scalar(select(Workspace).order_by(Workspace.created_at))
    if not ws:  # pragma: no cover — criado no startup
        raise HTTPException(500, "Workspace não inicializado")
    return ws


def htmx_redirect(url: str) -> Response:
    return Response(status_code=204, headers={"HX-Redirect": url})


# ── Login ────────────────────────────────────────────────────────────────────


@router.get("/login")
def login_page(request: Request):
    return render(request, "login.html", error=None)


@router.post("/login")
def login(request: Request, password: str = Form(...)):
    if same_secret(password, request.app.state.settings.admin_password):
        request.session.clear()
        request.session["admin"] = True
        return RedirectResponse("/channels", status_code=303)
    return render(request, "login.html", error="Senha incorreta.")


@router.post("/logout", dependencies=[Depends(csrf_check)])
def logout(request: Request):
    request.session.clear()
    return htmx_redirect("/login")


@protected.get("/")
def home():
    return RedirectResponse("/channels")


# ── Canais ───────────────────────────────────────────────────────────────────


@protected.get("/channels")
def channels_page(request: Request, db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(select(Channel).where(Channel.workspace_id == workspace(db).id)).all()
    return render(request, "channels.html", channels=rows, active="channels")


@protected.post("/channels", dependencies=[Depends(csrf_check)])
def channel_create(name: str = Form(..., max_length=120), kind: str = Form("baileys"), db: Session = Depends(get_db, scope="function")):
    kind = kind if kind in ("baileys", "external") else "baileys"
    ch = Channel(workspace_id=workspace(db).id, name=name.strip() or "WhatsApp", kind=kind,
                 status="connected" if kind == "external" else "disconnected")
    db.add(ch)
    db.flush()
    return htmx_redirect(f"/channels/{ch.id}")


def _channel_or_404(db: Session, channel_id: str) -> Channel:
    ch = db.get(Channel, channel_id)
    if not ch:
        raise HTTPException(404, "Canal não encontrado")
    return ch


def _state_partial(request: Request, db: Session, ch: Channel, sidecar: SidecarClient, action=None):
    qr, error = None, None
    try:
        state = (
            sidecar.start(ch.id)
            if action == "start"
            else sidecar.logout(ch.id)
            if action == "logout"
            else sidecar.state(ch.id)
        )
        ch.status = state.get("status", ch.status)
        ch.phone = state.get("phone") or (None if ch.status != "connected" else ch.phone)
        qr = state.get("qr")
    except SidecarError:
        error = "Não foi possível falar com o sidecar do WhatsApp. Ele está rodando?"
    return render(request, "_channel_state.html", ch=ch, qr=qr, error=error)


@protected.get("/channels/{channel_id}")
def channel_page(
    channel_id: str,
    request: Request,
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    ch = _channel_or_404(db, channel_id)
    return render(request, "channel.html", ch=ch, active="channels")


@protected.get("/channels/{channel_id}/state")
def channel_state(
    channel_id: str,
    request: Request,
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    return _state_partial(request, db, _channel_or_404(db, channel_id), sidecar)


@protected.post("/channels/{channel_id}/{action}", dependencies=[Depends(csrf_check)])
def channel_action(
    channel_id: str,
    action: str,
    request: Request,
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    if action not in ("start", "logout"):
        raise HTTPException(404)
    if _channel_or_404(db, channel_id).kind == "external":
        raise HTTPException(409, "Canal externo não usa QR code")
    return _state_partial(request, db, _channel_or_404(db, channel_id), sidecar, action)


# ── Inbox ────────────────────────────────────────────────────────────────────


def _conversations(db: Session) -> list[Conversation]:
    return list(
        db.scalars(
            select(Conversation)
            .where(Conversation.workspace_id == workspace(db).id,
                   Conversation.channel_id.not_in(select(Channel.id).where(Channel.kind == "sim")))
            .order_by(Conversation.last_message_at.desc())
            .limit(100)
        )
    )


@protected.get("/inbox")
def inbox_page(request: Request, db: Session = Depends(get_db, scope="function")):
    return render(request, "inbox.html", conversations=_conversations(db), conv=None, active="inbox")


@protected.get("/inbox/list")
def inbox_list(request: Request, current: str | None = None, db: Session = Depends(get_db, scope="function")):
    return render(request, "_conv_list.html", conversations=_conversations(db), current=current)


def _conv_or_404(db: Session, conv_id: str) -> Conversation:
    conv = db.get(Conversation, conv_id)
    if not conv or conv.workspace_id != workspace(db).id:
        raise HTTPException(404, "Conversa não encontrada")
    return conv


def _thread(request: Request, db: Session, conv: Conversation, error: str | None = None):
    conv.unread = 0
    msgs = db.scalars(
        select(Message).where(Message.conversation_id == conv.id).order_by(Message.created_at.desc()).limit(100)
    ).all()  # mais novas primeiro: o CSS usa column-reverse para ancorar no fim
    return render(request, "_messages.html", conv=conv, messages=msgs, error=error)


@protected.get("/inbox/{conv_id}")
def inbox_conversation(conv_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    conv = _conv_or_404(db, conv_id)
    conv.unread = 0
    return render(
        request, "inbox.html", conversations=_conversations(db), conv=conv, active="inbox"
    )


@protected.get("/inbox/{conv_id}/messages")
def inbox_messages(conv_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    return _thread(request, db, _conv_or_404(db, conv_id))


@protected.post("/inbox/{conv_id}/send", dependencies=[Depends(csrf_check)])
def inbox_send(
    conv_id: str,
    request: Request,
    text: str = Form(...),
    db: Session = Depends(get_db, scope="function"),
    sidecar: SidecarClient = Depends(get_sidecar),
):
    conv = _conv_or_404(db, conv_id)
    error = None
    if conv.mode == "bot":
        service.set_mode(db, conv, "human")  # quem responde pelo painel assume a conversa
    try:
        service.send_text(db, sidecar, conv, text, sender="painel")
    except service.SendError as e:
        error = str(e)
        db.commit()
    return _thread(request, db, conv, error)


# ── Chaves de API ────────────────────────────────────────────────────────────


@protected.get("/keys")
def keys_page(request: Request, db: Session = Depends(get_db, scope="function")):
    keys = db.scalars(
        select(ApiKey).where(ApiKey.workspace_id == workspace(db).id).order_by(ApiKey.created_at.desc())
    ).all()
    return render(request, "keys.html", keys=keys, new_key=None, active="keys")


@protected.post("/keys", dependencies=[Depends(csrf_check)])
def key_create(request: Request, name: str = Form(..., max_length=120), db: Session = Depends(get_db, scope="function")):
    ws = workspace(db)
    raw, prefix, digest = generate_api_key()
    db.add(ApiKey(workspace_id=ws.id, name=name.strip() or "Chave", prefix=prefix, key_hash=digest))
    db.flush()
    keys = db.scalars(select(ApiKey).where(ApiKey.workspace_id == ws.id).order_by(ApiKey.created_at.desc())).all()
    return render(request, "_keys_table.html", keys=keys, new_key=raw)


@protected.post("/keys/{key_id}/revoke", dependencies=[Depends(csrf_check)])
def key_revoke(key_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    ws = workspace(db)
    key = db.get(ApiKey, key_id)
    if not key or key.workspace_id != ws.id:
        raise HTTPException(404)
    key.revoked_at = key.revoked_at or utcnow()
    db.flush()
    keys = db.scalars(select(ApiKey).where(ApiKey.workspace_id == ws.id).order_by(ApiKey.created_at.desc())).all()
    return render(request, "_keys_table.html", keys=keys, new_key=None)
