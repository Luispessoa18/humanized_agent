"""A documentação da API é parte do produto: estes testes impedem que ela fique incompleta, mentirosa ou perigosa."""

from __future__ import annotations

import json
import re

import jsonschema
import pytest
from openapi_spec_validator import validate
from pydantic import TypeAdapter
from test_app import client, login, sidecar  # noqa: F401

from app import apidocs, export_openapi, webhooks

SPEC = json.loads(export_openapi.render())
OPS = {(m.upper(), p): o for p, item in SPEC["paths"].items() for m, o in item.items()}


def test_spec_is_valid_openapi_3_1():
    validate(SPEC)
    assert SPEC["openapi"].startswith("3.1") and SPEC["info"]["version"] == apidocs.VERSION
    assert "Primeiros passos" in SPEC["info"]["description"] and "Webhooks de saída" in SPEC["info"]["description"]
    assert SPEC["components"]["securitySchemes"]["ApiKey"]["scheme"] == "bearer"


def test_every_route_is_documented_and_no_entry_is_stale():
    """Rota nova sem entrada no catálogo quebra aqui; entrada de rota que não existe mais também."""
    assert set(OPS) == set(apidocs.CATALOG), (sorted(set(OPS) - set(apidocs.CATALOG)), sorted(set(apidocs.CATALOG) - set(OPS)))


def test_every_operation_is_complete():
    ids = [o["operationId"] for o in OPS.values()]
    assert len(ids) == len(set(ids)), "operationId repetido"
    for (method, path), o in OPS.items():
        where = f"{method} {path}"
        assert o["summary"] and len(o["description"]) > 20, where
        assert o["tags"] and o["tags"][0] in {t["name"] for t in apidocs.TAGS}, where
        public = path == "/health"
        assert o["security"] == ([] if public else [{"ApiKey": []}]), where
        ok = [c for c in o["responses"] if c.startswith("2")]
        assert len(ok) == 1, where
        if ok[0] != "204":
            content = o["responses"][ok[0]]["content"]["application/json"]
            assert content["schema"] and content["example"] is not None, where
        if not public:
            assert "401" in o["responses"], where
        if "{" in path and not public:
            assert "404" in o["responses"], where
        if "requestBody" in o:
            assert o["requestBody"]["content"]["application/json"].get("example") is not None, f"{where}: sem exemplo de pedido"
        assert "curl" in o["x-codeSamples"][0]["source"] and (public or "Authorization: Bearer $KEY" in o["x-codeSamples"][0]["source"]), where
        for p in o.get("parameters", []):
            if p["in"] == "path":
                assert p.get("description"), f"{where}: parâmetro {p['name']} sem descrição"


def test_response_examples_match_the_documented_schemas():
    for key, meta in apidocs.CATALOG.items():
        if meta["status"] == 204:
            continue
        TypeAdapter(meta["ok"]).validate_python(meta["ex"])  # o exemplo cumpre o esquema que promete


def test_request_examples_are_accepted_by_the_real_request_models():
    """O exemplo de pedido precisa passar no esquema que a API realmente usa para validar."""
    for (method, path), o in OPS.items():
        body = o.get("requestBody", {}).get("content", {}).get("application/json")
        if not body:
            continue
        schema = {**body["schema"], "components": SPEC["components"]}
        errors = list(jsonschema.Draft202012Validator(schema).iter_errors(body["example"]))
        assert not errors, f"{method} {path}: {errors[0].message}"


def test_webhooks_are_fully_documented():
    assert set(SPEC["webhooks"]) == set(webhooks.EVENTS) | {"tool_call"}
    for name, hook in SPEC["webhooks"].items():
        post = hook["post"]
        assert {p["name"] for p in post["parameters"]} >= {"X-WA-Signature"}, name
        body = post["requestBody"]["content"]["application/json"]
        schema = {**body["schema"], "components": SPEC["components"]}
        assert not list(jsonschema.Draft202012Validator(schema).iter_errors(body["example"])), name
        if name != "tool_call":
            assert body["example"]["event"] == name


def test_docs_contain_no_real_secrets_or_private_endpoints():
    text = json.dumps(SPEC, ensure_ascii=False)
    # Nenhum endereço IP real nos exemplos (só nomes de exemplo, ex.: router.example.com, e o loopback local).
    for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
        assert ip in ("127.0.0.1", "0.0.0.0"), f"endereço IP real na documentação: {ip}"
    for token in re.findall(r"sk-[A-Za-z0-9_-]{16,}", text):
        assert set(token[3:]) <= {"x"}, f"cara de chave real nos exemplos: {token[:10]}…"
    for token in re.findall(r"wak_[A-Za-z0-9_-]{16,}", text):
        pytest.fail(f"chave de API completa nos exemplos: {token[:8]}…")


def test_docs_are_served_and_exported_file_is_up_to_date(client):
    assert client.get("/openapi.json").json()["info"]["title"] == "Hidrachat API"
    docs = client.get("/docs")
    assert docs.status_code == 200 and "swagger" in docs.text.lower() and "persistAuthorization" in docs.text
    assert client.get("/redoc").status_code == 200
    assert client.get("/health").json() == {"ok": True}
    assert export_openapi.TARGET.exists() and export_openapi.TARGET.read_text(encoding="utf-8") == export_openapi.render(), \
        "docs/openapi.json desatualizado: rode `python -m app.export_openapi`"
