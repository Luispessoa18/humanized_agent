"""Recebe os eventos assinados do sidecar (conexão, mensagem, status)."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from . import service
from .deps import get_db
from .models import Channel
from .security import verify_signature

router = APIRouter(tags=["internal"])


@router.post("/internal/channel-events", include_in_schema=False)
async def channel_events(request: Request, db: Session = Depends(get_db, scope="function")):
    body = await request.body()
    # Mensagem com mídia traz o arquivo em base64 (até 16 MB → ~22 MB).
    if len(body) > 24 * 1024 * 1024:
        raise HTTPException(413, "Corpo muito grande")
    if not verify_signature(request.app.state.settings.sidecar_secret, body, request.headers.get("x-signature")):
        raise HTTPException(401, "Assinatura inválida")
    try:
        ev = json.loads(body)
    except ValueError:
        raise HTTPException(400, "JSON inválido") from None
    channel = db.get(Channel, str(ev.get("sessionId", "")))
    if not channel:
        raise HTTPException(404, "Canal desconhecido")
    kind = ev.get("type")
    if kind == "connection":
        service.ingest_connection(db, channel, ev)
    elif kind == "message":
        service.ingest_message(db, channel, ev, media_dir=request.app.state.settings.media_dir)
    elif kind == "status":
        service.ingest_status(db, channel, ev)
    return {"ok": True}
