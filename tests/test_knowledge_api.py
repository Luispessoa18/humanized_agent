from __future__ import annotations

from sqlalchemy import select
from test_agent import inbound, keyhdr, later, say, setup  # noqa: F401
from test_app import client, login, sidecar  # noqa: F401

from app.models import Agent, KnowledgeEntry, Workspace


def new_agent(client, key):
    return client.post("/v1/agents", headers=key, json={"name": "Bia", "provider": "fake"}).json()["id"]


def search(client, key, agent, q):
    return client.post(f"/v1/agents/{agent}/knowledge/search", headers=key, json={"query": q}).json()


ART = {"title": "Prazo de saque", "answer": "O saque é liberado em até 1 dia útil.", "keywords": "retirada sacar"}


def test_can_send_already_approved_and_ai_knows_it_immediately(client, sidecar):
    h, key = keyhdr(client)
    a = new_agent(client, key)
    draft = client.post(f"/v1/agents/{a}/knowledge", headers=key, json=ART).json()
    assert draft["status"] == "draft" and search(client, key, a, "prazo do saque") == []  # padrão continua sendo rascunho
    ok = client.post(f"/v1/agents/{a}/knowledge", headers=key, json={**ART, "title": "Taxa do PIX", "answer": "A taxa do PIX é 0,99%.",
                                                                      "approve": True}).json()
    assert ok["status"] == "approved" and ok["approved_by"].startswith("api:")
    assert search(client, key, a, "qual a taxa do pix?")[0]["title"] == "Taxa do PIX"


def test_ref_upsert_outcomes_and_status_rules(client):
    h, key = keyhdr(client)
    a = new_agent(client, key)
    url = f"/v1/agents/{a}/knowledge/art-101"
    r = client.put(url, headers=key, json={**ART, "approve": True}).json()
    assert r["outcome"] == "created" and r["status"] == "approved" and r["ref"] == "art-101"
    same = client.put(url, headers=key, json={**ART, "approve": True}).json()
    assert same["outcome"] == "unchanged" and same["id"] == r["id"]  # mesma entrada, nada mudou
    edited = client.put(url, headers=key, json={**ART, "answer": "Agora é em até 2 dias úteis."}).json()
    assert edited["outcome"] == "updated" and edited["status"] == "draft" and edited["approved_by"] is None
    assert search(client, key, a, "prazo do saque") == []  # conteúdo mudou e não foi reaprovado: a IA não usa
    back = client.put(url, headers=key, json={**ART, "answer": "Agora é em até 2 dias úteis.", "approve": True}).json()
    assert back["outcome"] == "updated" and back["status"] == "approved"
    assert len(client.get(f"/v1/agents/{a}/knowledge", headers=key).json()) == 1  # nunca duplicou
    assert client.get(f"/v1/agents/{a}/knowledge", headers=key, params={"ref": "art-101"}).json()[0]["id"] == r["id"]
    assert client.get(f"/v1/agents/{a}/knowledge", headers=key, params={"ref": "outro"}).json() == []
    dup = client.post(f"/v1/agents/{a}/knowledge", headers=key, json={**ART, "ref": "art-101"})
    assert dup.status_code == 409
    assert client.put(f"/v1/agents/{a}/knowledge/tem espaço", headers=key, json=ART).status_code == 422
    assert client.put(f"/v1/agents/{a}/knowledge/x", headers=key, json={"title": "só título"}).status_code == 422


def test_import_syncs_by_ref_and_counts(client):
    h, key = keyhdr(client)
    a = new_agent(client, key)
    batch = [{"ref": "a1", "title": "Um", "answer": "Resposta um"}, {"ref": "a2", "title": "Dois", "answer": "Resposta dois"}]
    imp = lambda entries, **kw: client.post(f"/v1/agents/{a}/knowledge/import", headers=key, json={"entries": entries, **kw}).json()
    assert imp(batch) == {"created": 2, "updated": 0, "unchanged": 0, "status": "draft"}
    assert imp(batch) == {"created": 0, "updated": 0, "unchanged": 2, "status": "draft"}  # reenviar não duplica
    batch[1]["answer"] = "Resposta dois v2"
    assert imp(batch)["updated"] == 1 and imp(batch)["unchanged"] == 2
    r = imp(batch, approve=True)
    assert r["updated"] == 2 and r["status"] == "approved"  # aprovar também conta como mudança
    assert {e["status"] for e in client.get(f"/v1/agents/{a}/knowledge", headers=key).json()} == {"approved"}
    no_ref = [{"title": "Sem ref", "answer": "x"}]
    imp(no_ref), imp(no_ref)
    assert len(client.get(f"/v1/agents/{a}/knowledge", headers=key).json()) == 4  # sem ref sempre cria
    assert client.post(f"/v1/agents/{a}/knowledge/import", headers=key, json={"entries": []}).status_code == 422
    assert client.post(f"/v1/agents/{a}/knowledge/import", headers=key,
                       json={"entries": [{"title": "t", "answer": "a", "ref": "ruim ref"}]}).status_code == 422


def test_delete_and_isolation(client):
    h, key = keyhdr(client)
    a = new_agent(client, key)
    e = client.post(f"/v1/agents/{a}/knowledge", headers=key, json=ART).json()
    assert client.delete(f"/v1/knowledge/{e['id']}", headers=key).status_code == 204
    assert client.delete(f"/v1/knowledge/{e['id']}", headers=key).status_code == 404
    with client.app.state.session_factory() as db:
        o = Workspace(name="Outro")
        db.add(o)
        db.flush()
        ag = Agent(workspace_id=o.id, name="alheio")
        db.add(ag)
        db.flush()
        k = KnowledgeEntry(workspace_id=o.id, agent_id=ag.id, title="t", answer="a", ref="r")
        db.add(k)
        db.commit()
        aid, kid = ag.id, k.id
    assert client.delete(f"/v1/knowledge/{kid}", headers=key).status_code == 404
    assert client.put(f"/v1/agents/{aid}/knowledge/r", headers=key, json=ART).status_code == 404
    assert client.post(f"/v1/agents/{aid}/knowledge/import", headers=key, json={"entries": [{"title": "t", "answer": "a"}]}).status_code == 404
    with client.app.state.session_factory() as db:
        assert db.get(KnowledgeEntry, kid) is not None


def test_knowledge_sent_by_api_reaches_the_ai_prompt(client, sidecar):
    h, key = keyhdr(client)
    env = setup(client, sidecar, script=[say("O saque cai em 1 dia útil.")])
    client.put(f"/v1/agents/{env.agent_id}/knowledge/art-1", headers=key, json={**ART, "approve": True})
    inbound(client, env, "qual o prazo do saque?")
    env.engine.process_due(later())
    assert "até 1 dia útil" in env.fake.seen[0]["system"]
    assert sidecar.sent[-1][2] == "O saque cai em 1 dia útil."


def test_short_question_matches_by_subject_and_unrelated_does_not(client):
    h, key = keyhdr(client)
    a = new_agent(client, key)
    client.post(f"/v1/agents/{a}/knowledge", headers=key, json={"title": "Prazo de entrega", "approve": True,
                                                                "answer": "Entregamos em até 3 dias úteis para capitais."})
    client.post(f"/v1/agents/{a}/knowledge", headers=key, json={"title": "Taxa do PIX", "approve": True, "answer": "A taxa do PIX é 0,99%."})
    assert search(client, key, a, "Quanto tempo demora a entrega?")[0]["title"] == "Prazo de entrega"  # assunto bate
    assert search(client, key, a, "qual o prazo pra receber a entrega")[0]["title"] == "Prazo de entrega"
    assert search(client, key, a, "vocês aceitam criptomoedas?") == []
    assert search(client, key, a, "preciso falar sobre um problema grave com a minha conta e o contrato, a entrega") == []  # longa, só 1 termo
