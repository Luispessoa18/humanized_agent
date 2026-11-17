from __future__ import annotations

import re

import pytest
from sqlalchemy import select
from test_agent import inbound, later, say, setup  # noqa: F401
from test_app import client, login, sidecar  # noqa: F401

from app import flows, humanize, knowledge
from app.models import Agent, Flow, KnowledgeEntry, ProviderKey, Workspace
from app.seed_data import pagnow
from app.seed_pagnow import seed


def ws_id(client) -> str:
    with client.app.state.session_factory() as db:
        return db.scalars(select(Workspace)).first().id


def test_seed_creates_agent_with_the_requested_defaults_and_approved_knowledge(client):
    with client.app.state.session_factory() as db:
        out = seed(db, ws_id(client), provider="9router", model="oc/modelo", base_url="http://router.example.com:20128/v1/")
        db.commit()
        a = db.get(Agent, out["agent_id"])
        assert a.name == "Pagnow — Suporte" and a.enabled and a.provider == "9router" and a.allowed_tools == []
        assert a.humanization == humanize.effective(None)  # leitura 30-90 s / 2-6 s e digitação humana já vêm como padrão
        assert a.humanization["read_delay"]["cold_min"] == 30 and a.humanization["read_delay"]["cold_max"] == 90
        entries = list(db.scalars(select(KnowledgeEntry).where(KnowledgeEntry.agent_id == a.id)))
        assert len(entries) == len(pagnow.KNOWLEDGE) >= 40 and {e.status for e in entries} == {"approved"}
        pk = db.scalars(select(ProviderKey)).one()
        assert pk.base_url == "http://router.example.com:20128/v1" and pk.credential_enc is None  # endereço guardado; a chave NÃO é criada
        assert flows.validate(db.scalars(select(Flow)).one().definition)["start"] == "menu" and a.flow_id is None  # fluxo existe, não ligado


def test_seed_is_idempotent_and_never_overwrites_edits(client):
    with client.app.state.session_factory() as db:
        w = ws_id(client)
        first = seed(db, w, provider="openrouter")
        e = db.scalars(select(KnowledgeEntry).where(KnowledgeEntry.ref == "pagnow-taxas")).one()
        e.answer = "Resposta REAL da minha empresa."
        db.get(Agent, first["agent_id"]).system_prompt = "Prompt que eu mesmo ajustei."
        db.commit()
        again = seed(db, w, provider="openrouter")
        db.commit()
        assert again["agent_id"] == first["agent_id"] and again["agent_created"] is False
        assert again["knowledge_created"] == 0 and again["knowledge_kept"] == len(pagnow.KNOWLEDGE)
        assert db.scalars(select(KnowledgeEntry).where(KnowledgeEntry.ref == "pagnow-taxas")).one().answer == "Resposta REAL da minha empresa."
        assert db.get(Agent, first["agent_id"]).system_prompt == "Prompt que eu mesmo ajustei."
        assert len(list(db.scalars(select(Agent)))) == 1 and len(list(db.scalars(select(Flow)))) == 1
        e.status = "archived"  # arquivei um item: rodar de novo não o ressuscita
        db.commit()
        seed(db, w, provider="openrouter")
        db.commit()
        assert db.scalars(select(KnowledgeEntry).where(KnowledgeEntry.ref == "pagnow-taxas")).one().status == "archived"


def test_seed_validation(client):
    with client.app.state.session_factory() as db:
        with pytest.raises(ValueError, match="modelo"):
            seed(db, ws_id(client), provider="9router")  # 9router não tem modelo padrão
        with pytest.raises(ValueError, match="provedor"):
            seed(db, ws_id(client), provider="outro")


# Perguntas reais de lojista/dev -> o item certo precisa estar entre os 3 que a IA lê
QUESTIONS = {
    "meu cliente tentou pagar e deu erro 51 no cartão": "cartao-51",
    "o pix foi pago mas o pedido continua pendente": "pix-nao-baixou",
    "o qr code do pix expirou": "pix-expirado",
    "meu webhook não está chegando": "webhook-nao-chega",
    "estou recebendo erro 401 na api": "api-401",
    "tomei um chargeback o que eu faço": "chargeback",
    "quanto tempo demora o boleto pra compensar": "boleto-compensacao",
    "a venda deu timeout vou cobrar de novo, posso duplicar?": "api-5xx-timeout",
    "o que é idempotência": "idempotencia",
    "a conciliação não bate com o extrato": "conciliacao",
    "o cliente mandou o numero do cartão aqui no chat": "dados-sensiveis",
    "foi recusada pelo antifraude": "antifraude",
    "erro 429 muitas requisições": "api-429",
    "como faço devolução de um pix": "pix-devolucao",
    "meu cliente diz que o cartão foi recusado código 05": "cartao-05",
    "diferença entre sandbox e produção": "sandbox",
}


def test_common_merchant_questions_find_the_right_knowledge(client):
    with client.app.state.session_factory() as db:
        out = seed(db, ws_id(client), provider="openrouter")
        db.commit()
        misses = []
        for question, ref in QUESTIONS.items():
            top3 = [e.ref for e, _ in knowledge.search(db, out["agent_id"], question)]
            if f"pagnow-{ref}" not in top3:
                misses.append((question, ref, top3))
        assert not misses, misses
        for off in ("qual a previsão do tempo amanhã?", "quero comprar um tênis", "oi tudo bem"):  # fora do assunto: não inventa cobertura
            assert knowledge.search(db, out["agent_id"], off) == [], off


def test_knowledge_never_states_company_specific_numbers():
    """O conteúdo é geral de mercado: nada de taxa/limite da Pagnow afirmado como regra da empresa."""
    text = " ".join(a for _, _, a, _ in pagnow.KNOWLEDGE)
    assert not re.search(r"\d+[.,]?\d*\s*%", text), "porcentagem de taxa não deve estar escrita no conhecimento"
    assert "R$" not in text
    taxas = next(a for ref, _, a, _ in pagnow.KNOWLEDGE if ref == "taxas")
    assert "não informo números" in taxas
    assert "NÃO tem esses dados" in pagnow.SYSTEM_PROMPT.replace("você NÃO tem", "NÃO tem") or "você NÃO tem esses dados" in pagnow.SYSTEM_PROMPT
    assert "NUNCA peça" in pagnow.SYSTEM_PROMPT  # nunca pedir cartão/senha
    assert "Nunca prometa" in pagnow.SYSTEM_PROMPT


def test_panel_button_creates_the_example_agent(client, sidecar):
    h = login(client)
    assert client.post("/agents/seed/pagnow", data={"provider": "openrouter"}).status_code == 403  # CSRF
    r = client.post("/agents/seed/pagnow", data={"provider": "openrouter", "model": "openai/gpt-4o-mini"}, headers=h)
    aid = r.headers["hx-redirect"].rsplit("/", 1)[1]
    page = client.get(f"/agents/{aid}").text
    assert "Pagnow — Suporte" in page and "Falta a chave de OpenRouter" in page  # avisa que falta só colar a chave
    assert "Agente de exemplo" in client.get("/agents").text
    again = client.post("/agents/seed/pagnow", data={"provider": "openrouter"}, headers=h)
    assert again.headers["hx-redirect"].endswith(aid)  # não duplica
    assert 'class="error"' in client.post("/agents/seed/pagnow", data={"provider": "9router"}, headers=h).text  # 9router sem modelo
    assert 'class="error"' in client.post("/agents/seed/pagnow", data={"provider": "x"}, headers=h).text


def test_example_knowledge_reaches_the_prompt_through_the_engine(client, sidecar):
    env = setup(client, sidecar, script=[say("Esse 51 é limite insuficiente. Pode me passar o ID da transação?")])
    with env.sf() as db:  # usa o agente de teste com o conhecimento do exemplo, para provar o caminho completo
        for ref, title, answer, kw in pagnow.KNOWLEDGE:
            db.add(KnowledgeEntry(workspace_id=env.ws, agent_id=env.agent_id, ref=f"pagnow-{ref}", title=title, answer=answer,
                                  keywords=kw, status="approved"))
        db.commit()
    inbound(client, env, "meu cliente tentou pagar e deu erro 51 no cartão")
    env.engine.process_due(later())
    system = env.fake.seen[0]["system"]
    assert "<conhecimento>" in system and "Código 51" in system and "limite" in system


def test_long_numbers_in_the_message_do_not_hide_the_topic(client):
    """Cliente cola número de cartão/ID na mensagem: o assunto (cartão, cvv) ainda precisa achar o item certo."""
    with client.app.state.session_factory() as db:
        out = seed(db, ws_id(client), provider="openrouter")
        db.commit()
        hits = [e.ref for e, _ in knowledge.search(db, out["agent_id"], "vou te passar o cartão dele pra testar: 4111 1111 1111 1111 cvv 123")]
        assert "pagnow-dados-sensiveis" in hits, hits
        hits = [e.ref for e, _ in knowledge.search(db, out["agent_id"], "o pix 9f8e7d6c5b4a pago em 123456789012 não baixou")]
        assert "pagnow-pix-nao-baixou" in hits, hits
