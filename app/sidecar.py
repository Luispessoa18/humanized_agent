"""Cliente do sidecar Baileys (sidecar/). Só transporte: sem regra de negócio."""

from __future__ import annotations

import httpx


class SidecarError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class SidecarClient:
    def __init__(self, base_url: str, secret: str, timeout: float = 15.0):
        self._http = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {secret}"},
            timeout=timeout,
        )

    def _call(self, method: str, path: str, **kw) -> dict:
        try:
            r = self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise SidecarError("sidecar indisponível") from e
        if r.status_code >= 400:
            raise SidecarError(f"sidecar respondeu {r.status_code}", r.status_code)
        return r.json()

    def start(self, session_id: str) -> dict:
        return self._call("POST", f"/sessions/{session_id}/start")

    def state(self, session_id: str) -> dict:
        return self._call("GET", f"/sessions/{session_id}")

    def logout(self, session_id: str) -> dict:
        return self._call("POST", f"/sessions/{session_id}/logout")

    def presence(self, session_id: str, to: str, read_message_id: str | None = None, composing: bool = True) -> None:
        """Marca como lida (se `read_message_id`) e/ou mostra "digitando…" (se `composing`). Melhor esforço."""
        self._call("POST", f"/sessions/{session_id}/presence",
                   json={"to": to, "readMessageId": read_message_id, "composing": composing})

    def send_media(self, session_id: str, to: str, media: dict) -> str | None:
        """Arquivo: {base64, mime, filename, caption?, ptt?}. Voz em webm vira ogg/opus no sidecar."""
        return self._call("POST", f"/sessions/{session_id}/send", json={"to": to, "media": media}).get("messageId")

    def send(self, session_id: str, to: str, text: str) -> str | None:
        return self._call("POST", f"/sessions/{session_id}/send", json={"to": to, "text": text}).get(
            "messageId"
        )
