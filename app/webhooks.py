"""Eventos de saída para o hospedeiro. `emit` só grava (na mesma transação do fato); o worker entrega
com reenvio. Assim um fato nunca se perde por falha de rede e nunca é anunciado sem ter ocorrido."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .hosts import UrlNotAllowed, post_signed
from .models import Delivery, WebhookEndpoint, new_id, utcnow

EVENTS = ("message.received", "message.send", "conversation.handoff", "pending_action.created", "pending_action.decided", "channel.status")
BACKOFF = [timedelta(seconds=30), timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=3)]
MAX_ATTEMPTS = len(BACKOFF) + 1


def emit(db: Session, workspace_id: str, event: str, data: dict) -> int:
    """Enfileira o evento para cada endpoint ativo que o assina. Devolve quantos."""
    endpoints = db.scalars(
        select(WebhookEndpoint).where(WebhookEndpoint.workspace_id == workspace_id, WebhookEndpoint.enabled.is_(True))
    ).all()
    n = 0
    for ep in endpoints:
        if "*" not in ep.events and event not in ep.events:
            continue
        did = new_id()
        db.add(Delivery(id=did, workspace_id=workspace_id, endpoint_id=ep.id, event=event,
                        payload={"id": did, "event": event, "created_at": utcnow().isoformat(),
                                 "workspace_id": workspace_id, "data": data}))
        n += 1
    return n


def deliver_due(db: Session, *, allow_private: bool, now: datetime | None = None,
                client: httpx.Client | None = None, limit: int = 20) -> int:
    """Tenta as entregas vencidas. Sucesso = resposta 2xx. Devolve quantas foram entregues."""
    now = now or utcnow()
    rows = db.scalars(
        select(Delivery).where(Delivery.status == "pending", Delivery.next_attempt_at <= now)
        .order_by(Delivery.next_attempt_at).limit(limit)
    ).all()
    done = 0
    for d in rows:
        ep = db.get(WebhookEndpoint, d.endpoint_id)
        d.attempts += 1
        error: str | None = None
        if not ep or not ep.enabled:
            error = "endpoint removido ou desativado"
            d.status = "failed"
        else:
            try:
                r = post_signed(ep.url, ep.secret, d.payload, allow_private=allow_private, client=client,
                                headers={"x-wa-event": d.event, "x-wa-delivery": d.id})
                if 200 <= r.status_code < 300:
                    d.status, d.last_error = "done", None
                    done += 1
                    continue
                error = f"HTTP {r.status_code}"
            except UrlNotAllowed as e:
                error, d.status = str(e), "failed"  # política: não adianta reenviar
            except httpx.HTTPError as e:
                error = type(e).__name__
        d.last_error = (error or "")[:300]
        if d.status != "failed":
            if d.attempts >= MAX_ATTEMPTS:
                d.status = "failed"
            else:
                d.next_attempt_at = now + BACKOFF[d.attempts - 1]
    return done
