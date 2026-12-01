"""Simulador por API: memória entre mensagens, ferramentas reais marcadas como simulação."""

from __future__ import annotations

import json

import httpx
from test_agent import keyhdr, say, setup, use  # noqa: F401
from test_app import client, sidecar  # noqa: F401


def test_simulation_keeps_context_between_messages(client, sidecar):
    h, key = keyhdr(client)
    env = setup(client, sidecar, script=[say("Oi! Qual o seu pedido?"), say("Certo, pedido 123 anotado.")])
    sim = client.post(f"/v1/agents/{env.agent_id}/simulations", headers=key, json={"name": "Maria"}).json()
    r1 = client.post(f"/v1/simulations/{sim['conversation_id']}/messages", headers=key, json={"text": "oi"}).json()
    assert r1["replies"] == ["Oi! Qual o seu pedido?"] and r1["mode"] == "bot"
    r2 = client.post(f"/v1/simulations/{sim['conversation_id']}/messages", headers=key, json={"text": "é o 123"}).json()
    assert r2["replies"] == ["Certo, pedido 123 anotado."]
    second = json.dumps(env.fake.seen[1]["messages"], ensure_ascii=False)
    assert "oi" in second and "Qual o seu pedido?" in second and "é o 123" in second  # lembra o turno anterior
    assert sidecar.sent == []  # nada sai para o WhatsApp
    assert client.delete(f"/v1/simulations/{sim['conversation_id']}", headers=key).status_code == 204
    assert client.post(f"/v1/simulations/{sim['conversation_id']}/messages", headers=key, json={"text": "x"}).status_code == 404


def test_simulation_real_tools_flag_envelope_and_unknown_contact(client, sidecar):
    h, key = keyhdr(client)
    r = client.put("/v1/tools/find_order", headers=key, json={
        "description": "Consulta", "url": "http://host.local/t", "input_schema": {"type": "object", "properties": {}}})
    assert r.status_code == 200
    env = setup(client, sidecar, script=[use("find_order", {}), say("Achei.")])
    assert client.post(f"/v1/agents/{env.agent_id}/simulations", headers=key, json={"external_id": "nao-existe"}).status_code == 404
    sim = client.post(f"/v1/agents/{env.agent_id}/simulations", headers=key, json={"real_tools": True}).json()
    out = client.post(f"/v1/simulations/{sim['conversation_id']}/messages", headers=key, json={"text": "cadê?"}).json()
    assert out["tool_calls"] == [{"tool": "find_order", "status": "ok"}]
    body = json.loads(env.calls[0].content)
    assert body["simulation"] is True
