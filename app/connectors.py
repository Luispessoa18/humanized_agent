"""Conexões com sistemas externos (CRM, ERP…): cofre de credenciais, chamadas HTTP por modelo e
leitura de campos. Regras: a chave nunca sai daqui (nem para API, painel, log ou modelo); o destino
é sempre o `base_url` da conexão (o modelo não escolhe host); resposta ao modelo só com campos permitidos."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken

from .hosts import UrlNotAllowed, check_url
from .models import Connection

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
AUTH_TYPES = ("none", "bearer", "header", "basic", "query")
PLACEHOLDER = re.compile(r"\{(args|contact|conversation)\.([a-z_][a-z0-9_]*)\}")
MAX_BODY = 256 * 1024
FORBIDDEN_HEADERS = {"authorization", "cookie", "host", "content-length", "x-api-key", "proxy-authorization"}


class Vault:
    """Cifra credenciais em repouso (Fernet, chave derivada de WA_SECRET_KEY)."""

    def __init__(self, secret_key: str):
        self._f = Fernet(base64.urlsafe_b64encode(hashlib.sha256(("wa-agent-vault:" + secret_key).encode()).digest()))

    def encrypt(self, plain: str) -> str:
        return self._f.encrypt(plain.encode()).decode()

    def decrypt(self, token: str) -> str | None:
        try:
            return self._f.decrypt(token.encode()).decode()
        except InvalidToken:
            return None  # chave de cifra mudou: trata como credencial ausente


class ConnectorError(Exception):
    """Mensagem segura para o modelo/painel: nunca inclui URL com segredo, corpo ou chave."""


def secret_of(conn: Connection, vault: Vault) -> str | None:
    import os

    if conn.credential_enc:
        return vault.decrypt(conn.credential_enc)
    if conn.credential_ref:
        kind, _, name = conn.credential_ref.partition(":")
        return os.environ.get(name) if kind == "env" else None
    return None


def _ctx(args: dict, contact, conv) -> dict[str, dict[str, Any]]:  # noqa: ANN001
    return {
        "args": args,
        "contact": {"id": contact.id, "external_id": contact.external_id or "", "name": contact.name or "",
                    "phone": contact.phone or "", "phone_digits": re.sub(r"\D", "", contact.phone or "")},
        "conversation": {"id": conv.id},
    }


def _lookup(ctx: dict, scope: str, key: str) -> Any:
    return ctx.get(scope, {}).get(key)


def render_str(tpl: str, ctx: dict, *, quote_values: bool = False) -> str:
    def sub(m: re.Match) -> str:
        v = _lookup(ctx, m.group(1), m.group(2))
        if v is None:
            raise ConnectorError(f"Falta o valor de {m.group(1)}.{m.group(2)}")
        return quote(str(v), safe="") if quote_values else str(v)

    return PLACEHOLDER.sub(sub, tpl)


def render_json(node: Any, ctx: dict) -> Any:
    if isinstance(node, str):
        whole = PLACEHOLDER.fullmatch(node)
        if whole:  # valor único: preserva o tipo (número, lista…)
            v = _lookup(ctx, whole.group(1), whole.group(2))
            if v is None:
                raise ConnectorError(f"Falta o valor de {whole.group(1)}.{whole.group(2)}")
            return v
        return render_str(node, ctx)
    if isinstance(node, dict):
        return {k: render_json(v, ctx) for k, v in node.items()}
    if isinstance(node, list):
        return [render_json(v, ctx) for v in node]
    return node


def placeholders(node: Any) -> set[tuple[str, str]]:
    if isinstance(node, str):
        return {(m.group(1), m.group(2)) for m in PLACEHOLDER.finditer(node)}
    if isinstance(node, dict):
        return set().union(*(placeholders(v) for v in node.values())) if node else set()
    if isinstance(node, list):
        return set().union(*(placeholders(v) for v in node)) if node else set()
    return set()


def extract(data: Any, fields: dict[str, str] | list[str]) -> dict[str, Any]:
    """Caminhos como `stage.name`, `tags`, `items.0.id`, `tags.*.name` (lista → mapeia)."""
    pairs = list(fields.items()) if isinstance(fields, dict) else [(f, f) for f in fields]
    out: dict[str, Any] = {}
    for label, path in pairs:
        cur: list[Any] = [data]
        multi = False
        for seg in str(path).split("."):
            nxt: list[Any] = []
            for node in cur:
                if seg == "*" and isinstance(node, list):
                    nxt.extend(node); multi = True
                elif isinstance(node, dict) and seg in node:
                    nxt.append(node[seg])
                elif isinstance(node, list) and seg.isdigit() and int(seg) < len(node):
                    nxt.append(node[int(seg)])
            cur = nxt
        if cur:
            out[label] = cur if multi else cur[0]
    return out


def build_request(conn: Connection, secret: str | None, spec: dict, ctx: dict) -> tuple[str, str, dict, dict, Any]:
    """Monta (método, url, cabeçalhos, parâmetros, corpo). Valida que o host é o da conexão."""
    method = str(spec.get("method", "GET")).upper()
    if method not in METHODS:
        raise ConnectorError("Método inválido")
    path = render_str(str(spec.get("path", "/")), ctx, quote_values=True)
    if not path.startswith("/") or "//" in path or ".." in path or "\\" in path:
        raise ConnectorError("Caminho inválido")
    url = conn.base_url.rstrip("/") + path
    if urlparse(url).netloc != urlparse(conn.base_url).netloc:
        raise ConnectorError("Destino fora da conexão")
    headers = {"accept": "application/json", **{k: str(v) for k, v in (conn.extra_headers or {}).items()}}
    params = {k: render_str(str(v), ctx) for k, v in (spec.get("query") or {}).items()}
    if conn.auth_type == "bearer" and secret:
        headers["authorization"] = f"Bearer {secret}"
    elif conn.auth_type == "header" and secret and conn.auth_name:
        headers[conn.auth_name] = secret
    elif conn.auth_type == "query" and secret and conn.auth_name:
        params[conn.auth_name] = secret
    elif conn.auth_type == "basic" and secret:
        headers["authorization"] = "Basic " + base64.b64encode(f"{conn.auth_name or ''}:{secret}".encode()).decode()
    if conn.auth_type != "none" and not secret:
        raise ConnectorError("A conexão está sem credencial")
    body = render_json(spec["body"], ctx) if spec.get("body") is not None else None
    return method, url, headers, params, body


def call(conn: Connection, spec: dict, args: dict, contact, conv, *, vault: Vault,  # noqa: ANN001
         allow_private: bool, client: httpx.Client | None = None) -> dict[str, Any]:
    """Executa uma chamada e devolve {"status": "ok", "data": ...} ou {"status": "error", "message": ...}.
    Só `data` filtrado chega ao modelo."""
    if not conn.enabled:
        return {"status": "error", "message": "Conexão desativada."}
    try:
        method, url, headers, params, body = build_request(conn, secret_of(conn, vault), spec, _ctx(args, contact, conv))
        check_url(url, allow_private=allow_private)
    except (ConnectorError, UrlNotAllowed) as e:
        return {"status": "error", "message": str(e)[:150]}
    timeout = min(max(float(spec.get("timeout", 10)), 1.0), 30.0)
    c = client or httpx.Client(timeout=timeout, follow_redirects=False)
    try:
        r = c.request(method, url, headers=headers, params=params or None,
                      json=body if body is not None and method != "GET" else None)
    except httpx.HTTPError:
        return {"status": "error", "message": "Não foi possível falar com o sistema agora."}
    finally:
        if client is None:
            c.close()
    if r.status_code >= 400:
        return {"status": "error", "message": f"O sistema respondeu {r.status_code}."}
    if len(r.content) > MAX_BODY:
        return {"status": "error", "message": "Resposta grande demais."}
    try:
        data: Any = r.json() if r.content else {}
    except ValueError:
        data = r.text[:500]
    fields = spec.get("response_fields")
    if fields:
        data = extract(data, fields)
    elif len(json.dumps(data, ensure_ascii=False, default=str)) > 2000:
        data = json.dumps(data, ensure_ascii=False, default=str)[:2000]  # sem lista de campos: corta
    return {"status": "ok", "data": data}


def validate_spec(spec: dict, schema: dict | None, *, require_response_fields: bool = False) -> dict:
    """Valida a definição de uma chamada. `schema` é o input_schema da ferramenta (para conferir {args.x})."""
    if not isinstance(spec, dict):
        raise ConnectorError("Definição HTTP inválida")
    method = str(spec.get("method", "GET")).upper()
    if method not in METHODS:
        raise ConnectorError(f"Método deve ser um de {', '.join(METHODS)}")
    path = str(spec.get("path", ""))
    if not path.startswith("/") or "//" in path or ".." in path or len(path) > 300:
        raise ConnectorError("O caminho deve começar com / e não pode ter // ou ..")
    props = set(((schema or {}).get("properties") or {}).keys())
    for scope, key in placeholders([path, spec.get("query") or {}, spec.get("body")]):
        if scope == "args" and schema is not None and key not in props:
            raise ConnectorError(f"{{args.{key}}} não existe no input_schema")
        if scope == "contact" and key not in ("id", "external_id", "name", "phone", "phone_digits"):
            raise ConnectorError(f"Campo de contato desconhecido: {key}")
        if scope == "conversation" and key != "id":
            raise ConnectorError(f"Campo de conversa desconhecido: {key}")
    fields = spec.get("response_fields")
    if fields is not None and not isinstance(fields, (list, dict)):
        raise ConnectorError("response_fields deve ser lista ou objeto")
    if require_response_fields and not fields:
        raise ConnectorError("Informe os campos que o agente pode ler (fields)")
    if isinstance(fields, (list, dict)) and len(fields) > 30:
        raise ConnectorError("No máximo 30 campos")
    return {"method": method, "path": path, "query": spec.get("query") or {}, "body": spec.get("body"),
            "response_fields": fields, "timeout": min(max(float(spec.get("timeout", 10)), 1), 30)}
