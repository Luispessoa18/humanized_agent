from __future__ import annotations

import re

import httpx
from sqlalchemy import select
from test_agent import conv_of, inbound, keyhdr, later, say, setup  # noqa: F401
from test_app import client, login, sidecar  # noqa: F401
from test_integration import CRM_KEY, crm_conn, http_tool

from app.models import Agent, Connection, Flow, KnowledgeEntry, Workspace


def test_new_pages_need_login_and_csrf(client):
    for p in ("/connections", "/flows"):
        assert client.get(p, follow_redirects=False).headers["location"] == "/login"
    h = login(client)
    assert client.get("/connections").status_code == 200 and client.get("/flows").status_code == 200
    assert client.post("/connections", data={"name": "crm"}).status_code == 403
    assert client.post("/flows", data={"name": "x"}).status_code == 403


def test_connection_form_never_shows_the_key_back(client):
    h = login(client)
    form = {"name": "crm", "base_url": "https://crm.local/api", "auth_type": "bearer", "credential": CRM_KEY}
    r = client.post("/connections", data=form, headers=h)
    assert r.headers.get("hx-redirect") == "/connections"
    page = client.get("/connections").text
    assert "crm.local/api" in page and CRM_KEY not in page and CRM_KEY[-4:] in page  # só os 4 últimos
    with client.app.state.session_factory() as db:
        assert CRM_KEY not in (db.scalars(select(Connection)).one().credential_enc or "")
    for bad in ({"base_url": "https://crm.local/x?token=1"}, {"credential": ""}, {"name": "Nome Ruim"}, {"auth_type": "header"}):
        r = client.post("/connections", data={**form, "name": "outra", **bad}, headers=h)
        assert 'class="error"' in r.text, bad
    # atualizar sem chave preserva a existente
    client.post("/connections", data={**form, "credential": "", "base_url": "https://crm.local/v2"}, headers=h)
    with client.app.state.session_factory() as db:
        c = db.scalars(select(Connection)).one()
        assert c.credential_enc and c.base_url.endswith("/v2")


def test_connection_test_and_delete_in_use(client, sidecar):
    h = login(client)
    key = {"Authorization": f"Bearer {__import__('test_app').make_key(client, h)}"}
    crm_conn(client, key)
    http_tool(client, key)
    env = setup(client, sidecar, handler=lambda r: httpx.Response(401))
    assert "confira a chave" in client.post("/connections/crm/test", data={"path": "/ping"}, headers=h).text
    assert "Em uso por" in client.post("/connections/crm/delete", headers=h).text
    assert client.post("/connections/nope/test", headers=h).status_code == 404


def test_knowledge_page_lifecycle(client, sidecar):
    h = login(client)
    env = setup(client, sidecar, script=[say("Vou confirmar com a equipe.")])
    inbound(client, env, "vocês aceitam criptomoedas?")
    env.engine.process_due(later())
    page = client.get(f"/agents/{env.agent_id}/knowledge").text
    assert "Perguntas que ele não soube responder" in page and "aceitam criptomoedas" in page
    client.post(f"/agents/{env.agent_id}/knowledge", data={"title": "Criptomoedas", "answer": "Aceitamos USDT.",
                                                          "keywords": "cripto bitcoin"}, headers=h)
    with env.sf() as db:
        e = db.scalars(select(KnowledgeEntry)).one()
        assert e.status == "approved" and e.approved_by == "painel"  # escrito por uma pessoa
        eid = e.id
    assert "Criptomoedas" in client.post(f"/agents/{env.agent_id}/knowledge/test", data={"query": "aceita cripto?"}, headers=h).text
    assert "Nada aprovado cobre" in client.post(f"/agents/{env.agent_id}/knowledge/test", data={"query": "prazo do saque"}, headers=h).text
    client.post(f"/knowledge/{eid}/archive", headers=h)
    assert "Nada aprovado cobre" in client.post(f"/agents/{env.agent_id}/knowledge/test", data={"query": "aceita cripto?"}, headers=h).text
    client.post(f"/knowledge/{eid}/restore", headers=h)
    with env.sf() as db:
        assert db.get(KnowledgeEntry, eid).status == "draft"  # voltar não aprova sozinho
    client.post(f"/knowledge/{eid}/approve", headers=h)
    with env.sf() as db:
        assert db.get(KnowledgeEntry, eid).status == "approved"
    assert client.post(f"/knowledge/{eid}/apagar", headers=h).status_code == 404
    assert client.post(f"/knowledge/{eid}/approve").status_code == 403


def test_knowledge_of_other_workspace_is_unreachable(client):
    h = login(client)
    with client.app.state.session_factory() as db:
        o = Workspace(name="Outro")
        db.add(o)
        db.flush()
        a = Agent(workspace_id=o.id, name="alheio")
        db.add(a)
        db.flush()
        k = KnowledgeEntry(workspace_id=o.id, agent_id=a.id, title="t", answer="a")
        db.add(k)
        db.commit()
        aid, kid = a.id, k.id
    assert client.get(f"/agents/{aid}/knowledge").status_code == 404
    assert client.post(f"/knowledge/{kid}/approve", headers=h).status_code == 404
    assert client.post(f"/knowledge/{kid}", data={"title": "x", "answer": "y"}, headers=h).status_code == 404


def test_flow_editor_validates_and_draws(client):
    h = login(client)
    r = client.post("/flows", data={"name": "Triagem"}, headers=h)
    fid = r.headers["hx-redirect"].rsplit("/", 1)[1]
    page = client.get(f"/flows/{fid}").text
    assert "<svg" in page and "menu · Menu" in page and "pessoa · Transferir" in page
    bad = client.post(f"/flows/{fid}", data={"definition": "{ nao é json"}, headers=h)
    assert "JSON inválido" in bad.text
    bad2 = client.post(f"/flows/{fid}", data={"definition": '{"start":"a","nodes":{"a":{"type":"message","text":"x","next":"zz"}}}'}, headers=h)
    assert "não existe" in bad2.text
    good = '{"start":"a","nodes":{"a":{"type":"message","text":"Oi <script>","next":"b"},"b":{"type":"end"}}}'
    assert client.post(f"/flows/{fid}", data={"definition": good}, headers=h).headers["hx-redirect"] == f"/flows/{fid}"
    page = client.get(f"/flows/{fid}").text
    assert "<script>" not in page.replace('<script src="/static/htmx.min.js">', "") and "&lt;script&gt;" in page
    assert "já existe" in client.post("/flows", data={"name": "Triagem"}, headers=h).text.lower()
    # agente usa o fluxo; apagar o fluxo solta o agente
    aid = client.post("/agents", data={"name": "Ana"}, headers=h).headers["hx-redirect"].rsplit("/", 1)[1]
    form = {"name": "Ana", "provider": "fake", "model": "fake-1", "flow_id": fid, "typing": "on"}
    assert "Salvo" in client.post(f"/agents/{aid}", data=form, headers=h).text
    assert "usado por Ana" in client.get("/flows").text
    client.post(f"/flows/{fid}/delete", headers=h)
    with client.app.state.session_factory() as db:
        assert db.get(Agent, aid).flow_id is None and db.get(Flow, fid) is None
    assert 'class="error"' in client.post(f"/agents/{aid}", data={**form, "flow_id": "inexistente"}, headers=h).text


def test_agent_page_saves_crm_context_and_decisions_show_graph(client, sidecar):
    h = login(client)
    client.post("/connections", data={"name": "crm", "base_url": "https://crm.local/api", "auth_type": "bearer",
                                      "credential": CRM_KEY}, headers=h)
    env = setup(client, sidecar, handler=lambda r: httpx.Response(200, json={"stage": {"name": "Negociação"}}),
                script=[say("Olá!")])
    page = client.get(f"/agents/{env.agent_id}").text
    assert "Dados do cliente no CRM" in page and 'value="crm"' in page and CRM_KEY not in page
    form = {"name": "Ana", "provider": "fake", "model": "fake-1", "typing": "on", "crm_connection": "crm", "channels": env.channel_id,
            "crm_path": "/contacts/{contact.external_id}", "crm_fields": "Etapa=stage.name\nPlano=custom.plan", "crm_ttl": "120"}
    assert "Salvo" in client.post(f"/agents/{env.agent_id}", data=form, headers=h).text
    with env.sf() as db:
        cfg = db.get(Agent, env.agent_id).crm_context
        assert cfg["fields"] == {"Etapa": "stage.name", "Plano": "custom.plan"} and cfg["ttl_seconds"] == 120
    assert 'class="error"' in client.post(f"/agents/{env.agent_id}", data={**form, "crm_path": "/c/{args.x}"}, headers=h).text
    assert 'class="error"' in client.post(f"/agents/{env.agent_id}", data={**form, "crm_connection": "nope"}, headers=h).text
    assert "Etapa=stage.name" in client.get(f"/agents/{env.agent_id}").text
    client.post("/v1/contacts", headers={"Authorization": f"Bearer {__import__('test_app').make_key(client, h)}"},
                json={"external_id": "lead-1", "phone": "+5511988887777"})
    inbound(client, env, "oi")
    env.engine.process_due(later())
    dec = client.get(f"/agents/{env.agent_id}/decisions").text
    assert '<svg' in dec and "Conhecimento" in dec and "CRM:" in dec and "Etapa" in dec
    assert re.search(r"Resposta", dec)
