"""Cria o agente de exemplo "Pagnow — Suporte" (gateway de pagamentos e erros comuns).

    python -m app.seed_pagnow                                   # usa o provedor padrão (anthropic)
    python -m app.seed_pagnow --provider 9router --model oc/deepseek-v4.1-flash-free --base-url http://host:20128/v1

É IDEMPOTENTE: roda quantas vezes quiser. Cria o que falta e NÃO sobrescreve o que você já editou (itens de
conhecimento existem por `ref`). A chave do provedor NÃO é criada aqui: cole em "Chaves de IA" no painel."""

from __future__ import annotations

import argparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import flows, humanize
from .config import load_settings
from .db import make_engine, make_session_factory, upgrade_schema
from .models import Agent, Base, Flow, KnowledgeEntry, ProviderKey, Workspace, utcnow
from .seed_data import pagnow

PROVIDERS = ("anthropic", "openrouter", "9router", "local")
DEFAULT_MODELS = {"anthropic": "claude-sonnet-5-5", "openrouter": "openai/gpt-4o-mini", "9router": "", "local": "local"}


def seed(db: Session, workspace_id: str, *, provider: str = "anthropic", model: str | None = None,
         base_url: str | None = None) -> dict:
    """Cria agente + conhecimento aprovado + fluxo de triagem (sem ligar o fluxo ao agente)."""
    if provider not in PROVIDERS:
        raise ValueError(f"provedor inválido: {provider}")
    model = model or DEFAULT_MODELS[provider]
    if not model:
        raise ValueError("informe o modelo (ex.: --model oc/nome-do-modelo)")

    agent = db.scalar(select(Agent).where(Agent.workspace_id == workspace_id, Agent.name == pagnow.AGENT_NAME))
    created_agent = agent is None
    if created_agent:
        agent = Agent(workspace_id=workspace_id, name=pagnow.AGENT_NAME, enabled=True, provider=provider, model=model,
                      system_prompt=pagnow.SYSTEM_PROMPT, personality=pagnow.PERSONALITY, handoff_message=pagnow.HANDOFF_MESSAGE,
                      temperature=0.3, max_tokens=700, allowed_tools=[], schedule={}, crm_context={},
                      humanization=humanize.effective(None))  # padrão: leitura 30-90 s (parado) / 2-6 s (aberto) + digitação humana
        db.add(agent)
        db.flush()

    if base_url:  # o endereço fica junto da chave do provedor (uma vez só), não no agente
        row = db.scalar(select(ProviderKey).where(ProviderKey.workspace_id == workspace_id, ProviderKey.provider == provider))
        if not row:
            row = ProviderKey(workspace_id=workspace_id, provider=provider)
            db.add(row)
        row.base_url, row.updated_at = base_url.rstrip("/"), utcnow()

    have = set(db.scalars(select(KnowledgeEntry.ref).where(KnowledgeEntry.agent_id == agent.id)))
    created = skipped = 0
    for ref, title, answer, keywords in pagnow.KNOWLEDGE:
        full_ref = f"pagnow-{ref}"
        if full_ref in have:
            skipped += 1
            continue
        db.add(KnowledgeEntry(workspace_id=workspace_id, agent_id=agent.id, ref=full_ref, title=title, answer=answer,
                              keywords=keywords, status="approved", source="import", created_by="seed",
                              approved_by="seed", approved_at=utcnow()))
        created += 1

    defn = flows.validate(pagnow.triage_flow())
    flow = db.scalar(select(Flow).where(Flow.workspace_id == workspace_id, Flow.name == defn["name"]))
    if not flow:
        flow = Flow(workspace_id=workspace_id, name=defn["name"], definition=defn)
        db.add(flow)
    db.flush()
    return {"agent_id": agent.id, "agent_created": created_agent, "knowledge_created": created, "knowledge_kept": skipped,
            "flow_id": flow.id, "provider": agent.provider, "model": agent.model}


def default_workspace(db: Session) -> Workspace:
    ws = db.scalar(select(Workspace).order_by(Workspace.created_at))
    if not ws:
        ws = Workspace(name="Padrão")
        db.add(ws)
        db.flush()
    return ws


def main() -> int:
    ap = argparse.ArgumentParser(description="Cria o agente de exemplo Pagnow (gateway de pagamentos).")
    ap.add_argument("--provider", choices=PROVIDERS, default="anthropic")
    ap.add_argument("--model", help="modelo (obrigatório para 9router)")
    ap.add_argument("--base-url", help="endereço do provedor (9router/local), guardado junto da chave do provedor")
    args = ap.parse_args()
    settings = load_settings()
    engine = make_engine(settings.database_url)
    upgrade_schema(engine, Base.metadata)
    with make_session_factory(engine)() as db:
        ws = default_workspace(db)
        out = seed(db, ws.id, provider=args.provider, model=args.model, base_url=args.base_url)
        db.commit()
    print(f"Agente '{pagnow.AGENT_NAME}' {'criado' if out['agent_created'] else 'já existia'} ({out['provider']} / {out['model']}).")
    print(f"Conhecimento: {out['knowledge_created']} novos, {out['knowledge_kept']} já existiam. Fluxo de triagem pronto (não ligado ao agente).")
    print("Falta só colar a chave do provedor em: painel > Chaves de IA. Depois teste em: painel > Simulador.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
