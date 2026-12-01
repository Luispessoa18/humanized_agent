from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from test_agent import inbound, keyhdr, later, setup  # noqa: F401
from test_app import client, login, sidecar  # noqa: F401

from app.ai import providers
from app.ai.providers import CredentialError, normalize_base, provider_for

KEY = "sk-test-0123456789abcdef-SECRETO"
SETTINGS = SimpleNamespace(local_llm_url="http://127.0.0.1:8080")


def agent(provider, **kw):
    base = dict(provider=provider, model="m", max_tokens=100, temperature=0.2, credential_ref=None, base_url=None)
    return SimpleNamespace(**{**base, **kw})


def run(a, handler, monkeypatch=None, tools=None):
    seen: list[httpx.Request] = []

    def h(req):
        seen.append(req)
        return handler(req)

    p = provider_for(a, SETTINGS, transport=httpx.MockTransport(h))
    return p, seen, p.complete(system="sys", messages=[{"role": "user", "content": "oi"}], tools=tools or [])


OK = lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "ola"}, "finish_reason": "stop"}],
                                           "usage": {"prompt_tokens": 5, "completion_tokens": 2}})


def test_normalize_base():
    assert normalize_base("http://127.0.0.1:8080") == "http://127.0.0.1:8080/v1"
    assert normalize_base("http://router.example.com:20128/v1/") == "http://router.example.com:20128/v1"
    assert normalize_base("https://openrouter.ai/api/v1") == "https://openrouter.ai/api/v1"


def test_9router_sends_key_in_header_to_the_right_url(monkeypatch):
    monkeypatch.setenv("NINEROUTER_API_KEY", KEY)
    p, seen, res = run(agent("9router", base_url="http://router.example.com:20128/v1", model="oc/deepseek-v4.1-flash-free"), OK)
    r = seen[0]
    assert str(r.url) == "http://router.example.com:20128/v1/chat/completions" and r.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(r.content)
    assert body["model"] == "oc/deepseek-v4.1-flash-free" and KEY not in r.content.decode()  # a chave não vai no corpo/prompt
    assert res.text == "ola" and (res.input_tokens, res.output_tokens) == (5, 2)


def test_openrouter_defaults_and_custom_reference(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    _, seen, _ = run(agent("openrouter", model="openai/gpt-4o-mini"), OK)
    assert str(seen[0].url) == "https://openrouter.ai/api/v1/chat/completions"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}" and seen[0].headers["x-title"] == "WA-agent"
    monkeypatch.setenv("MINHA_CHAVE", "outra-chave-123456")
    _, seen, _ = run(agent("openrouter", credential_ref="env:MINHA_CHAVE"), OK)
    assert seen[0].headers["authorization"] == "Bearer outra-chave-123456"


def test_missing_key_or_url_fails_without_leaking(monkeypatch):
    monkeypatch.delenv("NINEROUTER_API_KEY", raising=False)
    with pytest.raises(CredentialError) as e:
        provider_for(agent("9router", base_url="http://x:1/v1"), SETTINGS)
    assert "NINEROUTER_API_KEY" in str(e.value)  # diz qual variável falta, nunca um valor
    monkeypatch.setenv("NINEROUTER_API_KEY", KEY)
    with pytest.raises(CredentialError, match="endereço"):
        provider_for(agent("9router"), SETTINGS)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(CredentialError):
        provider_for(agent("openrouter"), SETTINGS)
    with pytest.raises(CredentialError):
        provider_for(agent("inexistente"), SETTINGS)


def test_local_needs_no_key_and_keeps_old_address():
    _, seen, _ = run(agent("local"), OK)
    assert str(seen[0].url) == "http://127.0.0.1:8080/v1/chat/completions" and "authorization" not in seen[0].headers


def test_transient_errors_are_retried_once(monkeypatch):
    monkeypatch.setattr(providers.time, "sleep", lambda s: None)
    monkeypatch.setenv("NINEROUTER_API_KEY", KEY)
    calls = []

    def flaky(req):
        calls.append(1)
        return httpx.Response(503) if len(calls) == 1 else OK(req)

    _, _, res = run(agent("9router", base_url="http://x:1/v1"), flaky)
    assert res.text == "ola" and len(calls) == 2
    calls.clear()
    with pytest.raises(httpx.HTTPStatusError):  # 401 não é transitório: falha direto
        run(agent("9router", base_url="http://x:1/v1"), lambda r: (calls.append(1), httpx.Response(401))[1])
    assert len(calls) == 1
    calls.clear()
    with pytest.raises(httpx.HTTPStatusError):  # duas falhas seguidas: desiste
        run(agent("9router", base_url="http://x:1/v1"), lambda r: (calls.append(1), httpx.Response(502))[1])
    assert len(calls) == 2


def test_tool_calls_and_reasoning_models_are_parsed(monkeypatch):
    monkeypatch.setenv("NINEROUTER_API_KEY", KEY)
    tool_resp = lambda req: httpx.Response(200, json={"choices": [{"message": {
        "content": None, "reasoning_content": "pensando...",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "find_order", "arguments": '{"order":"123"}'}}]},
        "finish_reason": "tool_calls"}]})
    tools = [{"name": "find_order", "description": "d", "input_schema": {"type": "object", "properties": {}}}]
    _, seen, res = run(agent("9router", base_url="http://x:1/v1"), tool_resp, tools=tools)
    assert res.tool_uses[0].name == "find_order" and res.tool_uses[0].input == {"order": "123"} and res.stop_reason == "tool_use"
    assert "pensando" not in json.dumps(res.content)  # o raciocínio interno nunca vira resposta
    assert json.loads(seen[0].content)["tools"][0]["function"]["name"] == "find_order"
    bad = lambda req: httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
        {"function": {"name": "x", "arguments": "{nao json"}}]}}]})
    with pytest.raises(providers.ProviderError):
        run(agent("9router", base_url="http://x:1/v1"), bad)
    with pytest.raises(providers.ProviderError):
        run(agent("9router", base_url="http://x:1/v1"), lambda r: httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}))


def test_api_requires_address_for_9router_and_accepts_new_providers(client):
    h, key = keyhdr(client)
    assert client.post("/v1/agents", headers=key, json={"name": "A", "provider": "9router", "model": "oc/x"}).status_code == 422
    aid = client.post("/v1/agents", headers=key, json={"name": "A", "provider": "fake"}).json()["id"]
    assert client.patch(f"/v1/agents/{aid}", headers=key, json={"provider": "9router"}).status_code == 422
    ok = client.patch(f"/v1/agents/{aid}", headers=key, json={"provider": "9router", "base_url": "http://router.example.com:20128/v1",
                                                              "credential_ref": "env:NINEROUTER_API_KEY"})
    assert ok.status_code == 200 and ok.json()["provider"] == "9router"
    assert client.patch(f"/v1/agents/{aid}", headers=key, json={"credential_ref": KEY}).status_code == 422  # chave crua: não
    assert client.patch(f"/v1/agents/{aid}", headers=key, json={"provider": "openrouter", "model": "openai/gpt-4o-mini"}).status_code == 200
    assert client.patch(f"/v1/agents/{aid}", headers=key, json={"provider": "inventado"}).status_code == 422


def test_agent_with_9router_answers_through_the_engine(client, sidecar, monkeypatch):
    monkeypatch.setenv("NINEROUTER_API_KEY", KEY)
    seen = []

    def router(req):
        seen.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Olá! Posso ajudar?"}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 50, "completion_tokens": 6}})

    env = setup(client, sidecar)
    env.engine.provider_factory = lambda a, s: provider_for(a, s, transport=httpx.MockTransport(router))
    with env.sf() as db:
        from app.models import Agent
        ag = db.get(Agent, env.agent_id)
        ag.provider, ag.model, ag.base_url, ag.credential_ref = "9router", "oc/deepseek-v4.1-flash-free", "http://router.example.com:20128/v1", "env:NINEROUTER_API_KEY"
        db.commit()
    inbound(client, env, "oi")
    env.engine.process_due(later())
    assert sidecar.sent[-1][2] == "Olá! Posso ajudar?"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    sent_text = seen[0].content.decode()
    assert KEY not in sent_text and "oi" in sent_text  # o texto do cliente vai; a chave não
    # chave ausente → o cliente não fica sem retorno e a trilha não carrega segredo
    monkeypatch.delenv("NINEROUTER_API_KEY")
    inbound(client, env, "alguém?", "M2")
    env.engine.process_due(later())
    from sqlalchemy import select
    from app.models import AgentRun, Conversation
    with env.sf() as db:
        runs = list(db.scalars(select(AgentRun).order_by(AgentRun.created_at)))
        assert runs[-1].status == "error" and "NINEROUTER_API_KEY" in runs[-1].error and KEY not in json.dumps([r.error for r in runs])
        assert db.scalars(select(Conversation)).first().mode == "human"


def test_new_presets_and_base_paths():
    from app.ai.providers import NEEDS_URL, OPENAI_PRESETS, PROVIDERS

    assert {"openai", "gemini", "custom"} <= set(PROVIDERS)
    assert normalize_base("https://generativelanguage.googleapis.com/v1beta/openai/") == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert normalize_base("https://api.groq.com/openai/v1") == "https://api.groq.com/openai/v1"
    assert "custom" in NEEDS_URL and "9router" in NEEDS_URL and "gemini" not in NEEDS_URL
    assert OPENAI_PRESETS["openai"]["base_url"] == "https://api.openai.com/v1"


def test_gemini_and_custom_use_their_endpoint():
    g = agent("gemini", model="gemini-2.5-flash")
    g.resolved_key = "AIza-teste"
    p = provider_for(g, SETTINGS)
    assert str(p._client.base_url).rstrip("/") == "https://generativelanguage.googleapis.com/v1beta/openai"
    p = provider_for(agent("custom", base_url="https://api.deepseek.com", model="deepseek-chat"), SETTINGS)
    assert str(p._client.base_url).rstrip("/") == "https://api.deepseek.com/v1"
    with pytest.raises(CredentialError):
        provider_for(agent("custom", model="x"), SETTINGS)
