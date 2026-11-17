"""Regressão: o commit precisa acontecer ANTES de a resposta ser enviada.

O TestClient é síncrono e nunca mostra a corrida; aqui sobe um servidor de verdade (uvicorn em thread)
e usa o que acabou de criar na requisição seguinte, que é o que um cliente de API faz."""

from __future__ import annotations

import re
import socket
import threading
import time

import httpx
import uvicorn

from app.config import Settings
from app.main import create_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_created_resources_are_visible_on_the_very_next_request(tmp_path):
    app = create_app(Settings(database_url=f"sqlite:///{(tmp_path / 'c.db').as_posix()}", admin_password="s3nha",
                              worker_enabled=False), object())  # type: ignore[arg-type]
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                httpx.get(base + "/health", timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        c = httpx.Client(base_url=base, follow_redirects=False, timeout=10)
        c.post("/login", data={"password": "s3nha"})
        csrf = re.search(r'"X-CSRF": "([^"]+)"', c.get("/keys").text).group(1)
        for i in range(40):
            created = c.post("/keys", data={"name": f"k{i}"}, headers={"X-CSRF": csrf})
            key = re.search(r"(wak_[\w-]+)</code>", created.text).group(1)
            h = {"Authorization": f"Bearer {key}"}
            assert c.get("/v1/channels", headers=h).status_code == 200, f"chave nova recusada na tentativa {i}"
            ch = c.post("/v1/channels", headers=h, json={"name": f"c{i}", "kind": "external"}).json()
            assert c.get(f"/v1/channels/{ch['id']}", headers=h).status_code == 200, f"canal novo invisível na tentativa {i}"
            ag = c.post("/v1/agents", headers=h, json={"name": f"a{i}", "provider": "fake"}).json()
            assert c.get(f"/v1/agents/{ag['id']}", headers=h).status_code == 200, f"agente novo invisível na tentativa {i}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
