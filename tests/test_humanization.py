from __future__ import annotations

import random
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import select
from test_agent import conv_of, event, inbound, keyhdr, later, say, setup  # noqa: F401
from test_app import client, login, sidecar  # noqa: F401
from test_simulator import say_in_sim, start

from app import humanize
from app.models import Agent, AgentRun, Channel, Conversation, Delivery, Message, utcnow

LONG = ("Claro! Vou te explicar com calma como funciona o prazo de liquidação do seu saque e o que acompanhar no painel " * 4)


# ── Cálculos puros ───────────────────────────────────────────────────────────


def test_defaults_are_the_requested_ones():
    d = humanize.effective(None)
    assert d["typing"] is True and d["chars_per_second"] == 4 and d["max_balloons"] == 3
    assert d["read_delay"] == {"enabled": True, "idle_after_seconds": 300, "cold_min": 30, "cold_max": 90, "warm_min": 2, "warm_max": 6}
    a, b = humanize.effective(None), humanize.effective(None)
    a["read_delay"]["cold_min"] = 1
    assert b["read_delay"]["cold_min"] == 30  # nada compartilhado entre cópias


def test_old_agents_get_the_new_defaults_without_losing_their_choices():
    old = {"wait_seconds": 8, "typing": False, "chars_per_second": 25, "max_balloons": 2}  # formato da versão anterior
    e = humanize.effective(old)
    assert e["wait_seconds"] == 8 and e["typing"] is False and e["max_balloons"] == 2  # o que o dono escolheu fica
    assert e["chars_per_second"] == 4 and e["read_delay"]["cold_max"] == 90  # o padrão rápido demais foi trocado
    new_style = {**humanize.effective(None), "chars_per_second": 10}
    assert humanize.effective(new_style)["chars_per_second"] == 10  # escolha explícita no formato novo é respeitada


def test_cold_vs_warm_read_delay_ranges():
    hz = humanize.effective(None)
    r = random.Random(1)
    for _ in range(200):
        kind, s = humanize.plan_read(hz, 3600, r)
        assert kind == "cold" and 30 <= s <= 90
        kind, s = humanize.plan_read(hz, 40, r)
        assert kind == "warm" and 2 <= s <= 6
    assert humanize.plan_read(hz, None, r)[0] == "cold"  # primeira mensagem: ninguém estava olhando
    assert humanize.plan_read(hz, 300, r)[0] == "warm" and humanize.plan_read(hz, 301, r)[0] == "cold"  # limite da "conversa parada"
    off = humanize.effective({"read_delay": {"enabled": False}})
    assert humanize.plan_read(off, 9999, r) == ("off", 0.0)
    cold_sample = {humanize.plan_read(hz, 9999, r)[1] for _ in range(50)}
    assert len(cold_sample) > 30  # é aleatório de verdade, não um valor fixo


def test_typing_time_is_proportional_random_and_clamped():
    hz = humanize.effective(None)
    r = random.Random(2)
    short = [humanize.typing_seconds("x" * 20, hz, r) for _ in range(300)]  # 20 caracteres a 4/s = 5 s ±30%
    assert all(3.5 <= s <= 6.5 for s in short) and len(set(short)) > 20 and 4.6 < sum(short) / len(short) < 5.4
    mid = [humanize.typing_seconds("x" * 60, hz, r) for _ in range(300)]  # 15 s ±30%
    assert 14 < sum(mid) / len(mid) < 16 and sum(mid) > sum(short)  # maior texto, mais tempo
    assert all(humanize.typing_seconds("x" * 5000, hz, r) == 25 for _ in range(20))  # teto
    assert all(humanize.typing_seconds("oi", hz, r) == 1.5 for _ in range(20))  # piso: nunca instantâneo
    fast = humanize.validate({"chars_per_second": 40, "typing_jitter": 0}, None)
    assert humanize.typing_seconds("x" * 80, fast, r) == 2.0
    assert 0.6 <= humanize.pause_between_balloons(r) <= 1.6


def test_validation_messages_and_partial_merge():
    base = humanize.effective(None)
    merged = humanize.validate({"read_delay": {"cold_max": 120}}, base)
    assert merged["read_delay"]["cold_max"] == 120 and merged["read_delay"]["cold_min"] == 30 and merged["chars_per_second"] == 4
    bad = [({"chars_per_second": 0}, "Velocidade"), ({"typing_jitter": 2}, "Variação"), ({"wait_seconds": 99}, "Espera"),
           ({"min_typing_seconds": 10, "max_typing_seconds": 5}, "mínimo"), ({"max_balloons": 9}, "Balões"),
           ({"read_delay": {"cold_min": 100, "cold_max": 50}}, "mínimo não pode"), ({"read_delay": {"warm_max": 500}}, "entre"),
           ({"read_delay": {"idle_after_seconds": 5}}, "parada"), ({"chars_per_second": "rápido"}, "número")]
    for patch, frag in bad:
        with pytest.raises(ValueError, match=frag):
            humanize.validate(patch, base)


# ── Agendamento da resposta (quando a IA vai "olhar" o chat) ─────────────────


def due_in(env):
    c = conv_of(env)
    return (humanize.aware(c.bot_due_at) - utcnow()).total_seconds(), c


def test_first_message_waits_cold_30_to_90_seconds_plus_joining_window(client, sidecar):
    env = setup(client, sidecar, script=[say("ok")])
    inbound(client, env, "oi", "M1")
    secs, c = due_in(env)
    assert 4 + 30 - 2 <= secs <= 4 + 90 + 1, secs  # espera de juntar (4) + leitura fria (30-90)
    assert c.meta["plan"]["kind"] == "cold" and 30 <= c.meta["plan"]["read_seconds"] <= 90
    assert env.engine.process_due(utcnow() + timedelta(seconds=20)) == 0 and sidecar.sent == []  # ainda "não viu"
    assert env.engine.process_due(utcnow() + timedelta(seconds=120)) == 1 and sidecar.sent  # viu e respondeu


def test_open_chat_answers_fast_and_idle_chat_is_cold_again(client, sidecar):
    env = setup(client, sidecar, script=[say("a"), say("b"), say("c")])
    inbound(client, env, "oi", "M1")
    env.engine.process_due(later())
    with env.sf() as db:  # a conversa está "quente": a última troca foi há 40 s
        for m in db.scalars(select(Message)):
            m.created_at = utcnow() - timedelta(seconds=40)
        db.commit()
    inbound(client, env, "e o prazo?", "M2")
    secs, c = due_in(env)
    assert c.meta["plan"]["kind"] == "warm" and 4 + 2 - 1 <= secs <= 4 + 6 + 1, secs  # só leitura curta
    env.engine.process_due(later())
    with env.sf() as db:  # agora some por 1 hora
        for m in db.scalars(select(Message)):
            m.created_at = utcnow() - timedelta(hours=1)
        db.commit()
    inbound(client, env, "voltei", "M3")
    secs, c = due_in(env)
    assert c.meta["plan"]["kind"] == "cold" and secs >= 4 + 30 - 2


def test_messages_sent_while_waiting_extend_joining_but_do_not_reroll_reading(client, sidecar):
    env = setup(client, sidecar, script=[say("ok")])
    inbound(client, env, "oi", "M1")
    first = conv_of(env)
    plan, due1 = dict(first.meta["plan"]), humanize.aware(first.bot_due_at)
    inbound(client, env, "tudo bem?", "M2")
    second = conv_of(env)
    assert second.meta["plan"] == plan  # a leitura NÃO é sorteada de novo
    assert humanize.aware(second.bot_due_at) >= due1  # e a espera nunca encurta


def test_read_delay_can_be_turned_off_and_typing_off_means_no_waiting(client, sidecar):
    env = setup(client, sidecar, script=[say("Resposta um.\n\nResposta dois.")])
    with env.sf() as db:
        db.get(Agent, env.agent_id).humanization = {**humanize.effective(None), "read_delay": {**humanize.effective(None)["read_delay"], "enabled": False},
                                                    "typing": False}
        db.commit()
    inbound(client, env, "oi", "M1")
    secs, c = due_in(env)
    assert 2.5 <= secs <= 4.5 and c.meta["plan"] == {"kind": "off", "read_seconds": 0.0}  # só o tempo de juntar
    env.engine.process_due(later())
    assert env.sleeps == [] and sidecar.presence_calls == [] and len(sidecar.sent) == 2  # sem digitação nem tique azul


# ── Como a resposta é entregue ───────────────────────────────────────────────


def test_reads_first_then_types_per_balloon_for_a_realistic_time(client, sidecar, monkeypatch):
    monkeypatch.setattr(humanize, "rng", random.Random(5))
    env = setup(client, sidecar, script=[say("Oi! Tudo bem por aqui.\n\nMe conta: qual o ID da transação que deu erro?")])
    inbound(client, env, "oi", "M1")
    env.engine.process_due(later())
    assert sidecar.presence_calls[0][2:] == ("M1", False)  # 1º: marca como lida (tique azul), sem "digitando"
    assert [c[3] for c in sidecar.presence_calls[1:]] == [True, True]  # depois "digitando…" a cada balão
    typing1, pause, typing2 = env.sleeps
    assert 0.6 <= pause <= 1.6
    b1, b2 = "Oi! Tudo bem por aqui.", "Me conta: qual o ID da transação que deu erro?"
    assert 1.5 <= typing1 <= max(1.5, len(b1) / 4 * 1.3) and 1.5 <= typing2 <= len(b2) / 4 * 1.3 + 0.1
    assert typing2 > typing1  # texto maior leva mais tempo
    assert [t[2] for t in sidecar.sent] == [b1, b2]


def test_time_the_model_already_spent_counts_as_typing_time(client, sidecar, monkeypatch):
    monkeypatch.setattr(humanize, "rng", random.Random(9))
    env = setup(client, sidecar, script=[say("x" * 40)])
    drawn: list[float] = []
    real = humanize.typing_seconds
    monkeypatch.setattr(humanize, "typing_seconds", lambda *a, **k: drawn.append(real(*a, **k)) or drawn[-1])
    ticks = iter([0.0, 6.0, 6.0, 6.0, 6.0, 6.0])  # o modelo levou 6 s entre o início e o envio
    env.engine.clock = lambda: next(ticks, 6.0)
    inbound(client, env, "oi", "M1")
    env.engine.process_due(later())
    assert drawn and env.sleeps[0] == pytest.approx(max(0.8, drawn[0] - 6.0), abs=0.11) and env.sleeps[0] < drawn[0]  # descontou os 6 s


def test_long_replies_never_make_the_customer_wait_more_than_the_cap(client, sidecar):
    env = setup(client, sidecar, script=[say(LONG)])
    inbound(client, env, "explique", "M1")
    env.engine.process_due(later())
    assert env.sleeps and max(env.sleeps) <= 25 and sidecar.sent


def test_external_channel_waits_but_has_no_presence(client, sidecar):
    env = setup(client, sidecar, kind="external", script=[say("Resposta pelo portal, em um balão só.")])
    inbound(client, env, "oi", "M1")
    env.engine.process_due(later())
    assert sidecar.presence_calls == [] and len(env.sleeps) == 1 and env.sleeps[0] >= 1.5  # o atraso vale; não há "digitando"
    with env.sf() as db:
        assert db.scalars(select(Message).where(Message.direction == "out")).first() is not None


def test_simulator_shows_the_plan_without_really_waiting(client, sidecar):
    h = login(client)
    env = setup(client, sidecar, script=[say("Olá! Posso ajudar?\n\nMe diga o que aconteceu.")])
    cid = start(client, h, env)
    page = say_in_sim(client, h, cid, "oi")
    assert env.sleeps == [] and sidecar.presence_calls == []  # nada de espera real no teste
    with env.sf() as db:
        t = [s for s in db.scalars(select(AgentRun)).one().trace if s["step"] == "timing"][0]
    assert t["simulated"] is True and t["kind"] == "cold" and 30 <= t["read_seconds"] <= 90 and len(t["typing_seconds"]) == 2
    assert "Tempo" in page.text and "leria em" in page.text  # o painel mostra como seria de verdade


def test_second_turn_in_simulator_is_warm(client, sidecar):
    h = login(client)
    env = setup(client, sidecar, script=[say("a"), say("b")])
    cid = start(client, h, env)
    say_in_sim(client, h, cid, "oi")
    say_in_sim(client, h, cid, "e agora?")
    with env.sf() as db:
        kinds = [next(s for s in r.trace if s["step"] == "timing")["kind"] for r in db.scalars(select(AgentRun).order_by(AgentRun.created_at))]
    assert kinds == ["cold", "warm"]


# ── Paralelismo: esperar "ler/digitar" não pode travar as outras conversas ───


def test_a_slow_conversation_does_not_block_the_others(client, sidecar):
    env = setup(client, sidecar, script=[say("lenta"), say("rápida")])
    gate, started = threading.Event(), threading.Event()

    def slow_sleep(secs):  # a 1ª conversa fica "digitando" até liberarmos
        started.set()
        gate.wait(10)

    env.engine.sleep = slow_sleep
    inbound(client, env, "oi", "A1", "+5511911110000")
    pool = ThreadPoolExecutor(max_workers=4)
    try:
        assert env.engine.dispatch_due(pool, utcnow() + timedelta(seconds=300)) == 1
        assert started.wait(5)  # a conversa lenta está dormindo dentro do envio
        assert env.engine.dispatch_due(pool, utcnow() + timedelta(seconds=300)) == 0  # não despacha a mesma duas vezes
        env.engine.sleep = lambda s: None  # a próxima não espera
        inbound(client, env, "oi também", "B1", "+5511922220000")
        assert env.engine.dispatch_due(pool, utcnow() + timedelta(seconds=300)) == 1
        for _ in range(100):  # a rápida termina enquanto a lenta continua presa
            if any(t[2] == "rápida" for t in sidecar.sent):
                break
            threading.Event().wait(0.05)
        assert any(t[2] == "rápida" for t in sidecar.sent) and not any(t[2] == "lenta" for t in sidecar.sent)
    finally:
        gate.set()
        pool.shutdown(wait=True)
    assert any(t[2] == "lenta" for t in sidecar.sent)
    assert env.engine._inflight == set()


# ── Configuração pela API e pelo painel ──────────────────────────────────────


def test_api_merges_partial_humanization_and_rejects_bad_values(client):
    h, key = keyhdr(client)
    a = client.post("/v1/agents", headers=key, json={"name": "Ana", "provider": "fake"}).json()
    assert a["humanization"] == humanize.effective(None)  # todo agente novo já nasce com o padrão pedido
    r = client.patch(f"/v1/agents/{a['id']}", headers=key, json={"humanization": {"read_delay": {"cold_min": 45, "cold_max": 120}, "chars_per_second": 6}}).json()
    rd = r["humanization"]["read_delay"]
    assert (rd["cold_min"], rd["cold_max"], rd["warm_min"], rd["idle_after_seconds"]) == (45, 120, 2, 300) and r["humanization"]["chars_per_second"] == 6
    for bad in ({"read_delay": {"cold_min": 200, "cold_max": 100}}, {"chars_per_second": 0}, {"typing_jitter": 5}, {"max_balloons": 20}):
        assert client.patch(f"/v1/agents/{a['id']}", headers=key, json={"humanization": bad}).status_code == 422, bad
    assert client.get(f"/v1/agents/{a['id']}", headers=key).json()["humanization"]["chars_per_second"] == 6  # recusado não alterou


def test_panel_form_edits_reading_and_typing(client, sidecar):
    h = login(client)
    aid = client.post("/agents", data={"name": "Ana"}, headers=h).headers["hx-redirect"].rsplit("/", 1)[1]
    page = client.get(f"/agents/{aid}").text
    for frag in ("Tempo de leitura", "Conversa parada", "Chat aberto", "Velocidade de digitação"):
        assert frag in page, frag
    form = {"name": "Ana", "provider": "fake", "model": "fake-1", "typing": "on", "read_enabled": "on", "chars_per_second": "5",
            "typing_jitter": "0.2", "min_typing": "2", "max_typing": "20", "idle_after": "600", "cold_min": "40", "cold_max": "80",
            "warm_min": "1", "warm_max": "3", "wait_seconds": "3", "max_balloons": "2"}
    assert "Salvo" in client.post(f"/agents/{aid}", data=form, headers=h).text
    with client.app.state.session_factory() as db:
        hz = db.get(Agent, aid).humanization
        assert hz["chars_per_second"] == 5 and hz["typing_jitter"] == 0.2 and hz["max_typing_seconds"] == 20
        assert hz["read_delay"] == {"enabled": True, "idle_after_seconds": 600, "cold_min": 40, "cold_max": 80, "warm_min": 1, "warm_max": 3}
    off = {k: v for k, v in form.items() if k != "read_enabled"}
    client.post(f"/agents/{aid}", data=off, headers=h)
    with client.app.state.session_factory() as db:
        assert db.get(Agent, aid).humanization["read_delay"]["enabled"] is False
    r = client.post(f"/agents/{aid}", data={**form, "cold_min": "100", "cold_max": "50"}, headers=h)
    assert 'class="error"' in r.text and "mínimo" in r.text
    assert 'class="error"' in client.post(f"/agents/{aid}", data={**form, "chars_per_second": "abc"}, headers=h).text
