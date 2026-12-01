from __future__ import annotations

import json
import re

import httpx
import pytest
from sqlalchemy import select
from test_agent import inbound, keyhdr, later, setup  # noqa: F401
from test_app import client, login, sidecar  # noqa: F401

from app.ai.providers import CredentialError, provider_for
from app.models import Agent, AgentRun, ProviderKey, Workspace

KEY = "sk-minha-chave-9router-0123456789"
URL = "http://router.example.com:20128/v1"


def put_key(client, key, provider="9router", **body):
    return client.put(f"/v1/provider-keys/{provider}", headers=key, json=body)


def test_key_is_encrypted_write_only_and_listed_by_hint(client):
    h, key = keyhdr(client)
    r = put_key(client, key, credential=KEY, base_url=URL)
    assert r.status_code == 200 and r.json() == {"provider": "9router", "has_key": True,
                                                  "credential_hint": KEY[-4:], "base_url": URL}
    listing = client.get("/v1/provider-keys", headers=key).json()
    assert [p["provider"] for p in listing] == ["anthropic", "openai", "gemini", "openrouter", "9router", "custom", "local"]
    assert next(p for p in listing if p["provider"] == "9router")["has_key"] is True
    assert next(p for p in listing if p["provider"] == "openrouter")["has_key"] is False
    for text in (r.text, json.dumps(listing), client.get("/ai-keys").text):
        assert KEY not in text
    with client.app.state.session_factory() as db:
        row = db.scalars(select(ProviderKey)).one()
        assert KEY not in (row.credential_enc or "") and client.app.state.engine.vault.decrypt(row.credential_enc) == KEY
    # atualizar só o endereço mantém a chave; trocar a chave muda a dica
    put_key(client, key, base_url="http://router.example.com:20128/v1/")
    assert next(p for p in client.get("/v1/provider-keys", headers=key).json() if p["provider"] == "9router")["credential_hint"] == KEY[-4:]
    assert put_key(client, key, credential="outra-chave-123456789").json()["credential_hint"] == "6789"
    assert client.delete("/v1/provider-keys/9router", headers=key).status_code == 204
    assert client.delete("/v1/provider-keys/9router", headers=key).status_code == 404
    assert client.get("/v1/provider-keys", headers=key).json()[2]["has_key"] is False


def test_validation(client):
    h, key = keyhdr(client)
    assert put_key(client, key, "inventado", credential=KEY).status_code == 404
    assert put_key(client, key, credential="curta").status_code == 422
    assert put_key(client, key, credential="tem espaço no meio 123456").status_code == 422
    assert put_key(client, key, credential="linha1\nlinha2-123456").status_code == 422
    assert put_key(client, key, base_url="ftp://x").status_code == 422


def test_agent_uses_stored_key_and_address_with_no_env_vars(client, sidecar, monkeypatch):
    monkeypatch.delenv("NINEROUTER_API_KEY", raising=False)
    h, key = keyhdr(client)
    put_key(client, key, credential=KEY, base_url=URL)
    seen = []

    def router(req):
        seen.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Oi, Maria!"}, "finish_reason": "stop"}]})

    env = setup(client, sidecar)
    env.engine.provider_factory = lambda a, s: provider_for(a, s, transport=httpx.MockTransport(router))
    with env.sf() as db:
        ag = db.get(Agent, env.agent_id)
        ag.provider, ag.model, ag.credential_ref, ag.base_url = "9router", "oc/deepseek-v4.1-flash-free", None, None
        db.commit()
    inbound(client, env, "oi")
    env.engine.process_due(later())
    assert sidecar.sent[-1][2] == "Oi, Maria!"
    assert str(seen[0].url) == f"{URL}/chat/completions" and seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert KEY not in seen[0].content.decode()
    # outro agente do mesmo provedor reaproveita a mesma chave, sem configurar nada
    env2 = setup(client, sidecar)
    env2.engine.provider_factory = env.engine.provider_factory
    with env2.sf() as db:
        ag = db.get(Agent, env2.agent_id)
        ag.provider, ag.model, ag.credential_ref, ag.base_url = "9router", "m", None, None
        db.commit()
    inbound(client, env2, "oi", "M9", "+5511933332222")
    env2.engine.process_due(later())
    assert len(seen) == 2 and seen[1].headers["authorization"] == f"Bearer {KEY}"


def test_resolution_order_env_ref_beats_stored_beats_default_env(client, sidecar, monkeypatch):
    h, key = keyhdr(client)
    put_key(client, key, "openrouter", credential="guardada-123456789")
    monkeypatch.setenv("OPENROUTER_API_KEY", "padrao-env-123456789")
    monkeypatch.setenv("OUTRA", "da-variavel-123456789")
    ag = lambda **kw: type("A", (), {"provider": "openrouter", "model": "m", "max_tokens": 50, "temperature": 0.2,
                                      "credential_ref": None, "base_url": None, **kw})()
    def auth(agent):
        p = provider_for(agent, type("S", (), {"local_llm_url": "x"})())
        return p._client.headers["authorization"]
    assert auth(ag(resolved_key="guardada-123456789")) == "Bearer guardada-123456789"  # guardada > env padrão
    assert auth(ag(resolved_key="guardada-123456789", credential_ref="env:OUTRA")) == "Bearer da-variavel-123456789"  # ref > guardada
    assert auth(ag()) == "Bearer padrao-env-123456789"  # sem nada guardado: env padrão


def test_missing_key_message_points_to_the_screen(client, monkeypatch):
    for v in ("OPENROUTER_API_KEY", "NINEROUTER_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    mk = lambda p, **kw: type("A", (), {"provider": p, "model": "m", "max_tokens": 50, "temperature": 0.2,
                                         "credential_ref": None, "base_url": URL, **kw})()
    S = type("S", (), {"local_llm_url": "http://x"})()
    for p in ("openrouter", "9router", "anthropic"):
        with pytest.raises(CredentialError, match="Chaves de IA"):
            provider_for(mk(p), S)
    provider_for(mk("local"), S)  # local não exige chave


def test_anthropic_uses_stored_key():
    a = type("A", (), {"provider": "anthropic", "model": "claude-sonnet-5-5", "max_tokens": 100, "temperature": 0.2,
                        "credential_ref": None, "base_url": None, "resolved_key": "sk-ant-guardada-123456789"})()
    assert provider_for(a, type("S", (), {"local_llm_url": "x"})())._client.api_key == "sk-ant-guardada-123456789"


def test_keys_are_per_workspace(client, sidecar):
    h, key = keyhdr(client)
    put_key(client, key, credential=KEY, base_url=URL)
    env = setup(client, sidecar)
    with env.sf() as db:
        other = Workspace(name="Outro")
        db.add(other)
        db.flush()
        ag = Agent(workspace_id=other.id, name="alheio", provider="9router", model="m", base_url=URL)
        db.add(ag)
        db.commit()
        env.engine.attach_provider_key(db, ag)
        assert ag.resolved_key is None  # a chave do outro workspace não vaza
        mine = db.get(Agent, env.agent_id)
        mine.provider = "9router"
        env.engine.attach_provider_key(db, mine)
        assert mine.resolved_key == KEY and mine.resolved_base_url == URL


def test_9router_agent_can_be_created_when_address_is_stored(client):
    h, key = keyhdr(client)
    body = {"name": "A", "provider": "9router", "model": "oc/x"}
    assert client.post("/v1/agents", headers=key, json=body).status_code == 422
    put_key(client, key, base_url=URL)
    assert client.post("/v1/agents", headers=key, json=body).status_code == 201


def test_panel_keys_page_never_shows_the_key(client):
    h = login(client)
    assert client.get("/ai-keys").status_code == 200
    assert client.post("/provider-keys/9router", data={"credential": KEY}).status_code == 403  # CSRF
    r = client.post("/provider-keys/9router", data={"credential": KEY, "base_url": URL}, headers={**h, "referer": "http://t/ai-keys"})
    assert r.headers["hx-redirect"] == "/ai-keys"
    page = client.get("/ai-keys").text
    assert KEY not in page and "termina em " + KEY[-4:] in page and URL in page
    assert 'class="error"' in client.post("/provider-keys/9router", data={"credential": "curta"}, headers=h).text
    assert client.post("/provider-keys/inventado", data={"credential": KEY}, headers=h).status_code in (200, 404)
    client.post("/provider-keys/9router", data={"clear_credential": "1"}, headers=h)
    with client.app.state.session_factory() as db:
        assert db.scalars(select(ProviderKey)).one().credential_enc is None
    # redirecionamento só para caminho local (nada de open redirect)
    r = client.post("/provider-keys/openrouter", data={"credential": "x" * 12}, headers={**h, "referer": "https://evil.com//x"})
    assert r.headers["hx-redirect"].startswith("/") and not r.headers["hx-redirect"].startswith("//")


def test_agent_page_shows_key_status_and_has_no_env_name_required(client):
    h = login(client)
    aid = client.post("/agents", data={"name": "Ana"}, headers=h).headers["hx-redirect"].rsplit("/", 1)[1]
    client.post(f"/agents/{aid}", data={"name": "Ana", "provider": "openrouter", "model": "openai/gpt-4o-mini", "typing": "on"}, headers=h)
    page = client.get(f"/agents/{aid}").text
    assert "Falta a chave de OpenRouter" in page and "Chaves de IA" in page
    client.post("/provider-keys/openrouter", data={"credential": "sk-or-" + "a" * 20}, headers=h)
    page = client.get(f"/agents/{aid}").text
    assert "Chave de OpenRouter guardada" in page and "sk-or-aaaa" not in page
    # 9router sem endereço guardado nem no agente → erro claro no formulário
    r = client.post(f"/agents/{aid}", data={"name": "Ana", "provider": "9router", "model": "m", "typing": "on"}, headers=h)
    assert 'class="error"' in r.text and "Chaves de IA" in r.text
    client.post("/provider-keys/9router", data={"base_url": URL}, headers=h)
    assert "Salvo" in client.post(f"/agents/{aid}", data={"name": "Ana", "provider": "9router", "model": "m", "typing": "on"}, headers=h).text
