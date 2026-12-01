"""Mídia nas conversas (comprovantes, áudio, PDF): recebe do sidecar, guarda em disco, expõe na API
e envia arquivos pelo WhatsApp."""

from __future__ import annotations

import base64
import hashlib

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Channel, Message, Workspace
from test_app import SECRET, FakeSidecar, event, login, make_key, new_channel

PNG = b"\x89PNG\r\n\x1a\n" + b"comprovante-do-pix"


class MediaSidecar(FakeSidecar):
    def __init__(self):
        super().__init__()
        self.media_sent: list[tuple[str, str, dict]] = []

    def send_media(self, sid, to, media):
        self.media_sent.append((sid, to, media))
        return f"MED{len(self.media_sent)}"


@pytest.fixture
def sidecar():
    return MediaSidecar()


@pytest.fixture
def client(sidecar, tmp_path):
    settings = Settings(database_url="sqlite://", admin_password="s3nha", sidecar_secret=SECRET,
                        secret_key="k" * 40, worker_enabled=False, media_dir=str(tmp_path / "media"))
    with TestClient(create_app(settings, sidecar)) as c:  # type: ignore[arg-type]
        yield c


def inbound_png(c: TestClient, cid: str, mid: str = "IMG1") -> None:
    assert event(c, {
        "sessionId": cid, "type": "message", "messageId": mid, "jid": "5511988887777@s.whatsapp.net",
        "phone": "+5511988887777", "text": "[imagem] meu comprovante",
        "media": {"kind": "image", "mime": "image/png", "filename": None, "size": len(PNG),
                  "data": base64.b64encode(PNG).decode()},
    }).status_code == 200


def test_inbound_media_is_stored_and_downloadable(client):
    h = login(client)
    cid = new_channel(client)
    key = make_key(client, h)
    auth = {"Authorization": f"Bearer {key}"}
    inbound_png(client, cid)
    inbound_png(client, cid)  # reentrega: idempotente
    conv = client.get("/v1/conversations", headers=auth).json()[0]
    msgs = client.get(f"/v1/conversations/{conv['id']}/messages", headers=auth).json()
    assert len(msgs) == 1
    m = msgs[0]
    assert m["media"] == {"id": m["id"], "kind": "image", "mime": "image/png", "filename": None,
                          "size": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest()}
    # A IA lê um aviso (não o arquivo) e a legenda continua.
    assert m["text"].startswith("[A pessoa enviou uma imagem") and m["text"].endswith("meu comprovante")
    r = client.get(f"/v1/media/{m['id']}", headers=auth)
    assert r.status_code == 200 and base64.b64decode(r.json()["base64"]) == PNG
    assert r.json()["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert client.get(f"/v1/media/{m['id']}").status_code == 401


def test_media_of_other_workspace_is_404(client):
    h = login(client)
    key = make_key(client, h)
    with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
        other = Workspace(name="Outro")
        db.add(other)
        db.flush()
        db.add(Channel(workspace_id=other.id, name="alheio", status="connected"))
        db.commit()
        ch = db.query(Channel).filter_by(name="alheio").one()
        cid = ch.id
    inbound_png(client, cid, "ALHEIO")
    with client.app.state.session_factory() as db:  # type: ignore[attr-defined]
        mid = db.query(Message).filter(Message.media.isnot(None)).one().id
    assert client.get(f"/v1/media/{mid}", headers={"Authorization": f"Bearer {key}"}).status_code == 404


def test_send_file_and_voice_by_api(client, sidecar):
    h = login(client)
    cid = new_channel(client)
    key = make_key(client, h)
    auth = {"Authorization": f"Bearer {key}"}
    b64 = base64.b64encode(PNG).decode()
    r = client.post("/v1/messages", headers=auth, json={
        "channel_id": cid, "to": "+5511977776666", "text": "Segue a orientação",
        "media": {"base64": b64, "mime": "image/png", "filename": "orientacao.png"}})
    assert r.status_code == 201
    assert r.json()["media"]["kind"] == "image" and r.json()["text"] == "Segue a orientação"
    sid, to, media = sidecar.media_sent[-1]
    assert (sid, to) == (cid, "+5511977776666")
    assert media["caption"] == "Segue a orientação" and media["base64"] == b64 and media["ptt"] is False
    voice = client.post("/v1/messages", headers=auth, json={
        "channel_id": cid, "to": "+5511977776666",
        "media": {"base64": base64.b64encode(b"\x1aE\xdf\xa3webm").decode(), "mime": "audio/webm", "ptt": True}})
    assert voice.status_code == 201 and voice.json()["text"] == "[áudio]"
    assert sidecar.media_sent[-1][2]["ptt"] is True and "caption" not in sidecar.media_sent[-1][2]
    assert client.post("/v1/messages", headers=auth, json={"channel_id": cid, "to": "+5511977776666"}).status_code == 422
    bad = client.post("/v1/messages", headers=auth, json={
        "channel_id": cid, "to": "+5511977776666", "media": {"base64": "%%%", "mime": "image/png"}})
    assert bad.status_code == 422


def test_profile_name_is_not_used_when_agent_disables_it():
    from types import SimpleNamespace

    from app.engine import contact_name_for

    agent_off, agent_on = SimpleNamespace(use_profile_name=False), SimpleNamespace(use_profile_name=True)
    pushname = SimpleNamespace(name="Juninho 😎", external_id=None)
    synced = SimpleNamespace(name="Maria Souza", external_id="lead-1")
    assert contact_name_for(agent_off, pushname) is None
    assert contact_name_for(agent_off, synced) == "Maria Souza"
    assert contact_name_for(agent_on, pushname) == "Juninho 😎"



def test_ai_turn_releases_the_database_while_the_host_tool_runs(tmp_path, sidecar):
    """A ferramenta do hospedeiro chama esta API de volta durante o turno da IA (ex.: ler o canal):
    com o banco em arquivo, outra conexão precisa conseguir escrever nesse momento."""
    import sqlite3

    import httpx
    from test_agent import inbound, keyhdr, later, register_tool, say, setup, use

    db_file = tmp_path / "wa.db"
    settings = Settings(database_url=f"sqlite:///{db_file}", admin_password="s3nha", sidecar_secret=SECRET,
                        secret_key="k" * 40, worker_enabled=False, media_dir=str(tmp_path / "media"))
    with TestClient(create_app(settings, sidecar)) as c:  # type: ignore[arg-type]
        writes: list[str] = []

        def host(req: httpx.Request) -> httpx.Response:
            con = sqlite3.connect(db_file, timeout=0.5)
            try:
                con.execute("UPDATE workspaces SET name = name")
                con.commit()
                writes.append("ok")
            except sqlite3.OperationalError as e:
                writes.append(str(e))
            finally:
                con.close()
            return httpx.Response(200, json={"status": "ok", "data": {"status": "enviado"}})

        _, key = keyhdr(c)
        register_tool(c, key)
        env = setup(c, sidecar, handler=host, script=[use("find_order", {"order": "123"}), say("Pronto!")])
        inbound(c, env, "cadê meu pedido 123?")
        env.engine.process_due(later())
        assert writes == ["ok"]
