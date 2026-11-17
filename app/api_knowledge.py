"""API v1: base de conhecimento por agente e fluxos."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import flows, knowledge
from .api_agents import _own_agent
from .deps import api_key_auth, get_db
from .models import ApiKey, Flow, KnowledgeEntry, utcnow

router = APIRouter(prefix="/v1", tags=["v1"])

REF = r"^[A-Za-z0-9_.:/#-]{1,120}$"


class KnowledgeIn(BaseModel):
    title: str = Field(min_length=1, max_length=200, description="Assunto, como o cliente perguntaria")
    answer: str = Field(min_length=1, max_length=4000, description="A resposta correta")
    keywords: str = Field(default="", max_length=300, description="Palavras que o cliente usa (ajuda a busca)")
    ref: str | None = Field(default=None, pattern=REF, description="Id no seu sistema; permite atualizar sem duplicar")
    approve: bool = Field(default=False, description="true = já entra aprovado e a IA passa a usar; false = rascunho")


class KnowledgeUpsert(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    answer: str = Field(min_length=1, max_length=4000)
    keywords: str = Field(default="", max_length=300)
    approve: bool = False


class KnowledgePatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    answer: str | None = Field(default=None, min_length=1, max_length=4000)
    keywords: str | None = Field(default=None, max_length=300)


class ImportIn(BaseModel):
    entries: list[KnowledgeIn] = Field(min_length=1, max_length=200)
    approve: bool = Field(default=False, description="Aprova tudo que está sendo importado")


class SearchIn(BaseModel):
    query: str = Field(min_length=1, max_length=500)


class FlowIn(BaseModel):
    definition: dict


def entry_view(e: KnowledgeEntry) -> dict:
    return {"id": e.id, "agent_id": e.agent_id, "ref": e.ref, "title": e.title, "answer": e.answer,
            "keywords": e.keywords, "status": e.status, "source": e.source, "uses": e.uses,
            "approved_by": e.approved_by}


def _entry(db: Session, key: ApiKey, entry_id: str) -> KnowledgeEntry:
    e = db.get(KnowledgeEntry, entry_id)
    if not e or e.workspace_id != key.workspace_id:
        raise HTTPException(404, "Conhecimento não encontrado")
    return e


def _by_ref(db: Session, agent_id: str, ref: str) -> KnowledgeEntry | None:
    return db.scalar(select(KnowledgeEntry).where(KnowledgeEntry.agent_id == agent_id, KnowledgeEntry.ref == ref))


def decide_entry(e: KnowledgeEntry, status: Literal["approved", "archived"], by: str) -> None:
    e.status = status
    if status == "approved":
        e.approved_by, e.approved_at = by, utcnow()


def upsert_entry(db: Session, key: ApiKey, agent_id: str, data: KnowledgeIn, source: str) -> tuple[KnowledgeEntry, str]:
    """Cria ou atualiza (por `ref`). Devolve (entrada, 'created'|'updated'|'unchanged').
    Mudou o conteúdo → volta a rascunho, a menos que `approve=true`."""
    by = f"api:{key.prefix}"
    e = _by_ref(db, agent_id, data.ref) if data.ref else None
    if e is None:
        e = KnowledgeEntry(workspace_id=key.workspace_id, agent_id=agent_id, ref=data.ref, source=source,
                           created_by=by, title=data.title, answer=data.answer, keywords=data.keywords)
        db.add(e)
        if data.approve:
            decide_entry(e, "approved", by)
        db.flush()
        return e, "created"
    changed = (e.title, e.answer, e.keywords) != (data.title, data.answer, data.keywords)
    if changed:
        e.title, e.answer, e.keywords = data.title, data.answer, data.keywords
        e.status, e.approved_by, e.approved_at = "draft", None, None
    if data.approve and e.status != "approved":
        decide_entry(e, "approved", by)
        changed = True
    db.flush()
    return e, "updated" if changed else "unchanged"


@router.get("/agents/{agent_id}/knowledge")
def list_knowledge(agent_id: str, status: str | None = None, ref: str | None = None,
                   key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    _own_agent(db, key, agent_id)
    q = select(KnowledgeEntry).where(KnowledgeEntry.agent_id == agent_id)
    if status:
        q = q.where(KnowledgeEntry.status == status)
    if ref:
        q = q.where(KnowledgeEntry.ref == ref)
    return [entry_view(e) for e in db.scalars(q.order_by(KnowledgeEntry.created_at.desc()).limit(500))]


@router.post("/agents/{agent_id}/knowledge", status_code=201)
def add_knowledge(agent_id: str, body: KnowledgeIn, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    _own_agent(db, key, agent_id)
    if body.ref and _by_ref(db, agent_id, body.ref):
        raise HTTPException(409, "Já existe uma entrada com este ref: use PUT /v1/agents/{id}/knowledge/{ref}")
    return entry_view(upsert_entry(db, key, agent_id, body, "api")[0])


@router.put("/agents/{agent_id}/knowledge/{ref}")
def put_knowledge(agent_id: str, ref: str, body: KnowledgeUpsert, key: ApiKey = Depends(api_key_auth),
                  db: Session = Depends(get_db, scope="function")):
    _own_agent(db, key, agent_id)
    try:
        data = KnowledgeIn(ref=ref, **body.model_dump())
    except ValueError as e:
        raise HTTPException(422, "ref inválido (letras, números e _ . : / # -, até 120)") from e
    entry, outcome = upsert_entry(db, key, agent_id, data, "api")
    return {**entry_view(entry), "outcome": outcome}


@router.post("/agents/{agent_id}/knowledge/import", status_code=201)
def import_knowledge(agent_id: str, body: ImportIn, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    _own_agent(db, key, agent_id)
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    for item in body.entries:
        item = item.model_copy(update={"approve": item.approve or body.approve})
        counts[upsert_entry(db, key, agent_id, item, "import")[1]] += 1
    return {**counts, "status": "approved" if body.approve else "draft"}


@router.post("/agents/{agent_id}/knowledge/search")
def search_knowledge(agent_id: str, body: SearchIn, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    _own_agent(db, key, agent_id)
    return [{**entry_view(e), "score": s} for e, s in knowledge.search(db, agent_id, body.query)]


@router.patch("/knowledge/{entry_id}")
def edit_knowledge(entry_id: str, body: KnowledgePatch, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    e = _entry(db, key, entry_id)
    changed = body.model_dump(exclude_unset=True, exclude_none=True)
    for k, v in changed.items():
        setattr(e, k, v)
    if changed and e.status == "approved":
        e.status, e.approved_by, e.approved_at = "draft", None, None  # mudou o conteúdo: precisa aprovar de novo
    return entry_view(e)


@router.post("/knowledge/{entry_id}/approve")
def approve_knowledge(entry_id: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    e = _entry(db, key, entry_id)
    decide_entry(e, "approved", f"api:{key.prefix}")
    return entry_view(e)


@router.post("/knowledge/{entry_id}/archive")
def archive_knowledge(entry_id: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    e = _entry(db, key, entry_id)
    decide_entry(e, "archived", f"api:{key.prefix}")
    return entry_view(e)


@router.delete("/knowledge/{entry_id}", status_code=204)
def delete_knowledge(entry_id: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    db.delete(_entry(db, key, entry_id))


# ── Fluxos ───────────────────────────────────────────────────────────────────


@router.get("/flows")
def list_flows(key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    rows = db.scalars(select(Flow).where(Flow.workspace_id == key.workspace_id).order_by(Flow.name)).all()
    return [{"id": f.id, "name": f.name, "definition": f.definition} for f in rows]


@router.put("/flows/{name}")
def put_flow(name: str, body: FlowIn, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    try:
        defn = flows.validate(body.definition)
    except flows.FlowError as e:
        raise HTTPException(422, str(e)) from e
    f = db.scalar(select(Flow).where(Flow.workspace_id == key.workspace_id, Flow.name == name))
    if not f:
        f = Flow(workspace_id=key.workspace_id, name=name[:80], definition=defn)
        db.add(f)
    f.definition = defn
    db.flush()
    return {"id": f.id, "name": f.name}


@router.delete("/flows/{name}", status_code=204)
def delete_flow(name: str, key: ApiKey = Depends(api_key_auth), db: Session = Depends(get_db, scope="function")):
    from .models import Agent

    f = db.scalar(select(Flow).where(Flow.workspace_id == key.workspace_id, Flow.name == name))
    if not f:
        raise HTTPException(404, "Fluxo não encontrado")
    for a in db.scalars(select(Agent).where(Agent.flow_id == f.id)):
        a.flow_id = None
    db.delete(f)
