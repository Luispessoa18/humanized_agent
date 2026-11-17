from __future__ import annotations

import re

import httpx
from sqlalchemy import select
from test_agent import conv_of, inbound, keyhdr, later, register_tool, say, setup, use  # noqa: F401
from test_app import client, login, make_key, sidecar  # noqa: F401
from test_phase_c import MENU_FLOW, attach_flow

from app.models import (
    Agent, AgentRun, Channel, Contact, Conversation, Delivery, Message, PendingAction, Workspace,
)


def start(client, h, env, **form):
    r = client.post("/simulator/start", data={"agent_id": env.agent_id, "who": "unknown", **form}, headers=h)
    assert r.status_code in (200, 204), r.text
    assert r.headers.get("hx-redirect", "").startswith("/simulator/"), r.text
    return r.headers["hx-redirect"].rsplit("/", 1)[1]


def say_in_sim(client, h, cid, text):
    return client.post(f"/simulator/{cid}/send", data={"text": text}, headers=h)


def sim_conv(env, cid):
    with env.sf() as db:
        return db.get(Conversation, cid)


def hook(client, key):
    return client.post("/v1/webhooks", headers=key, json={"url": "http://crm.local/hook"}).json()


def deliveries(env):
    with env.sf() as db:
        return [d.event for d in db.scalars(select(Delivery))]


def test_pages_need_login_and_csrf(client, sidecar):
    assert client.get("/simulator", follow_redirects=False).headers["location"] == "/login"
    h = login(client)
    env = setup(client, sidecar)
    assert client.get("/simulator").status_code == 200
    assert client.post("/simulator/start", data={"agent_id": env.agent_id}).status_code == 403
    assert 'class="error"' in client.post("/simulator/start", data={"agent_id": "nada"}, headers=h).text


def test_unknown_user_chat_runs_the_real_engine_without_touching_whatsapp_or_webhooks(client, sidecar):
    h, key = keyhdr(client)
    hook(client, key)
    env = setup(client, sidecar, script=[say("Olá! Sou a Ana. Como posso ajudar?")])
    cid = start(client, h, env, name="Maria")
    with env.sf() as db:
        conv = db.get(Conversation, cid)
        assert conv.channel.kind == "sim" and conv.channel.agent_id == env.agent_id
        assert conv.contact.attributes == {"_sim": True} and conv.contact.external_id is None and conv.contact.tags == []
        assert re.fullmatch(r"\+5500\d{9}", conv.contact.phone)
    page = say_in_sim(client, h, cid, "oi, preciso de ajuda")
    assert "Olá! Sou a Ana" in page.text and "preciso de ajuda" in page.text
    assert "<svg" in page.text and "Por dentro" in page.text and "desconhecido" in page.text
    assert sidecar.sent == [] and sidecar.presence_calls == []  # nada foi para o WhatsApp
    assert deliveries(env) == []  # nem message.received nem message.send em webhooks
    assert "Maria" in env.fake.seen[0]["system"] and "oi, preciso de ajuda" in str(env.fake.seen[0]["messages"])
    with env.sf() as db:
        run = db.scalars(select(AgentRun)).one()
        assert run.status == "ok" and run.conversation_id == cid
    assert client.get(f"/simulator/{cid}/body").status_code == 200


def test_test_chats_do_not_show_in_inbox_or_public_api(client, sidecar):
    h, key = keyhdr(client)
    env = setup(client, sidecar, script=[say("oi")])
    inbound(client, env, "mensagem real", "R1")  # conversa real
    cid = start(client, h, env)
    say_in_sim(client, h, cid, "mensagem de teste")
    inbox = client.get("/inbox").text
    assert "mensagem real" in inbox and "mensagem de teste" not in inbox
    convs = client.get("/v1/conversations", headers=key).json()
    assert len(convs) == 1 and convs[0]["last_text"] == "mensagem real"
    assert "Simulador · Ana" in client.get("/simulator").text  # mas aparece em "testes recentes"


def test_registered_customer_gets_crm_data_tags_and_attributes(client, sidecar):
    h, key = keyhdr(client)
    client.post("/v1/contacts", headers=key, json={"external_id": "lead-42", "phone": "+5511988887777", "name": "Maria Souza",
                                                    "tags": ["vip"], "attributes": {"Plano": "Pro"}})
    env = setup(client, sidecar, script=[say("Olá, Maria!")])
    with env.sf() as db:
        cid_contact = db.scalars(select(Contact)).one().id
    cid = start(client, h, env, who="registered", contact_id=cid_contact)
    page = say_in_sim(client, h, cid, "oi")
    system = env.fake.seen[0]["system"]
    assert "Tags: vip" in system and "Plano: Pro" in system and "Maria" in system
    assert "cadastrado" in page.text and "lead-42" in page.text and "Plano: Pro" in page.text
    # recomeçar o mesmo contato apaga o teste anterior e mantém o cadastro
    cid2 = start(client, h, env, who="registered", contact_id=cid_contact)
    assert cid2 != cid
    with env.sf() as db:
        assert db.get(Conversation, cid) is None and db.get(Contact, cid_contact) is not None
        assert db.scalars(select(Message).where(Message.conversation_id == cid)).first() is None


def test_register_on_the_fly_from_the_form(client, sidecar):
    h = login(client)
    env = setup(client, sidecar)
    r = client.post("/simulator/start", data={"agent_id": env.agent_id, "who": "registered"}, headers=h)
    assert 'class="error"' in r.text and "telefone ou o id" in r.text
    cid = start(client, h, env, who="registered", phone="+55 11 97777-6666", external_id="cli-9", name="Carlos",
                tags="vip, b2b,  vip", attrs="Plano=Enterprise\nlixo sem igual\n1ruim=x\nLimite=900")
    with env.sf() as db:
        c = db.get(Conversation, cid).contact
        assert (c.phone, c.external_id, c.name) == ("+5511977776666", "cli-9", "Carlos")
        assert c.tags == ["vip", "b2b"] and c.attributes == {"Plano": "Enterprise", "Limite": "900"}


def test_tools_are_simulated_by_default_and_real_when_asked(client, sidecar):
    h, key = keyhdr(client)
    register_tool(client, key)
    env = setup(client, sidecar, script=[use("find_order", {"order": "1"}), say("ok"), use("find_order", {"order": "2"}, "t2"), say("ok2")])
    cid = start(client, h, env)
    say_in_sim(client, h, cid, "meu pedido 1")
    assert env.calls == []  # sistema real não foi chamado
    assert "simulado" in str(env.fake.seen[1]["messages"][-1]["content"])
    with env.sf() as db:
        assert db.scalars(select(AgentRun)).one().tool_calls[0]["status"] == "ok"
    cid2 = start(client, h, env, real_tools="on", who="unknown")
    say_in_sim(client, h, cid2, "meu pedido 2")
    assert len(env.calls) == 1 and env.calls[0].url.path == "/tools/find_order"  # agora sim
    assert "Ferramentas: reais" in client.get(f"/simulator/{cid2}").text


def test_confirmation_flow_still_works_but_stays_internal(client, sidecar):
    h, key = keyhdr(client)
    register_tool(client, key, name="refund", confirm=True, url="http://host.local/tools/refund")
    hook(client, key)
    env = setup(client, sidecar, script=[use("refund", {"order": "9"}), say("Pedi aprovação à equipe.")])
    cid = start(client, h, env)
    page = say_in_sim(client, h, cid, "quero reembolso do 9")
    assert "aguardando aprovação" in page.text
    with env.sf() as db:
        pa = db.scalars(select(PendingAction)).one()
        assert pa.conversation_id == cid
        pid = pa.id
    assert deliveries(env) == [] and env.calls == []  # nem webhook nem chamada ao sistema
    client.post(f"/approvals/{pid}/approve", headers=h)
    assert env.calls == [] and deliveries(env) == []  # aprovado no teste: continua simulado (ferramentas simuladas)
    with env.sf() as db:
        assert db.get(PendingAction, pid).status == "done"


def test_handoff_stops_bot_and_can_return_to_ai(client, sidecar):
    h, key = keyhdr(client)
    hook(client, key)
    env = setup(client, sidecar, script=[use("handoff_to_human", {"reason": "pediu atendente"}), say("Já chamo alguém."), say("Voltei!")])
    cid = start(client, h, env)
    page = say_in_sim(client, h, cid, "quero um atendente")
    assert "Transferido para uma pessoa" in page.text and "pediu atendente" in page.text and "Voltar para a IA" in page.text
    assert deliveries(env) == []  # sem conversation.handoff para o seu sistema
    n = len(env.fake.seen)
    say_in_sim(client, h, cid, "alô?")
    assert len(env.fake.seen) == n  # em modo humano a IA não responde, como na vida real
    back = client.post(f"/simulator/{cid}/mode", headers=h)
    assert "Transferido" not in back.text and sim_conv(env, cid).mode == "bot"
    assert "Voltei!" in say_in_sim(client, h, cid, "e agora?").text


def test_ignore_hours_option(client, sidecar):
    h = login(client)
    closed = {"enabled": True, "days": {}, "out_of_hours_message": "Voltamos amanhã!", "timezone": "America/Sao_Paulo"}
    env = setup(client, sidecar, schedule=closed, script=[say("Estou aqui!")])
    cid = start(client, h, env)
    assert "Voltamos amanhã!" in say_in_sim(client, h, cid, "oi").text and env.fake.seen == []
    cid2 = start(client, h, env, ignore_hours="on")
    assert "Estou aqui!" in say_in_sim(client, h, cid2, "oi").text


def test_first_message_flow_runs_in_the_simulator(client, sidecar):
    h = login(client)
    env = setup(client, sidecar)
    attach_flow(env, MENU_FLOW)
    cid = start(client, h, env, name="Maria Souza")
    page = say_in_sim(client, h, cid, "oi")
    assert "Olá, Maria! Como posso ajudar?" in page.text and "1. Saber de um pedido" in page.text
    assert env.fake.seen == [] and "no bloco" in page.text  # o fluxo conduziu; estado visível


def test_reset_cleans_everything_and_unknown_contact_disappears(client, sidecar):
    h = login(client)
    env = setup(client, sidecar, script=[say("oi")])
    cid = start(client, h, env)
    say_in_sim(client, h, cid, "teste")
    with env.sf() as db:
        contact_id = db.get(Conversation, cid).contact_id
    assert client.post(f"/simulator/{cid}/reset", headers=h).headers["hx-redirect"] == "/simulator"
    with env.sf() as db:
        assert db.get(Conversation, cid) is None and db.get(Contact, contact_id) is None
        assert not list(db.scalars(select(Message).where(Message.conversation_id == cid)))
        assert not list(db.scalars(select(AgentRun).where(AgentRun.conversation_id == cid)))
    assert client.get(f"/simulator/{cid}").status_code == 404


def test_simulator_cannot_touch_real_or_foreign_conversations(client, sidecar):
    h = login(client)
    env = setup(client, sidecar, script=[say("oi")])
    inbound(client, env, "mensagem real", "R1")
    real = conv_of(env).id
    for path, method in ((f"/simulator/{real}", "get"), (f"/simulator/{real}/body", "get")):
        assert getattr(client, method)(path).status_code == 404
    for path in (f"/simulator/{real}/send", f"/simulator/{real}/reset", f"/simulator/{real}/mode"):
        assert client.post(path, data={"text": "x"}, headers=h).status_code == 404
    assert client.post(f"/simulator/{real}/send", data={"text": "x"}).status_code == 403  # CSRF
    with env.sf() as db:
        assert db.get(Conversation, real) is not None and sidecar.sent == []
    with env.sf() as db:  # agente de outro workspace
        o = Workspace(name="Outro")
        db.add(o)
        db.flush()
        a = Agent(workspace_id=o.id, name="alheio")
        db.add(a)
        db.commit()
        aid = a.id
    assert 'class="error"' in client.post("/simulator/start", data={"agent_id": aid, "who": "unknown"}, headers=h).text
