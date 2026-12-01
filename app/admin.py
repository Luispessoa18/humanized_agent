"""Administração da plataforma (Hidrachat): visão de TODOS os clientes (workspaces).

Duas portas:
- API `/admin/v1` com a chave mestra `WA_ADMIN_API_KEY` (Bearer): o sistema que revende o Hidrachat
  (ex.: portal do incorporador) cria clientes, gera e revoga chaves e lê o consumo.
- Painel `/admin` (login do administrador): clientes, agentes, requisições, tokens e custo.

Custo: tokens × preço por 1M do modelo. O preço vem de `model_prices` (editável no painel); sem ele,
da tabela embutida em ai/providers.py; sem nenhum dos dois, vale o custo gravado no turno.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from .ai.providers import PRICES_PER_MTOK
from .deps import get_db, panel_auth
from .models import (
    Agent, AgentRun, ApiKey, ApiRequest, Channel, Conversation, Message, ModelPrice, Workspace, utcnow,
)
from .panel import csrf_check, htmx_redirect, render
from .security import generate_api_key, same_secret

# ── Consumo ──────────────────────────────────────────────────────────────────


def price_table(db: Session) -> dict[str, tuple[float, float]]:
    table = dict(PRICES_PER_MTOK)
    for p in db.scalars(select(ModelPrice)).all():
        table[p.model] = (p.input_per_mtok, p.output_per_mtok)
    return table


def _since(days: int) -> datetime:
    return utcnow() - timedelta(days=days)


def usage_rows(db: Session, *, since: datetime, workspace_id: str | None = None) -> list[dict]:
    """Consumo agrupado por cliente × agente × modelo desde `since`."""
    model = func.coalesce(AgentRun.model, Agent.model)
    q = (select(AgentRun.workspace_id, AgentRun.agent_id, Agent.name, model.label("model"),
                func.count(AgentRun.id), func.sum(AgentRun.input_tokens), func.sum(AgentRun.output_tokens),
                func.sum(AgentRun.cost_usd),
                func.sum(case((AgentRun.status == "error", 1), else_=0)),
                func.sum(case((AgentRun.status == "handoff", 1), else_=0)))
         .join(Agent, Agent.id == AgentRun.agent_id)
         .where(AgentRun.created_at >= since)
         .group_by(AgentRun.workspace_id, AgentRun.agent_id, Agent.name, model))
    if workspace_id:
        q = q.where(AgentRun.workspace_id == workspace_id)
    prices = price_table(db)
    out = []
    for ws_id, agent_id, agent_name, mdl, runs, tin, tout, stored, errors, handoffs in db.execute(q).all():
        tin, tout = int(tin or 0), int(tout or 0)
        if mdl in prices:
            pin, pout = prices[mdl]
            cost = tin / 1e6 * pin + tout / 1e6 * pout
        else:
            cost = float(stored or 0)
        out.append({"workspace_id": ws_id, "agent_id": agent_id, "agent": agent_name, "model": mdl or "—",
                    "runs": int(runs or 0), "input_tokens": tin, "output_tokens": tout, "cost_usd": round(cost, 6),
                    "errors": int(errors or 0), "handoffs": int(handoffs or 0), "priced": mdl in prices})
    return out


def daily_usage(db: Session, *, days: int, tz: str, workspace_id: str | None = None) -> list[dict]:
    """Tokens e custo por dia (no fuso do painel), do mais antigo ao mais novo, com dias vazios."""
    zone = ZoneInfo(tz)
    q = (select(AgentRun.created_at, func.coalesce(AgentRun.model, Agent.model), AgentRun.input_tokens,
                AgentRun.output_tokens, AgentRun.cost_usd)
         .join(Agent, Agent.id == AgentRun.agent_id).where(AgentRun.created_at >= _since(days)))
    if workspace_id:
        q = q.where(AgentRun.workspace_id == workspace_id)
    prices = price_table(db)
    acc: dict[str, dict] = defaultdict(lambda: {"tokens": 0, "cost": 0.0, "runs": 0})
    for at, mdl, tin, tout, stored in db.execute(q).all():
        at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        day = at.astimezone(zone).strftime("%Y-%m-%d")
        if mdl in prices:
            pin, pout = prices[mdl]
            cost = (tin or 0) / 1e6 * pin + (tout or 0) / 1e6 * pout
        else:
            cost = float(stored or 0)
        acc[day]["tokens"] += (tin or 0) + (tout or 0)
        acc[day]["cost"] += cost
        acc[day]["runs"] += 1
    today = utcnow().astimezone(zone).date()
    return [{"day": d.strftime("%Y-%m-%d"), "label": d.strftime("%d/%m"), **acc[d.strftime("%Y-%m-%d")]}
            for d in (today - timedelta(days=i) for i in range(days - 1, -1, -1))]


def totals(rows: list[dict]) -> dict:
    t = {"runs": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "errors": 0, "handoffs": 0}
    for r in rows:
        for k in t:
            t[k] += r[k]
    t["cost_usd"] = round(t["cost_usd"], 6)
    return t


def workspace_summary(db: Session, days: int) -> list[dict]:
    """Uma linha por cliente: agentes, canais, conversas, mensagens, requisições e consumo no período."""
    since = _since(days)
    usage = defaultdict(list)
    for r in usage_rows(db, since=since):
        usage[r["workspace_id"]].append(r)

    def count_by(col, *where):  # noqa: ANN001, ANN202
        return dict(db.execute(select(col, func.count()).where(*where).group_by(col)).all())

    agents = count_by(Agent.workspace_id)
    agents_on = count_by(Agent.workspace_id, Agent.enabled.is_(True))
    channels = count_by(Channel.workspace_id)
    convs = count_by(Conversation.workspace_id, Conversation.last_message_at >= since)
    msgs_in = count_by(Message.workspace_id, Message.created_at >= since, Message.direction == "in")
    msgs_out = count_by(Message.workspace_id, Message.created_at >= since, Message.direction == "out")
    reqs = count_by(ApiRequest.workspace_id, ApiRequest.created_at >= since)
    req_err = count_by(ApiRequest.workspace_id, ApiRequest.created_at >= since, ApiRequest.status >= 500)
    last_req = dict(db.execute(select(ApiRequest.workspace_id, func.max(ApiRequest.created_at))
                               .group_by(ApiRequest.workspace_id)).all())
    out = []
    for ws in db.scalars(select(Workspace).order_by(Workspace.created_at)).all():
        t = totals(usage.get(ws.id, []))
        out.append({"ws": ws, "agents": agents.get(ws.id, 0), "agents_on": agents_on.get(ws.id, 0),
                    "channels": channels.get(ws.id, 0), "conversations": convs.get(ws.id, 0),
                    "msgs_in": msgs_in.get(ws.id, 0), "msgs_out": msgs_out.get(ws.id, 0),
                    "requests": reqs.get(ws.id, 0), "request_errors": req_err.get(ws.id, 0),
                    "last_request": last_req.get(ws.id), **t})
    return out


# ── API de administração (/admin/v1) ─────────────────────────────────────────


def admin_key_auth(request: Request, authorization: str | None = Header(default=None)) -> None:
    expected = request.app.state.settings.admin_api_key
    if not expected:
        raise HTTPException(503, "API de administração desligada (WA_ADMIN_API_KEY não definida)")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token or not same_secret(token.strip(), expected):
        raise HTTPException(401, "Chave de administração inválida")
    request.state.api_key_prefix = "admin"


api = APIRouter(prefix="/admin/v1", include_in_schema=False, dependencies=[Depends(admin_key_auth)])


class WorkspaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    external_ref: str | None = Field(default=None, max_length=120, pattern=r"^[A-Za-z0-9_.:-]{1,120}$")
    key_name: str = Field(default="Chave principal", max_length=120)


class WorkspacePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    active: bool | None = None


class KeyIn(BaseModel):
    name: str = Field(default="Chave", min_length=1, max_length=120)


def _ws_out(ws: Workspace) -> dict:
    return {"id": ws.id, "name": ws.name, "external_ref": ws.external_ref, "active": ws.active,
            "created_at": ws.created_at.isoformat() if ws.created_at else None}


def _get_ws(db: Session, ws_id: str) -> Workspace:
    ws = db.get(Workspace, ws_id)
    if not ws:
        raise HTTPException(404, "Cliente não encontrado")
    return ws


@api.get("/workspaces")
def api_list(db: Session = Depends(get_db, scope="function"), external_ref: str | None = None):
    q = select(Workspace).order_by(Workspace.created_at)
    if external_ref:
        q = q.where(Workspace.external_ref == external_ref)
    return {"data": [_ws_out(w) for w in db.scalars(q).all()]}


@api.post("/workspaces", status_code=201)
def api_create(body: WorkspaceIn, db: Session = Depends(get_db, scope="function")):
    """Cria o cliente e a primeira chave de API. A chave aparece só nesta resposta."""
    if body.external_ref and db.scalar(select(Workspace.id).where(Workspace.external_ref == body.external_ref)):
        raise HTTPException(409, "Já existe um cliente com esse external_ref")
    ws = Workspace(name=body.name.strip(), external_ref=body.external_ref)
    db.add(ws)
    db.flush()
    raw, prefix, digest = generate_api_key()
    db.add(ApiKey(workspace_id=ws.id, name=body.key_name.strip() or "Chave principal", prefix=prefix, key_hash=digest))
    return {"workspace": _ws_out(ws), "api_key": raw}


@api.get("/workspaces/{ws_id}")
def api_get(ws_id: str, db: Session = Depends(get_db, scope="function")):
    return _ws_out(_get_ws(db, ws_id))


@api.patch("/workspaces/{ws_id}")
def api_patch(ws_id: str, body: WorkspacePatch, db: Session = Depends(get_db, scope="function")):
    ws = _get_ws(db, ws_id)
    if body.name is not None:
        ws.name = body.name.strip()
    if body.active is not None:
        ws.active = body.active
    return _ws_out(ws)


@api.get("/workspaces/{ws_id}/keys")
def api_keys(ws_id: str, db: Session = Depends(get_db, scope="function")):
    _get_ws(db, ws_id)
    rows = db.scalars(select(ApiKey).where(ApiKey.workspace_id == ws_id).order_by(ApiKey.created_at)).all()
    return {"data": [{"id": k.id, "name": k.name, "prefix": k.prefix, "revoked": k.revoked_at is not None,
                      "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None} for k in rows]}


@api.post("/workspaces/{ws_id}/keys", status_code=201)
def api_key_create(ws_id: str, body: KeyIn, db: Session = Depends(get_db, scope="function")):
    _get_ws(db, ws_id)
    raw, prefix, digest = generate_api_key()
    k = ApiKey(workspace_id=ws_id, name=body.name.strip(), prefix=prefix, key_hash=digest)
    db.add(k)
    db.flush()
    return {"id": k.id, "prefix": prefix, "api_key": raw}


@api.post("/workspaces/{ws_id}/keys/{key_id}/revoke")
def api_key_revoke(ws_id: str, key_id: str, db: Session = Depends(get_db, scope="function")):
    k = db.get(ApiKey, key_id)
    if not k or k.workspace_id != ws_id:
        raise HTTPException(404, "Chave não encontrada")
    k.revoked_at = k.revoked_at or utcnow()
    return {"id": k.id, "revoked": True}


@api.get("/usage")
def api_usage(db: Session = Depends(get_db, scope="function"), days: int = Query(30, ge=1, le=366),
              workspace_id: str | None = None):
    """Consumo por cliente × agente × modelo nos últimos `days` dias (custo estimado em USD)."""
    rows = usage_rows(db, since=_since(days), workspace_id=workspace_id)
    return {"days": days, "totals": totals(rows), "data": rows}


# ── Painel /admin ────────────────────────────────────────────────────────────

panel = APIRouter(prefix="/admin", include_in_schema=False, dependencies=[Depends(panel_auth)])
PERIODS = {1: "24 horas", 7: "7 dias", 30: "30 dias", 90: "90 dias"}


def _period(days: int) -> int:
    return days if days in PERIODS else 30


@panel.get("")
def overview(request: Request, days: int = 30, db: Session = Depends(get_db, scope="function")):
    days = _period(days)
    tz = request.app.state.settings.timezone
    clients = workspace_summary(db, days)
    rows = usage_rows(db, since=_since(days))
    t = totals(rows)
    series = daily_usage(db, days=min(max(days, 7), 90), tz=tz)
    peak = max((d["cost"] for d in series), default=0) or 1
    peak_tokens = max((d["tokens"] for d in series), default=0) or 1
    since = _since(days)
    req_total = db.scalar(select(func.count()).select_from(ApiRequest).where(ApiRequest.created_at >= since)) or 0
    req_err = db.scalar(select(func.count()).select_from(ApiRequest)
                        .where(ApiRequest.created_at >= since, ApiRequest.status >= 400)) or 0
    by_model: dict[str, dict] = {}
    for r in rows:
        m = by_model.setdefault(r["model"], {"model": r["model"], "runs": 0, "tokens": 0, "cost_usd": 0.0, "priced": r["priced"]})
        m["runs"] += r["runs"]
        m["tokens"] += r["input_tokens"] + r["output_tokens"]
        m["cost_usd"] += r["cost_usd"]
    return render(request, "admin/overview.html", active="overview", days=days, periods=PERIODS, t=t,
                  clients=clients, series=series, peak=peak, peak_tokens=peak_tokens, req_total=req_total,
                  req_err=req_err, models=sorted(by_model.values(), key=lambda m: -m["cost_usd"]),
                  active_clients=sum(1 for c in clients if c["ws"].active))


@panel.get("/clientes")
def clients_page(request: Request, days: int = 30, db: Session = Depends(get_db, scope="function")):
    days = _period(days)
    return render(request, "admin/clients.html", active="clients", days=days, periods=PERIODS,
                  clients=workspace_summary(db, days), new_key=None)


@panel.post("/clientes", dependencies=[Depends(csrf_check)])
def client_create(request: Request, name: str = Form(..., max_length=120), external_ref: str = Form("", max_length=120),
                  db: Session = Depends(get_db, scope="function")):
    ref = external_ref.strip() or None
    if ref and db.scalar(select(Workspace.id).where(Workspace.external_ref == ref)):
        return render(request, "admin/_note.html", error="Já existe um cliente com essa referência.")
    ws = Workspace(name=name.strip() or "Cliente", external_ref=ref)
    db.add(ws)
    db.flush()
    raw, prefix, digest = generate_api_key()
    db.add(ApiKey(workspace_id=ws.id, name="Chave principal", prefix=prefix, key_hash=digest))
    return render(request, "admin/_note.html", ws=ws, new_key=raw)


@panel.get("/clientes/{ws_id}")
def client_page(ws_id: str, request: Request, days: int = 30, db: Session = Depends(get_db, scope="function")):
    days = _period(days)
    ws = _get_ws(db, ws_id)
    rows = usage_rows(db, since=_since(days), workspace_id=ws_id)
    agents = db.scalars(select(Agent).where(Agent.workspace_id == ws_id).order_by(Agent.created_at)).all()
    channels = db.scalars(select(Channel).where(Channel.workspace_id == ws_id).order_by(Channel.created_at)).all()
    keys = db.scalars(select(ApiKey).where(ApiKey.workspace_id == ws_id).order_by(ApiKey.created_at.desc())).all()
    series = daily_usage(db, days=min(max(days, 7), 90), tz=request.app.state.settings.timezone, workspace_id=ws_id)
    reqs = db.scalars(select(ApiRequest).where(ApiRequest.workspace_id == ws_id)
                      .order_by(ApiRequest.id.desc()).limit(25)).all()
    return render(request, "admin/client.html", active="clients", ws=ws, days=days, periods=PERIODS,
                  rows=rows, t=totals(rows), agents=agents, channels=channels, keys=keys, series=series,
                  peak=max((d["cost"] for d in series), default=0) or 1, reqs=reqs, new_key=None)


@panel.post("/clientes/{ws_id}/status", dependencies=[Depends(csrf_check)])
def client_status(ws_id: str, db: Session = Depends(get_db, scope="function")):
    ws = _get_ws(db, ws_id)
    ws.active = not ws.active
    return htmx_redirect(f"/admin/clientes/{ws_id}")


@panel.post("/clientes/{ws_id}/chaves", dependencies=[Depends(csrf_check)])
def client_key(ws_id: str, request: Request, name: str = Form("Chave", max_length=120),
               db: Session = Depends(get_db, scope="function")):
    ws = _get_ws(db, ws_id)
    raw, prefix, digest = generate_api_key()
    db.add(ApiKey(workspace_id=ws_id, name=name.strip() or "Chave", prefix=prefix, key_hash=digest))
    return render(request, "admin/_note.html", ws=ws, new_key=raw)


@panel.post("/clientes/{ws_id}/chaves/{key_id}/revogar", dependencies=[Depends(csrf_check)])
def client_key_revoke(ws_id: str, key_id: str, db: Session = Depends(get_db, scope="function")):
    k = db.get(ApiKey, key_id)
    if not k or k.workspace_id != ws_id:
        raise HTTPException(404)
    k.revoked_at = k.revoked_at or utcnow()
    return htmx_redirect(f"/admin/clientes/{ws_id}")


@panel.get("/agentes")
def agents_page(request: Request, days: int = 30, db: Session = Depends(get_db, scope="function")):
    days = _period(days)
    usage = defaultdict(list)
    for r in usage_rows(db, since=_since(days)):
        usage[r["agent_id"]].append(r)
    names = dict(db.execute(select(Workspace.id, Workspace.name)).all())
    agents = []
    for a in db.scalars(select(Agent).order_by(Agent.workspace_id, Agent.created_at)).all():
        agents.append({"a": a, "client": names.get(a.workspace_id, "?"), **totals(usage.get(a.id, []))})
    agents.sort(key=lambda x: -x["cost_usd"])
    return render(request, "admin/agents.html", active="agents", days=days, periods=PERIODS, agents=agents)


@panel.get("/requisicoes")
def requests_page(request: Request, ws: str = "", status: str = "", route: str = "", page: int = 1,
                  db: Session = Depends(get_db, scope="function")):
    per = 100
    page = max(page, 1)
    q = select(ApiRequest)
    if ws:
        q = q.where(ApiRequest.workspace_id == ws)
    if status == "ok":
        q = q.where(ApiRequest.status < 400)
    elif status == "4xx":
        q = q.where(ApiRequest.status >= 400, ApiRequest.status < 500)
    elif status == "5xx":
        q = q.where(ApiRequest.status >= 500)
    if route:
        q = q.where(ApiRequest.route.contains(route[:100]))
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = db.scalars(q.order_by(ApiRequest.id.desc()).offset((page - 1) * per).limit(per)).all()
    names = dict(db.execute(select(Workspace.id, Workspace.name)).all())
    top = db.execute(select(ApiRequest.route, ApiRequest.method, func.count(), func.avg(ApiRequest.duration_ms))
                     .where(ApiRequest.created_at >= _since(7))
                     .group_by(ApiRequest.route, ApiRequest.method).order_by(func.count().desc()).limit(10)).all()
    return render(request, "admin/requests.html", active="requests", reqs=rows, names=names, total=total,
                  page=page, pages=max(1, -(-total // per)), f={"ws": ws, "status": status, "route": route}, top=top)


@panel.get("/precos")
def prices_page(request: Request, db: Session = Depends(get_db, scope="function")):
    custom = {p.model: p for p in db.scalars(select(ModelPrice)).all()}
    used = [m for (m,) in db.execute(select(func.coalesce(AgentRun.model, Agent.model))
                                     .join(Agent, Agent.id == AgentRun.agent_id).distinct()).all() if m]
    configured = [m for (m,) in db.execute(select(Agent.model).distinct()).all() if m]
    models = sorted(set(used) | set(configured) | set(custom) | set(PRICES_PER_MTOK))
    rows = []
    for m in models:
        if m in custom:
            pin, pout, src = custom[m].input_per_mtok, custom[m].output_per_mtok, "painel"
        elif m in PRICES_PER_MTOK:
            (pin, pout), src = PRICES_PER_MTOK[m], "padrão"
        else:
            pin = pout = None
            src = "sem preço"
        rows.append({"model": m, "in": pin, "out": pout, "src": src, "used": m in used})
    return render(request, "admin/prices.html", active="prices", rows=rows)


@panel.post("/precos", dependencies=[Depends(csrf_check)])
def price_save(model: str = Form(..., min_length=1, max_length=80), input_per_mtok: float = Form(..., ge=0, le=10000),
               output_per_mtok: float = Form(..., ge=0, le=10000), db: Session = Depends(get_db, scope="function")):
    row = db.get(ModelPrice, model.strip())
    if row is None:
        row = ModelPrice(model=model.strip())
        db.add(row)
    row.input_per_mtok, row.output_per_mtok, row.updated_at = input_per_mtok, output_per_mtok, utcnow()
    return htmx_redirect("/admin/precos")


# ── Filtros de template ─────────────────────────────────────────────────────


def _num(value) -> str:  # noqa: ANN001
    try:
        return f"{int(value or 0):,}".replace(",", ".")
    except (TypeError, ValueError):
        return "0"


def _usd(value) -> str:  # noqa: ANN001
    v = float(value or 0)
    if v == 0:
        return "US$ 0"
    if v < 0.01:
        return f"US$ {v:.4f}".replace(".", ",")
    return ("US$ " + f"{v:,.2f}").replace(",", "X").replace(".", ",").replace("X", ".")


def _install_filters() -> None:
    from .panel import templates

    templates.env.filters["num"] = _num
    templates.env.filters["usd"] = _usd


_install_filters()
