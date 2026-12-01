"""Contrato: o que a API REALMENTE devolve precisa caber no esquema que a documentação promete,
com o mesmo código de status. Se alguém mudar uma resposta sem atualizar a documentação, quebra aqui."""

from __future__ import annotations

from datetime import timedelta

import httpx
import jsonschema
from pydantic import TypeAdapter
from sqlalchemy import select
from test_agent import keyhdr  # noqa: F401
from test_app import client, login, sidecar  # noqa: F401

from app import apidocs
from app.models import Channel, PendingAction, utcnow

seen: set[tuple[str, str]] = set()


def strict(node):
    """Todo objeto com `properties` passa a proibir campos extras: campo novo sem documentar quebra o teste."""
    if isinstance(node, dict):
        if "properties" in node and "additionalProperties" not in node:
            node = {**node, "additionalProperties": False}
        return {k: strict(v) for k, v in node.items()}
    if isinstance(node, list):
        return [strict(v) for v in node]
    return node


def check(r: httpx.Response, method: str, template: str):
    meta = apidocs.CATALOG[(method, template)]
    seen.add((method, template))
    assert r.status_code == meta["status"], f"{method} {template}: esperado {meta['status']}, veio {r.status_code}: {r.text[:200]}"
    if meta["status"] == 204:
        assert r.content == b""
        return None
    body = r.json()
    TypeAdapter(meta["ok"]).validate_python(body)  # levanta se a resposta real não cabe no esquema documentado
    errors = list(jsonschema.Draft202012Validator(strict(TypeAdapter(meta["ok"]).json_schema())).iter_errors(body))
    assert not errors, f"{method} {template}: {errors[0].message} (campo não documentado ou tipo diferente)"
    return body


def test_every_documented_response_matches_what_the_api_really_returns(client, sidecar):
    seen.clear()
    h, key = keyhdr(client)
    call = lambda m, p, **kw: client.request(m, p, headers=key, **kw)  # noqa: E731

    check(client.get("/health"), "GET", "/health")

    # canais
    ext = check(call("POST", "/v1/channels", json={"name": "Portal", "kind": "external"}), "POST", "/v1/channels")
    bai = check(call("POST", "/v1/channels", json={"name": "Número", "kind": "baileys"}), "POST", "/v1/channels")
    check(call("GET", "/v1/channels"), "GET", "/v1/channels")
    check(call("GET", f"/v1/channels/{ext['id']}"), "GET", "/v1/channels/{channel_id}")
    check(call("GET", f"/v1/channels/{bai['id']}"), "GET", "/v1/channels/{channel_id}")
    check(call("POST", f"/v1/channels/{bai['id']}/start"), "POST", "/v1/channels/{channel_id}/start")
    check(call("POST", f"/v1/channels/{bai['id']}/logout"), "POST", "/v1/channels/{channel_id}/logout")
    check(call("POST", f"/v1/channels/{bai['id']}/start"), "POST", "/v1/channels/{channel_id}/start")

    # agentes
    ag = check(call("POST", "/v1/agents", json={"name": "Ana", "provider": "fake", "model": "fake-1", "allowed_tools": ["*"],
                                                 "humanization": {"wait_seconds": 0, "typing": False}}), "POST", "/v1/agents")
    check(call("GET", "/v1/agents"), "GET", "/v1/agents")
    check(call("GET", f"/v1/agents/{ag['id']}"), "GET", "/v1/agents/{agent_id}")
    check(call("PATCH", f"/v1/agents/{ag['id']}", json={"personality": "calorosa"}), "PATCH", "/v1/agents/{agent_id}")
    check(call("POST", f"/v1/channels/{ext['id']}/agent", json={"agent_id": ag["id"]}), "POST", "/v1/channels/{channel_id}/agent")

    # contatos, mensagens e conversas
    check(call("POST", "/v1/contacts", json={"external_id": "lead-1", "phone": "+5511988887777", "name": "Maria",
                                              "tags": ["vip"], "attributes": {"Plano": "Pro"}}), "POST", "/v1/contacts")
    check(call("POST", "/v1/inbound", json={"channel_id": ext["id"], "message_id": "m1", "phone": "+5511988887777", "text": "oi"}),
          "POST", "/v1/inbound")
    client.app.state.engine.process_due(utcnow() + timedelta(seconds=300))  # a IA responde (provedor de teste)
    convs = check(call("GET", "/v1/conversations"), "GET", "/v1/conversations")
    cid = convs[0]["id"]
    msgs = check(call("GET", f"/v1/conversations/{cid}/messages"), "GET", "/v1/conversations/{conversation_id}/messages")
    assert {m["direction"] for m in msgs} == {"in", "out"}  # entrou e a IA respondeu
    check(call("PUT", f"/v1/conversations/{cid}/mode", json={"mode": "human"}), "PUT", "/v1/conversations/{conversation_id}/mode")
    with client.app.state.session_factory() as db:
        db.get(Channel, bai["id"]).status = "connected"
        db.commit()
    check(call("POST", "/v1/messages", json={"channel_id": bai["id"], "to": "+5511977776666", "text": "Olá!"}), "POST", "/v1/messages")
    sent = check(call("POST", "/v1/messages", json={"channel_id": bai["id"], "to": "+5511977776666", "text": "Segue",
                                                    "media": {"base64": "iVBORw0KGgo=", "mime": "image/png"}}),
                 "POST", "/v1/messages")
    check(call("GET", f"/v1/media/{sent['id']}"), "GET", "/v1/media/{message_id}")
    runs = check(call("GET", f"/v1/agents/{ag['id']}/runs"), "GET", "/v1/agents/{agent_id}/runs")
    sim = check(call("POST", f"/v1/agents/{ag['id']}/simulations", json={"name": "Teste"}), "POST", "/v1/agents/{agent_id}/simulations")
    check(call("POST", f"/v1/simulations/{sim['conversation_id']}/messages", json={"text": "oi"}),
          "POST", "/v1/simulations/{conversation_id}/messages")
    check(call("DELETE", f"/v1/simulations/{sim['conversation_id']}"), "DELETE", "/v1/simulations/{conversation_id}")
    assert runs and runs[0]["trace"]

    # conhecimento
    k = check(call("POST", f"/v1/agents/{ag['id']}/knowledge", json={"title": "Prazo", "answer": "Até 1 dia útil.", "ref": "a1"}),
              "POST", "/v1/agents/{agent_id}/knowledge")
    check(call("PUT", f"/v1/agents/{ag['id']}/knowledge/a2", json={"title": "Taxa", "answer": "0,99%.", "approve": True}),
          "PUT", "/v1/agents/{agent_id}/knowledge/{ref}")
    check(call("POST", f"/v1/agents/{ag['id']}/knowledge/import", json={"entries": [{"title": "T", "answer": "A"}]}),
          "POST", "/v1/agents/{agent_id}/knowledge/import")
    check(call("GET", f"/v1/agents/{ag['id']}/knowledge"), "GET", "/v1/agents/{agent_id}/knowledge")
    check(call("POST", f"/v1/agents/{ag['id']}/knowledge/search", json={"query": "taxa"}), "POST", "/v1/agents/{agent_id}/knowledge/search")
    check(call("PATCH", f"/v1/knowledge/{k['id']}", json={"answer": "Até 2 dias úteis."}), "PATCH", "/v1/knowledge/{entry_id}")
    check(call("POST", f"/v1/knowledge/{k['id']}/approve"), "POST", "/v1/knowledge/{entry_id}/approve")
    check(call("POST", f"/v1/knowledge/{k['id']}/archive"), "POST", "/v1/knowledge/{entry_id}/archive")
    check(call("DELETE", f"/v1/knowledge/{k['id']}"), "DELETE", "/v1/knowledge/{entry_id}")

    # fluxos
    check(call("PUT", "/v1/flows/Triagem", json={"definition": apidocs.FLOW_DEF}), "PUT", "/v1/flows/{name}")
    check(call("GET", "/v1/flows"), "GET", "/v1/flows")

    # conexões, ferramentas, chaves
    check(call("PUT", "/v1/connections/crm", json={"base_url": "https://api.seucrm.example/v1", "auth_type": "bearer",
                                                     "credential": "crm_live_0123456789abcdef"}), "PUT", "/v1/connections/{name}")
    check(call("GET", "/v1/connections"), "GET", "/v1/connections")
    check(call("POST", "/v1/connections/crm/test", json={"path": "/me"}), "POST", "/v1/connections/{name}/test")
    host = check(call("PUT", "/v1/tools/consultar", json={"description": "Consulta", "url": "http://127.0.0.1:9/tool",
                                                           "input_schema": apidocs.TOOL_SCHEMA}), "PUT", "/v1/tools/{name}")
    assert host["secret"]
    http_tool = check(call("PUT", "/v1/tools/mudar_etapa", json={
        "kind": "http", "description": "Muda etapa", "input_schema": {"type": "object", "properties": {"stage": {"type": "string"}}, "required": ["stage"]},
        "http": {"connection": "crm", "method": "POST", "path": "/leads/{contact.external_id}/stage", "body": {"stage": "{args.stage}"}}}),
        "PUT", "/v1/tools/{name}")
    assert http_tool["requires_confirmation"] is True and "secret" not in http_tool
    check(call("GET", "/v1/tools"), "GET", "/v1/tools")
    check(call("PUT", "/v1/provider-keys/9router", json={"credential": "sk-test-0123456789", "base_url": "http://router.example.com:1/v1"}),
          "PUT", "/v1/provider-keys/{provider}")
    check(call("GET", "/v1/provider-keys"), "GET", "/v1/provider-keys")

    # webhooks
    w = check(call("POST", "/v1/webhooks", json={"url": "http://127.0.0.1:9/hook"}), "POST", "/v1/webhooks")
    check(call("GET", "/v1/webhooks"), "GET", "/v1/webhooks")

    # aprovações
    with client.app.state.session_factory() as db:
        for _ in range(2):
            db.add(PendingAction(workspace_id=db.scalars(select(Channel)).first().workspace_id, conversation_id=cid,
                                 tool_name="consultar", arguments={"order": "1"}))
        db.commit()
    pend = check(call("GET", "/v1/pending-actions"), "GET", "/v1/pending-actions")
    check(call("POST", f"/v1/pending-actions/{pend[0]['id']}/approve"), "POST", "/v1/pending-actions/{pa_id}/approve")
    check(call("POST", f"/v1/pending-actions/{pend[1]['id']}/reject"), "POST", "/v1/pending-actions/{pa_id}/reject")

    # limpeza (também documentada)
    check(call("DELETE", f"/v1/webhooks/{w['id']}"), "DELETE", "/v1/webhooks/{webhook_id}")
    check(call("DELETE", "/v1/tools/consultar"), "DELETE", "/v1/tools/{name}")
    check(call("DELETE", "/v1/tools/mudar_etapa"), "DELETE", "/v1/tools/{name}")
    check(call("DELETE", "/v1/connections/crm"), "DELETE", "/v1/connections/{name}")
    check(call("DELETE", "/v1/flows/Triagem"), "DELETE", "/v1/flows/{name}")
    check(call("DELETE", "/v1/provider-keys/9router"), "DELETE", "/v1/provider-keys/{provider}")

    # nenhuma operação documentada ficou sem ser exercitada
    assert seen == set(apidocs.CATALOG), sorted(set(apidocs.CATALOG) - seen)
