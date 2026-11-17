"""Painel da Fase C: conexões (CRM), conhecimento por agente e fluxos."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import connectors, flows, graph, knowledge
from .api_connections import ConnectionIn, apply_connection, in_use, view as conn_view
from .deps import get_db, panel_auth
from .hosts import UrlNotAllowed, check_url
from .models import Agent, AgentRun, Connection, Flow, KnowledgeEntry, utcnow
from .panel import csrf_check, htmx_redirect, render, workspace
from .panel_agents import _agent_or_404, _note

from .panel import templates

templates.env.globals["trace_graph"] = graph.trace_graph

router = APIRouter(include_in_schema=False, dependencies=[Depends(panel_auth)])

SAMPLE_FLOW = {
    "name": "Triagem", "trigger": {"on": "first_message"}, "start": "menu",
    "nodes": {
        "menu": {"type": "menu", "text": "Olá, {{contact.first_name}}! Como posso ajudar?",
                 "options": [{"label": "Dúvidas", "next": "ia"}, {"label": "Falar com uma pessoa", "next": "pessoa"}]},
        "ia": {"type": "ai", "instructions": "Responda dúvidas com base no conhecimento aprovado."},
        "pessoa": {"type": "handoff", "message": "Já chamo alguém da equipe.", "reason": "Cliente pediu uma pessoa"},
    },
}


# ── Conexões ─────────────────────────────────────────────────────────────────


def _conns(db: Session) -> list[Connection]:
    return list(db.scalars(select(Connection).where(Connection.workspace_id == workspace(db).id).order_by(Connection.name)))


@router.get("/connections")
def connections_page(request: Request, db: Session = Depends(get_db, scope="function")):
    return render(request, "connections.html", conns=[conn_view(c) for c in _conns(db)], active="connections")


@router.post("/connections", dependencies=[Depends(csrf_check)])
async def connection_save(request: Request, db: Session = Depends(get_db, scope="function")):
    f = await request.form()
    name = (f.get("name") or "").strip().lower()
    headers = {}
    for line in (f.get("extra_headers") or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip()] = v.strip()
    try:
        import re

        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,59}", name):
            raise HTTPException(422, "Nome inválido: minúsculas, números, _ e -")
        body = ConnectionIn(base_url=(f.get("base_url") or "").strip(), auth_type=f.get("auth_type") or "bearer",
                            auth_name=(f.get("auth_name") or "").strip() or None,
                            credential=(f.get("credential") or "").strip() or None,
                            credential_ref=(f.get("credential_ref") or "").strip() or None,
                            clear_credential=bool(f.get("clear_credential")), extra_headers=headers,
                            enabled=bool(f.get("enabled", "on")))
        c = db.scalar(select(Connection).where(Connection.workspace_id == workspace(db).id, Connection.name == name))
        if not c:
            c = Connection(workspace_id=workspace(db).id, name=name, base_url=body.base_url)
            db.add(c)
        apply_connection(c, body, request)
        db.flush()
    except HTTPException as e:
        db.rollback()
        return _note(request, str(e.detail), ok=False)
    except ValueError:
        db.rollback()
        return _note(request, "Dados inválidos.", ok=False)
    return htmx_redirect("/connections")


@router.post("/connections/{name}/test", dependencies=[Depends(csrf_check)])
def connection_test(name: str, request: Request, path: str = Form("/"), db: Session = Depends(get_db, scope="function")):
    c = db.scalar(select(Connection).where(Connection.workspace_id == workspace(db).id, Connection.name == name))
    if not c:
        raise HTTPException(404)
    eng = request.app.state.engine
    import httpx

    try:
        _, url, headers, params, _ = connectors.build_request(c, connectors.secret_of(c, eng.vault),
                                                              {"method": "GET", "path": path or "/"},
                                                              {"args": {}, "contact": {}, "conversation": {}})
        check_url(url, allow_private=request.app.state.settings.allow_private_urls)
        client = eng.host_client or httpx.Client(timeout=10, follow_redirects=False)
        try:
            r = client.request("GET", url, headers=headers, params=params or None)
        finally:
            if eng.host_client is None:
                client.close()
        if r.status_code in (401, 403):
            return _note(request, f"O sistema respondeu {r.status_code}: confira a chave.", ok=False)
        return _note(request, f"O sistema respondeu {r.status_code}.", ok=r.status_code < 400)
    except (connectors.ConnectorError, UrlNotAllowed) as e:
        return _note(request, str(e)[:150], ok=False)
    except httpx.HTTPError:
        return _note(request, "Não foi possível conectar.", ok=False)


@router.post("/connections/{name}/delete", dependencies=[Depends(csrf_check)])
def connection_delete(name: str, request: Request, db: Session = Depends(get_db, scope="function")):
    c = db.scalar(select(Connection).where(Connection.workspace_id == workspace(db).id, Connection.name == name))
    if not c:
        raise HTTPException(404)
    users = in_use(db, c.workspace_id, name)
    if users:
        return _note(request, "Em uso por: " + ", ".join(users), ok=False)
    db.delete(c)
    return htmx_redirect("/connections")


# ── Conhecimento por agente ──────────────────────────────────────────────────


def _entry_or_404(db: Session, eid: str) -> KnowledgeEntry:
    e = db.get(KnowledgeEntry, eid)
    if not e or e.workspace_id != workspace(db).id:
        raise HTTPException(404, "Conhecimento não encontrado")
    return e


@router.get("/agents/{agent_id}/knowledge")
def knowledge_page(agent_id: str, request: Request, title: str = "", db: Session = Depends(get_db, scope="function")):
    a = _agent_or_404(db, agent_id)
    entries = db.scalars(select(KnowledgeEntry).where(KnowledgeEntry.agent_id == a.id)
                         .order_by(KnowledgeEntry.created_at.desc())).all()
    runs = db.scalars(select(AgentRun).where(AgentRun.agent_id == a.id).order_by(AgentRun.created_at.desc()).limit(100)).all()
    gaps, seen = [], set()
    for r in runs:  # perguntas em que a IA não encontrou conhecimento aprovado
        k = next((s for s in (r.trace or []) if s.get("step") == "knowledge"), None)
        q = (r.input_preview or "").strip()
        if k is not None and not k.get("hits") and q and q.lower() not in seen and r.status in ("ok", "handoff"):
            seen.add(q.lower())
            gaps.append(q[:200])
    return render(request, "knowledge.html", a=a, drafts=[e for e in entries if e.status == "draft"],
                  approved=[e for e in entries if e.status == "approved"], archived=[e for e in entries if e.status == "archived"],
                  gaps=gaps[:12], prefill=title[:200], active="agents")


@router.post("/agents/{agent_id}/knowledge", dependencies=[Depends(csrf_check)])
def knowledge_create(agent_id: str, title: str = Form(..., max_length=200), answer: str = Form(..., max_length=4000),
                     keywords: str = Form("", max_length=300), db: Session = Depends(get_db, scope="function")):
    a = _agent_or_404(db, agent_id)
    # Escrito por uma pessoa no painel = já aprovado por ela.
    db.add(KnowledgeEntry(workspace_id=a.workspace_id, agent_id=a.id, title=title.strip(), answer=answer.strip(),
                          keywords=keywords.strip(), status="approved", source="manual", created_by="painel",
                          approved_by="painel", approved_at=utcnow()))
    return htmx_redirect(f"/agents/{a.id}/knowledge")


@router.post("/agents/{agent_id}/knowledge/test", dependencies=[Depends(csrf_check)])
def knowledge_test(agent_id: str, request: Request, query: str = Form(..., max_length=500), db: Session = Depends(get_db, scope="function")):
    a = _agent_or_404(db, agent_id)
    hits = knowledge.search(db, a.id, query)
    return render(request, "_knowledge_hits.html", hits=hits)


@router.post("/knowledge/{eid}/{action}", dependencies=[Depends(csrf_check)])
def knowledge_action(eid: str, action: str, db: Session = Depends(get_db, scope="function")):
    e = _entry_or_404(db, eid)
    if action == "approve":
        e.status, e.approved_by, e.approved_at = "approved", "painel", utcnow()
    elif action == "archive":
        e.status = "archived"
    elif action == "restore":
        e.status = "draft"
    else:
        raise HTTPException(404)
    return htmx_redirect(f"/agents/{e.agent_id}/knowledge")


@router.post("/knowledge/{eid}", dependencies=[Depends(csrf_check)])
def knowledge_edit(eid: str, title: str = Form(..., max_length=200), answer: str = Form(..., max_length=4000),
                   keywords: str = Form("", max_length=300), db: Session = Depends(get_db, scope="function")):
    e = _entry_or_404(db, eid)
    e.title, e.answer, e.keywords = title.strip(), answer.strip(), keywords.strip()
    if e.status == "approved":  # editar um rascunho não o aprova
        e.approved_by, e.approved_at = "painel", utcnow()
    return htmx_redirect(f"/agents/{e.agent_id}/knowledge")


# ── Fluxos ───────────────────────────────────────────────────────────────────


def _flow_or_404(db: Session, fid: str) -> Flow:
    f = db.get(Flow, fid)
    if not f or f.workspace_id != workspace(db).id:
        raise HTTPException(404, "Fluxo não encontrado")
    return f


@router.get("/flows")
def flows_page(request: Request, db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(select(Flow).where(Flow.workspace_id == workspace(db).id).order_by(Flow.name)).all()
    users = {f.id: [a.name for a in db.scalars(select(Agent).where(Agent.flow_id == f.id))] for f in rows}
    return render(request, "flows.html", rows=rows, users=users, active="flows")


@router.post("/flows", dependencies=[Depends(csrf_check)])
def flow_create(request: Request, name: str = Form(..., max_length=80), db: Session = Depends(get_db, scope="function")):
    ws = workspace(db)
    name = name.strip() or "Fluxo"
    if db.scalar(select(Flow.id).where(Flow.workspace_id == ws.id, Flow.name == name)):
        return _note(request, "Já existe um fluxo com esse nome.", ok=False)
    f = Flow(workspace_id=ws.id, name=name, definition=flows.validate(SAMPLE_FLOW))
    db.add(f)
    db.flush()
    return htmx_redirect(f"/flows/{f.id}")


def _flow_view(request: Request, f: Flow, text: str | None = None, error: str | None = None):
    defn_text = text if text is not None else json.dumps(f.definition, ensure_ascii=False, indent=2)
    svg = ""
    try:
        d = flows.validate(f.definition)
        nodes, edges = flows.graph_of(d)
        svg = graph.render(nodes, edges, d["start"])
    except flows.FlowError:
        pass
    return render(request, "flow_edit.html", f=f, text=defn_text, error=error, svg=svg, active="flows")


@router.get("/flows/{fid}")
def flow_page(fid: str, request: Request, db: Session = Depends(get_db, scope="function")):
    return _flow_view(request, _flow_or_404(db, fid))


@router.post("/flows/{fid}", dependencies=[Depends(csrf_check)])
def flow_save(fid: str, request: Request, definition: str = Form(..., max_length=60000), db: Session = Depends(get_db, scope="function")):
    f = _flow_or_404(db, fid)
    try:
        f.definition = flows.validate(json.loads(definition))
    except json.JSONDecodeError as e:
        db.rollback()
        return _note(request, f"JSON inválido (linha {e.lineno}): {e.msg}", ok=False)
    except flows.FlowError as e:
        db.rollback()
        return _note(request, str(e), ok=False)
    return htmx_redirect(f"/flows/{f.id}")


@router.post("/flows/{fid}/delete", dependencies=[Depends(csrf_check)])
def flow_delete(fid: str, db: Session = Depends(get_db, scope="function")):
    f = _flow_or_404(db, fid)
    for a in db.scalars(select(Agent).where(Agent.flow_id == f.id)):
        a.flow_id = None
    db.delete(f)
    return htmx_redirect("/flows")
