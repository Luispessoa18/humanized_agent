"""Chaves de API (hash), assinatura HMAC dos eventos do sidecar e senha do painel."""

from __future__ import annotations

import hashlib
import hmac
import secrets

KEY_PREFIX = "wak_"


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Devolve (valor completo, prefixo visível, hash). O valor completo nunca é guardado."""
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    return raw, raw[:10], hash_key(raw)


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    return bool(header) and hmac.compare_digest(sign(secret, body), header or "")


def same_secret(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
