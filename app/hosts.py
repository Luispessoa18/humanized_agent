"""Chamadas HTTP ao sistema hospedeiro (ferramentas e webhooks): assinadas e com proteção SSRF."""

from __future__ import annotations

import ipaddress
import json
import secrets
import socket
from urllib.parse import urlparse

import httpx

from .security import sign

MAX_RESPONSE = 64 * 1024


class UrlNotAllowed(ValueError):
    pass


def new_secret(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


def check_url(url: str, *, allow_private: bool) -> None:
    """Só http(s). Fora do modo dev, recusa destinos privados/loopback/link-local (SSRF)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise UrlNotAllowed("URL inválida: use http:// ou https://")
    if p.username or p.password:
        raise UrlNotAllowed("URL não pode conter usuário e senha")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
    except socket.gaierror as e:
        raise UrlNotAllowed("Não foi possível resolver o endereço") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise UrlNotAllowed("Endereço privado não é permitido neste ambiente")


def post_signed(
    url: str,
    secret: str,
    payload: dict,
    *,
    headers: dict[str, str] | None = None,
    allow_private: bool,
    timeout: float = 10.0,
    client: httpx.Client | None = None,
) -> httpx.Response:
    """POST JSON assinado (`X-WA-Signature: sha256=<HMAC do corpo>`). Sem seguir redirecionamentos."""
    check_url(url, allow_private=allow_private)
    body = json.dumps(payload, ensure_ascii=False, default=str).encode()
    h = {"content-type": "application/json", "x-wa-signature": sign(secret, body), **(headers or {})}
    c = client or httpx.Client(timeout=timeout, follow_redirects=False)
    try:
        r = c.post(url, content=body, headers=h)
    finally:
        if client is None:
            c.close()
    if len(r.content) > MAX_RESPONSE:
        raise httpx.HTTPError("resposta grande demais")
    return r
