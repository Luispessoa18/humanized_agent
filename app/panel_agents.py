"""Painel da Fase B: agentes, decisões, ferramentas, webhooks e aprovações."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import humanize, service, webhooks
from .api_agents import apply_agent, check_crm, check_flow, check_provider
from .ai.schedule import DAYS
from .deps import get_db, panel_auth
from .hosts import UrlNotAllowed, check_url, new_secret
from .models import (
    Agent, AgentRun, Channel, Conversation, Delivery, PendingAction, Tool, WebhookEndpoint,
    utcnow,
)
from .panel import csrf_check, htmx_redirect, render, workspace

router = APIRouter(include_in_schema=False, dependencies=[Depends(panel_auth)])

DAY_LABEL = {"mon": "Segunda", "tue": "Terça", "wed": "Quarta", "thu": "Quinta", "fri": "Sexta", "sat": "Sábado", "sun": "Domingo"}


def _agent_or_404(db: Session, agent_id: str) -> Agent:
    a = db.get(Agent, agent_id)
    if not a or a.workspace_id != workspace(db).id:
        raise HTTPException(404, "Agente não encontrado")
    return a


def _note(request: Request, text: str, ok: bool = True) -> HTMLResponse:
    return render(request, "_note.html", text=text, ok=ok)


# ── Agentes ──────────────────────────────────────────────────────────────────


PROVIDER_LABEL = {"anthropic": "Claude (Anthropic)", "openrouter": "OpenRouter", "9router": "9router", "local": "Modelo local"}


def _pkeys(db: Session) -> list[dict]:
    from .api_connections import PROVIDERS, provider_key_view
    from .models import ProviderKey

    rows = {r.provider: r for r in db.scalars(select(ProviderKey).where(ProviderKey.workspace_id == workspace(db).id))}
    return [{**provider_key_view(p, rows.get(p)), "label": PROVIDER_LABEL[p], "needs_url": p in ("9router", "local")}
            for p in PROVIDERS]


@router.get("/ai-keys")
def ai_keys_page(request: Request, db: Session = Depends(get_db, scope="function")):
    return render(request, "ai_keys.html", pkeys=_pkeys(db), active="aikeys")


@router.post("/provider-keys/{provider}", dependencies=[Depends(csrf_check)])
async def provider_key_save(provider: str, request: Request, db: Session = Depends(get_db, scope="function")):
    from urllib.parse import urlparse

    from .api_connections import ProviderKeyIn, save_provider_key

    f = await request.form()
    try:
        save_provider_key(db, request, workspace(db).id, provider,
                          ProviderKeyIn(credential=(f.get("credential") or "").strip() or None,
                                        base_url=(f.get("base_url") or None) if "base_url" in f else None,
                                        clear_credential=bool(f.get("clear_credential"))))
    except HTTPException as e:
        db.rollback()
        return _note(request, str(e.detail), ok=False)
    back = urlparse(request.headers.get("referer", "")).path
    return htmx_redirect(back if back.startswith("/") and not back.startswith("//") else "/ai-keys")


@router.post("/agents/seed/pagnow", dependencies=[Depends(csrf_check)])
def agent_seed_pagnow(request: Request, provider: str = Form("anthropic"), model: str = Form(""),
                      db: Session = Depends(get_db, scope="function")):
    """Cria o agente de exemplo (gateway de pagamentos). Idempotente: só cria o que falta."""
    from .seed_pagnow import DEFAULT_MODELS, PROVIDERS, seed

    if provider not in PROVIDERS:
        return _note(request, "Provedor inválido.", ok=False)
    try:
        out = seed(db, workspace(db).id, provider=provider, model=model.strip() or DEFAULT_MODELS[provider])
    except ValueError as e:
        db.rollback()
        return _note(request, str(e), ok=False)
    return htmx_redirect(f"/agents/{out['agent_id']}")


@router.get("/agents")
def agents_page(request: Request, db: Session = Depends(get_db, scope="function")):
    ws = workspace(db)
    agents = db.scalars(select(Agent).where(Agent.workspace_id == ws.id).order_by(Agent.created_at)).all()
    return render(request, "agents.html", agents=agents, active="agents")


@router.post("/agents", dependencies=[Depends(csrf_check)])
def agent_create(name: str = Form(..., max_length=120), db: Session = Depends(get_db, scope="function")):
    a = Agent(workspace_id=workspace(db).id, name=name.strip() or "Agente", provider="anthropic",
              humanization=humanize.effective(None), schedule={}, enabled=False)  # nasce desativado
    db.add(a)
    db.flush()
    return htmx_redirect(f"/agents/{a.id}")


@router.post("/agents/{agent_id}/toggle", dependencies=[Depends(csrf_check)])
def agent_toggle(agent_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    a = _agent_or_404(db, agent_id)
    a.enabled = not a.enabled
    db.flush()
    return render(request, "_agent_toggle.html", a=a)


@router.get("/agents/{agent_id}")
def agent_page(agent_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    a = _agent_or_404(db, agent_id)
    ws = workspace(db)
    tools = db.scalars(select(Tool).where(Tool.workspace_id == ws.id).order_by(Tool.name)).all()
    channels = db.scalars(select(Channel).where(Channel.workspace_id == ws.id)).all()
    sched = a.schedule or {}
    from .models import Connection, Flow

    flows_list = db.scalars(select(Flow).where(Flow.workspace_id == ws.id).order_by(Flow.name)).all()
    conns_list = db.scalars(select(Connection).where(Connection.workspace_id == ws.id).order_by(Connection.name)).all()
    return render(request, "agent_edit.html", a=a, tools=tools, channels=channels, sched=sched, days=DAYS,
                  flows_list=flows_list, conns_list=conns_list, crm=a.crm_context or {}, pkeys=_pkeys(db),
                  day_label=DAY_LABEL, hz=humanize.effective(a.humanization), active="agents")


@router.post("/agents/{agent_id}", dependencies=[Depends(csrf_check)])
async def agent_save(agent_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    a = _agent_or_404(db, agent_id)
    f = await request.form()
    hz = humanize.effective(a.humanization)

    def num(name: str, current: float) -> float:
        """Campo ausente ou vazio mantém o valor atual (0 é um valor válido e é respeitado)."""
        raw = f.get(name)
        return float(raw) if raw not in (None, "") else float(current)

    days = {}
    for d in DAYS:
        start, end = f.get(f"day_{d}_start", ""), f.get(f"day_{d}_end", "")
        if start and end:
            days[d] = [start, end]
    try:
        data = {
            "name": (f.get("name") or a.name).strip()[:120],
            "provider": f.get("provider") or a.provider,
            "model": (f.get("model") or a.model).strip()[:80],
            "credential_ref": (f.get("credential_ref") or "").strip() or None,
            "base_url": (f.get("base_url") or "").strip() or None,
            "system_prompt": (f.get("system_prompt") or "")[:8000],
            "personality": (f.get("personality") or "")[:2000],
            "handoff_message": (f.get("handoff_message") or a.handoff_message)[:500],
            "temperature": float(f.get("temperature") or 0.3),
            "max_tokens": int(f.get("max_tokens") or 1024),
            "allowed_tools": ["*"] if f.get("allowed_all") else f.getlist("allowed"),
            "humanization": {
                "wait_seconds": num("wait_seconds", hz["wait_seconds"]), "typing": bool(f.get("typing")),
                "chars_per_second": num("chars_per_second", hz["chars_per_second"]), "typing_jitter": num("typing_jitter", hz["typing_jitter"]),
                "min_typing_seconds": num("min_typing", hz["min_typing_seconds"]), "max_typing_seconds": num("max_typing", hz["max_typing_seconds"]),
                "max_balloons": int(num("max_balloons", hz["max_balloons"])),
                "read_delay": {"enabled": bool(f.get("read_enabled")), "idle_after_seconds": num("idle_after", hz["read_delay"]["idle_after_seconds"]),
                               "cold_min": num("cold_min", hz["read_delay"]["cold_min"]), "cold_max": num("cold_max", hz["read_delay"]["cold_max"]),
                               "warm_min": num("warm_min", hz["read_delay"]["warm_min"]), "warm_max": num("warm_max", hz["read_delay"]["warm_max"])}},
            "schedule": {"enabled": bool(f.get("sched_enabled")), "timezone": f.get("sched_tz") or "America/Sao_Paulo",
                         "days": days, "out_of_hours_message": f.get("sched_ooh") or ""},
        }
        if data["provider"] not in ("anthropic", "openrouter", "9router", "local", "fake") or not 0 <= data["temperature"] <= 1 \
                or not 64 <= data["max_tokens"] <= 4096:
            raise HTTPException(422, "Provedor, temperatura (0-1) ou limite de tokens inválido")
        fields = {}
        for line in (f.get("crm_fields") or "").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                if k.strip() and v.strip():
                    fields[k.strip()[:40]] = v.strip()[:120]
        data["flow_id"] = f.get("flow_id") or None
        data["crm_context"] = ({"connection": f.get("crm_connection"), "path": (f.get("crm_path") or "").strip(),
                                "fields": fields, "ttl_seconds": int(f.get("crm_ttl") or 300)}
                               if f.get("crm_connection") else {})
        check_flow(db, a.workspace_id, data["flow_id"])
        check_provider(db, a.workspace_id, data, a)
        check_crm(db, a.workspace_id, data)
        apply_agent(a, data, request)
        # canais que usam este agente
        chosen = set(f.getlist("channels"))
        for ch in db.scalars(select(Channel).where(Channel.workspace_id == a.workspace_id)):
            if ch.id in chosen:
                ch.agent_id = a.id
            elif ch.agent_id == a.id:
                ch.agent_id = None
    except (HTTPException, ValueError) as e:
        db.rollback()
        detail = e.detail if isinstance(e, HTTPException) else "Valor numérico inválido"
        return _note(request, str(detail), ok=False)
    return _note(request, "Salvo.")


@router.get("/agents/{agent_id}/decisions")
def agent_decisions(agent_id: str, request: Request, db: Session = Depends(get_db, scope="function")):
    a = _agent_or_404(db, agent_id)
    runs = db.scalars(select(AgentRun).where(AgentRun.agent_id == a.id).order_by(AgentRun.created_at.desc()).limit(50)).all()
    total = sum(r.cost_usd for r in runs)
    return render(request, "decisions.html", a=a, runs=runs, total=total, active="agents")


# ── Conversa: assumir / devolver à IA ────────────────────────────────────────


@router.post("/inbox/{conv_id}/mode", dependencies=[Depends(csrf_check)])
def conv_mode(conv_id: str, request: Request, mode: str = Form(...), db: Session = Depends(get_db, scope="function")):
    conv = db.get(Conversation, conv_id)
    if not conv or conv.workspace_id != workspace(db).id:
        raise HTTPException(404, "Conversa não encontrada")
    try:
        service.set_mode(db, conv, mode)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return htmx_redirect(f"/inbox/{conv.id}")


# ── Ferramentas ──────────────────────────────────────────────────────────────


@router.get("/tools")
def tools_page(request: Request, db: Session = Depends(get_db, scope="function")):
    tools = db.scalars(select(Tool).where(Tool.workspace_id == workspace(db).id).order_by(Tool.name)).all()
    return render(request, "tools.html", tools=tools, active="tools")


@router.post("/tools/{tool_id}/toggle", dependencies=[Depends(csrf_check)])
def tool_toggle(tool_id: str, db: Session = Depends(get_db, scope="function")):
    t = db.get(Tool, tool_id)
    if not t or t.workspace_id != workspace(db).id:
        raise HTTPException(404)
    t.enabled = not t.enabled
    return htmx_redirect("/tools")


# ── Webhooks ─────────────────────────────────────────────────────────────────


@router.get("/webhooks")
def webhooks_page(request: Request, db: Session = Depends(get_db, scope="function")):
    ws = workspace(db)
    eps = db.scalars(select(WebhookEndpoint).where(WebhookEndpoint.workspace_id == ws.id)).all()
    last = db.scalars(select(Delivery).where(Delivery.workspace_id == ws.id).order_by(Delivery.created_at.desc()).limit(20)).all()
    return render(request, "webhooks.html", endpoints=eps, deliveries=last, events=webhooks.EVENTS, new_secret=None,
                  error=None, active="webhooks")


@router.post("/webhooks", dependencies=[Depends(csrf_check)])
def webhook_create(request: Request, url: str = Form(..., max_length=500), db: Session = Depends(get_db, scope="function")):
    ws = workspace(db)
    error, secret = None, None
    try:
        check_url(url.strip(), allow_private=request.app.state.settings.allow_private_urls)
        w = WebhookEndpoint(workspace_id=ws.id, url=url.strip(), events=["*"], secret=new_secret("whsec"))
        db.add(w)
        db.flush()
        secret = w.secret
    except UrlNotAllowed as e:
        error = str(e)
    eps = db.scalars(select(WebhookEndpoint).where(WebhookEndpoint.workspace_id == ws.id)).all()
    last = db.scalars(select(Delivery).where(Delivery.workspace_id == ws.id).order_by(Delivery.created_at.desc()).limit(20)).all()
    return render(request, "_webhooks_body.html", endpoints=eps, deliveries=last, new_secret=secret, error=error)


@router.post("/webhooks/{wid}/toggle", dependencies=[Depends(csrf_check)])
def webhook_toggle(wid: str, db: Session = Depends(get_db, scope="function")):
    w = db.get(WebhookEndpoint, wid)
    if not w or w.workspace_id != workspace(db).id:
        raise HTTPException(404)
    w.enabled = not w.enabled
    return htmx_redirect("/webhooks")


# ── Aprovações ───────────────────────────────────────────────────────────────


@router.get("/approvals")
def approvals_page(request: Request, db: Session = Depends(get_db, scope="function")):
    ws = workspace(db)
    rows = db.scalars(select(PendingAction).where(PendingAction.workspace_id == ws.id)
                      .order_by(PendingAction.created_at.desc()).limit(50)).all()
    return render(request, "approvals.html", rows=rows, active="approvals")


@router.post("/approvals/{pid}/{decision}", dependencies=[Depends(csrf_check)])
def approval_decide(pid: str, decision: str, request: Request, db: Session = Depends(get_db, scope="function")):
    if decision not in ("approve", "reject"):
        raise HTTPException(404)
    pa = db.get(PendingAction, pid)
    if not pa or pa.workspace_id != workspace(db).id:
        raise HTTPException(404)
    try:
        request.app.state.engine.decide(db, pa, approve=decision == "approve", by="painel")
    except ValueError:
        pass  # já decidida em outra aba
    return htmx_redirect("/approvals")
