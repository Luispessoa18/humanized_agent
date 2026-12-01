from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Channel, Workspace
from app.security import sign
from app.sidecar import SidecarError

SECRET = "test-sidecar-secret-0123456789abcdef0123"


class FakeSidecar:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []
        self.state_by_id: dict[str, dict] = {}
        self.fail_send = False
        self.presence_calls: list[tuple] = []

    def start(self, sid):
        self.state_by_id[sid] = {"status": "qr", "qr": "data:image/png;base64,AAA", "phone": None}
        return self.state_by_id[sid]

    def state(self, sid):
        return self.state_by_id.get(sid, {"status": "disconnected", "qr": None, "phone": None})

    def logout(self, sid):
        self.state_by_id[sid] = {"status": "logged_out", "qr": None, "phone": None}
        return self.state_by_id[sid]

    def presence(self, sid, to, read_id=None, composing=True):
        self.presence_calls.append((sid, to, read_id, composing))

    def send_media(self, sid, to, media):
        if self.fail_send:
            raise SidecarError("boom")
        self.sent.append((sid, to, f"[media:{media.get('mime')}]"))
        return f"OUT{len(self.sent)}"

    def send(self, sid, to, text):
        if self.fail_send:
            raise SidecarError("boom")
        self.sent.append((sid, to, text))
        return f"OUT{len(self.sent)}"


@pytest.fixture
def sidecar():
    return FakeSidecar()


@pytest.fixture
def client(sidecar, tmp_path):
    settings = Settings(
        database_url="sqlite://", admin_password="s3nha", sidecar_secret=SECRET, secret_key="k" * 40, worker_enabled=False,
        media_dir=str(tmp_path / "media"),
    )
    with TestClient(create_app(settings, sidecar)) as c:  # type: ignore[arg-type]
        yield c


def csrf_of(c: TestClient) -> dict:
    html = c.get("/login").text
    return {"X-CSRF": re.search(r'"X-CSRF": "([^"]+)"', html).group(1)}


def login(c: TestClient) -> dict:
    assert c.post("/login", data={"password": "s3nha"}, follow_redirects=False).status_code == 303
    html = c.get("/channels").text
    return {"X-CSRF": re.search(r'"X-CSRF": "([^"]+)"', html).group(1)}


def make_key(c: TestClient, h: dict) -> str:
    r = c.post("/keys", data={"name": "gw"}, headers=h)
    return re.search(r"(wak_[\w-]+)</code>", r.text).group(1)


def event(c: TestClient, body: dict, secret: str = SECRET):
    raw = json.dumps(body).encode()
    return c.post(
        "/internal/channel-events", content=raw, headers={"x-signature": sign(secret, raw)}
    )


def new_channel(c: TestClient) -> str:
    with c.app.state.session_factory() as db:  # type: ignore[attr-defined]
        ws = db.query(Workspace).first()
        ch = Channel(workspace_id=ws.id, name="Atendimento", status="connected", phone="+5511900000000")
        db.add(ch)
        db.commit()
        return ch.id


def test_panel_requires_login(client):
    assert client.get("/channels", follow_redirects=False).headers["location"] == "/login"
    assert client.post("/login", data={"password": "errada"}).status_code == 200
    login(client)
    assert client.get("/channels").status_code == 200


def test_panel_post_requires_csrf(client):
    login(client)
    assert client.post("/channels", data={"name": "x"}).status_code == 403


def test_channel_qr_flow(client, sidecar):
    h = login(client)
    r = client.post("/channels", data={"name": "Principal"}, headers=h)
    cid = r.headers["hx-redirect"].rsplit("/", 1)[1]
    assert "Principal" in client.get(f"/channels/{cid}").text
    r = client.post(f"/channels/{cid}/start", headers=h)
    assert "data:image/png;base64,AAA" in r.text
    event(client, {"sessionId": cid, "type": "connection", "status": "connected", "phone": "+5511999990000"})
    assert "+5511999990000" in client.get("/channels").text


def test_events_require_valid_signature(client):
    cid = new_channel(client)
    assert event(client, {"sessionId": cid, "type": "connection", "status": "qr"}, "x" * 40).status_code == 401
    assert client.post("/internal/channel-events", json={}).status_code == 401
    assert event(client, {"sessionId": "nao-existe", "type": "connection"}).status_code == 404


def test_inbound_message_is_idempotent_and_shows_in_inbox(client):
    h = login(client)
    cid = new_channel(client)
    ev = {
        "sessionId": cid, "type": "message", "messageId": "ABC", "jid": "5511988887777@s.whatsapp.net",
        "phone": "+5511988887777", "pushName": "Maria <b>", "text": "Olá <script>x</script>",
        "timestamp": "2026-11-17T12:00:00.000Z",
    }
    assert event(client, ev).status_code == 200
    assert event(client, ev).status_code == 200  # reentrega
    page = client.get("/inbox").text
    assert "Maria &lt;b&gt;" in page
    conv_id = re.search(r"/inbox/([0-9a-f-]{36})", page).group(1)
    msgs = client.get(f"/inbox/{conv_id}/messages").text
    assert msgs.count('class="msg in"') == 1
    assert "<script>x" not in msgs and "&lt;script&gt;" in msgs  # escapado


def test_reply_from_panel_and_delivery_status(client, sidecar):
    h = login(client)
    cid = new_channel(client)
    event(client, {"sessionId": cid, "type": "message", "messageId": "A1", "jid": "5511988887777@s.whatsapp.net",
                   "phone": "+5511988887777", "text": "oi"})
    conv_id = re.search(r"/inbox/([0-9a-f-]{36})", client.get("/inbox").text).group(1)
    r = client.post(f"/inbox/{conv_id}/send", data={"text": "Olá!"}, headers=h)
    assert sidecar.sent == [(cid, "5511988887777@s.whatsapp.net", "Olá!")]
    assert "enviada" in r.text
    event(client, {"sessionId": cid, "type": "status", "messageId": "OUT1", "status": "read"})
    assert "lida" in client.get(f"/inbox/{conv_id}/messages").text
    event(client, {"sessionId": cid, "type": "status", "messageId": "OUT1", "status": "sent"})
    assert "lida" in client.get(f"/inbox/{conv_id}/messages").text  # status nunca regride


def test_send_failure_is_recorded(client, sidecar):
    h = login(client)
    cid = new_channel(client)
    event(client, {"sessionId": cid, "type": "message", "messageId": "A1", "jid": "x@s.whatsapp.net",
                   "phone": "+5511988887777", "text": "oi"})
    conv_id = re.search(r"/inbox/([0-9a-f-]{36})", client.get("/inbox").text).group(1)
    sidecar.fail_send = True
    r = client.post(f"/inbox/{conv_id}/send", data={"text": "x"}, headers=h)
    assert "Falha ao enviar" in r.text and "falhou" in r.text


def test_api_key_lifecycle_and_v1(client, sidecar):
    h = login(client)
    cid = new_channel(client)
    assert client.get("/v1/channels").status_code == 401
    assert client.get("/v1/channels", headers={"Authorization": "Bearer wak_errada"}).status_code == 401
    key = make_key(client, h)
    auth = {"Authorization": f"Bearer {key}"}
    assert client.get("/v1/channels", headers=auth).json()[0]["id"] == cid

    r = client.post("/v1/messages", headers=auth, json={"channel_id": cid, "to": "+55 (11) 97777-6666", "text": "Oi"})
    assert r.status_code == 201 and sidecar.sent[-1][1] == "+5511977776666"
    convs = client.get("/v1/conversations", headers=auth).json()
    assert convs[0]["contact"]["phone"] == "+5511977776666"
    msgs = client.get(f"/v1/conversations/{convs[0]['id']}/messages", headers=auth).json()
    assert msgs[0]["text"] == "Oi" and msgs[0]["sender"].startswith("api:")

    c = client.post("/v1/contacts", headers=auth, json={"external_id": "cli-1", "name": "Loja X", "phone": "11955554444"})
    assert c.json()["external_id"] == "cli-1"
    assert client.post("/v1/contacts", headers=auth, json={}).status_code == 422

    key_id = re.search(r"/keys/([0-9a-f-]{36})/revoke", client.get("/keys").text).group(1)
    client.post(f"/keys/{key_id}/revoke", headers=h)
    assert client.get("/v1/channels", headers=auth).status_code == 401


def test_api_cannot_use_channel_of_other_workspace(client):
    h = login(client)
    key = make_key(client, h)
    with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
        other = Workspace(name="Outro")
        db.add(other)
        db.flush()
        ch = Channel(workspace_id=other.id, name="alheio", status="connected")
        db.add(ch)
        db.commit()
        other_id = ch.id
    auth = {"Authorization": f"Bearer {key}"}
    assert client.post("/v1/messages", headers=auth, json={"channel_id": other_id, "to": "+5511999990000", "text": "x"}).status_code == 404
    assert client.get(f"/v1/channels/{other_id}", headers=auth).status_code == 404
    assert client.post(f"/v1/channels/{other_id}/logout", headers=auth).status_code == 404


def test_v1_logout_disconnects_number_to_swap_it(client, sidecar):
    h = login(client)
    cid = new_channel(client)
    auth = {"Authorization": f"Bearer {make_key(client, h)}"}
    event(client, {"sessionId": cid, "type": "connection", "status": "connected", "phone": "+5511999990000"})
    r = client.post(f"/v1/channels/{cid}/logout", headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "logged_out" and r.json()["phone"] is None
    assert sidecar.state_by_id[cid]["status"] == "logged_out"
    assert client.post(f"/v1/channels/{cid}/start", headers=auth).json()["status"] == "qr"


def test_send_refused_when_channel_disconnected(client):
    h = login(client)
    key = make_key(client, h)
    with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
        ws = db.query(Workspace).first()
        ch = Channel(workspace_id=ws.id, name="off", status="disconnected")
        db.add(ch)
        db.commit()
        cid = ch.id
    r = client.post("/v1/messages", headers={"Authorization": f"Bearer {key}"},
                    json={"channel_id": cid, "to": "+5511999990000", "text": "x"})
    assert r.status_code == 409
