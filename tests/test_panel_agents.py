from __future__ import annotations

import re

from sqlalchemy import select
from test_agent import (  # noqa: F401
    conv_of, inbound, keyhdr, later, register_tool, say, setup, use,
)
from test_app import client, login, sidecar  # noqa: F401

from app.models import Agent, AgentRun, Channel, Conversation


def test_new_pages_require_login_and_csrf(client):
    for path in ("/agents", "/approvals", "/tools", "/webhooks"):
        assert client.get(path, follow_redirects=False).headers["location"] == "/login"
    h = login(client)
    for path in ("/agents", "/approvals", "/tools", "/webhooks"):
        assert client.get(path).status_code == 200
    assert client.post("/agents", data={"name": "x"}).status_code == 403
    assert client.post("/webhooks", data={"url": "http://h/x"}).status_code == 403
    assert client.post("/approvals/x/approve").status_code == 403
    assert client.post("/agents", data={"name": "Ana"}, headers=h).headers["hx-redirect"].startswith("/agents/")


def test_agent_edit_save_toggle_and_decisions(client, sidecar):
    h = login(client)
    r = client.post("/agents", data={"name": "Ana"}, headers=h)
    aid = r.headers["hx-redirect"].rsplit("/", 1)[1]
    page = client.get(f"/agents/{aid}").text
    assert "Prompt base" in page and "Horário de atendimento" in page and "Naturalidade" in page
    with client.app.state.session_factory() as db:
        assert db.get(Agent, aid).enabled is False  # nasce desativado
    t = client.post(f"/agents/{aid}/toggle", headers=h)
    assert "Ativo" in t.text
    form = {"name": "Ana Souza", "provider": "fake", "model": "fake-1", "system_prompt": "Você é a Ana.",
            "personality": "alegre", "handoff_message": "Já chamo alguém.", "temperature": "0.5", "max_tokens": "512",
            "allowed": ["find_order"], "typing": "on", "wait_seconds": "2", "chars_per_second": "30", "max_balloons": "2",
            "sched_enabled": "on", "sched_tz": "America/Sao_Paulo", "day_mon_start": "09:00", "day_mon_end": "18:00",
            "sched_ooh": "Voltamos já."}
    ok = client.post(f"/agents/{aid}", data=form, headers=h)
    assert "Salvo" in ok.text
    with client.app.state.session_factory() as db:
        a = db.get(Agent, aid)
        assert a.name == "Ana Souza" and a.personality == "alegre" and a.allowed_tools == ["find_order"]
        assert a.schedule["days"] == {"mon": ["09:00", "18:00"]} and a.humanization["wait_seconds"] == 2
    for bad in ({"credential_ref": "sk-ant-SEGREDO"}, {"day_tue_start": "18:00", "day_tue_end": "09:00"},
                {"temperature": "9"}, {"wait_seconds": "abc"}, {"provider": "hack"}):
        r = client.post(f"/agents/{aid}", data={**form, **bad}, headers=h)
        assert 'class="error"' in r.text, bad
    assert client.get(f"/agents/{aid}/decisions").status_code == 200
    assert client.get("/agents/nao-existe").status_code == 404


def test_channel_linking_from_agent_page_and_external_channel(client, sidecar):
    h = login(client)
    r = client.post("/channels", data={"name": "Portal", "kind": "external"}, headers=h)
    cid = r.headers["hx-redirect"].rsplit("/", 1)[1]
    assert "/v1/inbound" in client.get(f"/channels/{cid}").text
    aid = client.post("/agents", data={"name": "Ana"}, headers=h).headers["hx-redirect"].rsplit("/", 1)[1]
    form = {"name": "Ana", "provider": "fake", "model": "fake-1", "channels": cid, "typing": "on"}
    assert "Salvo" in client.post(f"/agents/{aid}", data=form, headers=h).text
    with client.app.state.session_factory() as db:
        assert db.get(Channel, cid).agent_id == aid and db.get(Channel, cid).status == "connected"
    form.pop("channels")
    client.post(f"/agents/{aid}", data=form, headers=h)
    with client.app.state.session_factory() as db:
        assert db.get(Channel, cid).agent_id is None  # desvinculou


def test_takeover_from_panel_and_return_to_ai(client, sidecar):
    h = login(client)
    env = setup(client, sidecar, script=[say("Voltei a atender.")])
    inbound(client, env, "oi")
    cid = conv_of(env).id
    assert "IA atendendo" in client.get(f"/inbox/{cid}").text
    client.post(f"/inbox/{cid}/send", data={"text": "Aqui é uma pessoa."}, headers=h)
    assert conv_of(env).mode == "human" and conv_of(env).bot_due_at is None  # responder assume
    assert "Devolver à IA" in client.get(f"/inbox/{cid}").text
    assert client.post(f"/inbox/{cid}/mode", data={"mode": "xyz"}, headers=h).status_code == 422
    client.post(f"/inbox/{cid}/mode", data={"mode": "bot"}, headers=h)
    assert conv_of(env).mode == "bot"
    assert client.post(f"/inbox/{cid}/mode", data={"mode": "bot"}).status_code == 403


def test_approvals_and_decisions_pages_show_data(client, sidecar):
    h, key = keyhdr(client)
    register_tool(client, key, name="refund", confirm=True)
    env = setup(client, sidecar, script=[use("refund", {"order": "7"}), say("Pedi aprovação.")])
    inbound(client, env, "reembolso do 7")
    env.engine.process_due(later())
    page = client.get("/approvals").text
    assert "refund" in page and "Aprovar" in page and "&#34;order&#34;" in page or '"order"' in page
    pid = re.search(r"/approvals/([0-9a-f-]{36})/approve", page).group(1)
    client.post(f"/approvals/{pid}/reject", headers=h)
    assert "rejeitada" in client.get("/approvals").text
    dec = client.get(f"/agents/{env.agent_id}/decisions").text
    assert "reembolso do 7" in dec and "refund" in dec and "Pedi aprovação." in dec
    assert "pede aprovação" in client.get("/tools").text
    with env.sf() as db:
        assert db.scalars(select(AgentRun)).one().tool_calls[0]["status"] == "pending_confirmation"


def test_webhooks_page_creates_endpoint_and_blocks_bad_url(client):
    h = login(client)
    ok = client.post("/webhooks", data={"url": "http://host.local/hooks"}, headers=h)
    assert "whsec_" in ok.text and "host.local" in ok.text
    bad = client.post("/webhooks", data={"url": "javascript:alert(1)"}, headers=h)
    assert 'class="error"' in bad.text and "whsec_" not in bad.text
    assert "host.local" in client.get("/webhooks").text and "whsec_" not in client.get("/webhooks").text  # segredo só 1x


def test_other_workspace_agent_not_reachable_from_panel(client):
    h = login(client)
    from app.models import Workspace
    with client.app.state.session_factory() as db:
        o = Workspace(name="Outro")
        db.add(o)
        db.flush()
        a = Agent(workspace_id=o.id, name="alheio")
        db.add(a)
        db.commit()
        aid = a.id
    # o painel mostra o 1º workspace; o agente do outro não pode ser lido, editado nem ligado
    assert client.get(f"/agents/{aid}").status_code == 404
    assert client.post(f"/agents/{aid}/toggle", headers=h).status_code == 404
    assert client.post(f"/agents/{aid}", data={"name": "x"}, headers=h).status_code == 404
    assert client.get(f"/agents/{aid}/decisions").status_code == 404
