"""Administração da plataforma: API mestra, suspensão, registro de requisições, custo e painel /admin."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Agent, AgentRun, ApiRequest, Channel, Contact, Conversation, ModelPrice

from test_app import FakeSidecar

ADMIN_KEY = "adm-" + "x" * 40


@pytest.fixture
def client():
    settings = Settings(database_url="sqlite://", admin_password="s3nha", sidecar_secret="s" * 40, secret_key="k" * 40,
                        worker_enabled=False, admin_api_key=ADMIN_KEY)
    with TestClient(create_app(settings, FakeSidecar())) as c:  # type: ignore[arg-type]
        yield c


def H(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def login(c: TestClient) -> dict:
    c.post("/login", data={"password": "s3nha"})
    html = c.get("/admin").text
    return {"X-CSRF": re.search(r'"X-CSRF": "([^"]+)"', html).group(1)}


def test_admin_api_requires_master_key(client):
    assert client.get("/admin/v1/workspaces").status_code == 401
    assert client.get("/admin/v1/workspaces", headers=H("errada")).status_code == 401
    assert client.get("/admin/v1/workspaces", headers=H(ADMIN_KEY)).status_code == 200


def test_admin_api_off_without_key():
    s = Settings(database_url="sqlite://", admin_password="s3nha", sidecar_secret="s" * 40, secret_key="k" * 40,
                 worker_enabled=False)
    with TestClient(create_app(s, FakeSidecar())) as c:  # type: ignore[arg-type]
        assert c.get("/admin/v1/workspaces", headers=H("")).status_code in (401, 503)
        assert c.get("/admin/v1/workspaces", headers=H("qualquer")).status_code == 503


def test_create_workspace_isolated_and_suspend(client):
    r = client.post("/admin/v1/workspaces", headers=H(ADMIN_KEY), json={"name": "Dez", "external_ref": "portal:dez"})
    assert r.status_code == 201
    ws, key = r.json()["workspace"], r.json()["api_key"]
    assert key.startswith("wak_")
    # external_ref único
    assert client.post("/admin/v1/workspaces", headers=H(ADMIN_KEY), json={"name": "X", "external_ref": "portal:dez"}).status_code == 409
    # a chave nova só vê o próprio cliente
    assert client.post("/v1/agents", headers=H(key), json={"name": "Ana"}).status_code in (200, 201)
    other = client.post("/admin/v1/workspaces", headers=H(ADMIN_KEY), json={"name": "Outro"}).json()["api_key"]
    assert client.get("/v1/agents", headers=H(other)).json() == []
    assert len(client.get("/v1/agents", headers=H(key)).json()) == 1
    # suspenso: 403; reativado: volta
    assert client.patch(f"/admin/v1/workspaces/{ws['id']}", headers=H(ADMIN_KEY), json={"active": False}).json()["active"] is False
    assert client.get("/v1/agents", headers=H(key)).status_code == 403
    client.patch(f"/admin/v1/workspaces/{ws['id']}", headers=H(ADMIN_KEY), json={"active": True})
    assert client.get("/v1/agents", headers=H(key)).status_code == 200


def test_key_rotation(client):
    ws = client.post("/admin/v1/workspaces", headers=H(ADMIN_KEY), json={"name": "Dez"}).json()["workspace"]
    k2 = client.post(f"/admin/v1/workspaces/{ws['id']}/keys", headers=H(ADMIN_KEY), json={"name": "nova"}).json()
    assert client.get("/v1/agents", headers=H(k2["api_key"])).status_code == 200
    client.post(f"/admin/v1/workspaces/{ws['id']}/keys/{k2['id']}/revoke", headers=H(ADMIN_KEY))
    assert client.get("/v1/agents", headers=H(k2["api_key"])).status_code == 401
    keys = client.get(f"/admin/v1/workspaces/{ws['id']}/keys", headers=H(ADMIN_KEY)).json()["data"]
    assert len(keys) == 2 and "api_key" not in keys[0] and "key_hash" not in keys[0]


def test_requests_are_logged_without_secrets(client):
    r = client.post("/admin/v1/workspaces", headers=H(ADMIN_KEY), json={"name": "Dez"}).json()
    key, ws_id = r["api_key"], r["workspace"]["id"]
    client.get("/v1/agents", headers=H(key))
    client.get("/v1/agents/nao-existe", headers=H(key))
    client.get("/v1/agents", headers=H("errada"))
    with client.app.state.session_factory() as db:
        rows = db.query(ApiRequest).order_by(ApiRequest.id).all()
    mine = [x for x in rows if x.workspace_id == ws_id]
    assert [(x.route, x.status) for x in mine] == [("/v1/agents", 200), ("/v1/agents/{agent_id}", 404)]
    assert mine[0].key_prefix == key[:10] and key not in str([vars(x) for x in rows])
    assert any(x.status == 401 and x.workspace_id is None for x in rows)
    assert rows[0].key_prefix == "admin"


def _seed_runs(client, ws_id: str) -> None:
    with client.app.state.session_factory() as db:
        a = Agent(workspace_id=ws_id, name="Ana", model="modelo-x", provider="openrouter")
        ch = Channel(workspace_id=ws_id, name="c", kind="external")
        ct = Contact(workspace_id=ws_id, phone="+5521")
        db.add_all([a, ch, ct])
        db.flush()
        cv = Conversation(workspace_id=ws_id, channel_id=ch.id, contact_id=ct.id)
        db.add(cv)
        db.flush()
        db.add_all([AgentRun(workspace_id=ws_id, conversation_id=cv.id, agent_id=a.id, status="ok", model="modelo-x",
                             input_tokens=1_000_000, output_tokens=500_000, cost_usd=0.0),
                    AgentRun(workspace_id=ws_id, conversation_id=cv.id, agent_id=a.id, status="handoff",
                             input_tokens=0, output_tokens=0, cost_usd=0.0)])
        db.commit()


def test_usage_uses_price_table(client):
    ws_id = client.post("/admin/v1/workspaces", headers=H(ADMIN_KEY), json={"name": "Dez"}).json()["workspace"]["id"]
    _seed_runs(client, ws_id)
    u = client.get("/admin/v1/usage", headers=H(ADMIN_KEY)).json()
    assert u["totals"]["runs"] == 2 and u["totals"]["handoffs"] == 1 and u["totals"]["cost_usd"] == 0
    with client.app.state.session_factory() as db:
        db.add(ModelPrice(model="modelo-x", input_per_mtok=2.0, output_per_mtok=10.0))
        db.commit()
    u = client.get(f"/admin/v1/usage?workspace_id={ws_id}", headers=H(ADMIN_KEY)).json()
    assert u["totals"]["cost_usd"] == pytest.approx(2.0 + 5.0)
    assert u["totals"]["input_tokens"] == 1_000_000


def test_admin_panel_requires_login_and_renders(client):
    assert client.get("/admin", follow_redirects=False).status_code == 303
    ws_id = client.post("/admin/v1/workspaces", headers=H(ADMIN_KEY), json={"name": "Dez <b>x</b>"}).json()["workspace"]["id"]
    _seed_runs(client, ws_id)
    hdr = login(client)
    for path in ("/admin", "/admin?days=7", "/admin/clientes", f"/admin/clientes/{ws_id}", "/admin/agentes",
                 "/admin/requisicoes", "/admin/requisicoes?status=4xx&route=v1", "/admin/precos"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "<b>x</b>" not in r.text  # nome do cliente escapado
    # criar cliente pelo painel exige CSRF e mostra a chave uma vez
    assert client.post("/admin/clientes", data={"name": "Novo"}).status_code == 403
    r = client.post("/admin/clientes", data={"name": "Novo"}, headers=hdr)
    assert "wak_" in r.text
    # preço salvo pelo painel
    assert client.post("/admin/precos", data={"model": "modelo-x", "input_per_mtok": "1", "output_per_mtok": "2"}, headers=hdr).status_code == 204
    # suspender pelo painel
    client.post(f"/admin/clientes/{ws_id}/status", headers=hdr)
    assert "suspenso" in client.get(f"/admin/clientes/{ws_id}").text


def test_landing_is_public(client):
    r = client.get("/")
    assert r.status_code == 200 and "Hidrachat" in r.text and "/login" in r.text
