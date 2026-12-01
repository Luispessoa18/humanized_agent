"""Provedores LLM (síncronos). A credencial chega só como referência `env:NOME`."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

#: Preço por 1M tokens (entrada, saída) — estimativa de custo.
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.0, 40.0),
}


@dataclass
class ToolUse:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class LlmResponse:
    content: list[dict[str, Any]]  # blocos do assistente para devolver na próxima rodada
    text: str
    tool_uses: list[ToolUse]
    stop_reason: str | None
    input_tokens: int = 0
    output_tokens: int = 0


class LlmProvider(Protocol):
    model: str

    def complete(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LlmResponse: ...


class CredentialError(RuntimeError):
    pass


class ProviderError(RuntimeError):
    """Resposta inválida do modelo (vazia, ferramenta malformada). O turno falha com segurança."""


def resolve_credential(ref: str | None) -> str | None:
    if not ref:
        return None
    kind, _, name = ref.partition(":")
    if kind == "env" and name:
        value = os.environ.get(name)
        if not value:
            raise CredentialError(f"variável de ambiente {name} não definida")
        return value
    raise CredentialError("referência de credencial inválida (use env:NOME)")


def estimate_cost(model: str, tokens_in: int, tokens_out: int) -> float:
    inp, out = PRICES_PER_MTOK.get(model, (0.0, 0.0))
    return round(tokens_in / 1e6 * inp + tokens_out / 1e6 * out, 6)


class AnthropicProvider:
    def __init__(self, *, model: str, max_tokens: int, temperature: float, credential_ref: str | None,
                 api_key: str | None = None, client=None):
        import anthropic

        self.model, self.max_tokens, self.temperature = model, max(max_tokens, 256), temperature
        key = resolve_credential(credential_ref) if credential_ref else (api_key or os.environ.get("ANTHROPIC_API_KEY"))
        if not key and client is None:
            raise CredentialError("Falta a chave do Claude: cole em Chaves de IA (ou defina ANTHROPIC_API_KEY)")
        self._client = client or anthropic.Anthropic(api_key=key)

    def complete(self, *, system, messages, tools):
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": messages,
        }
        if tools:
            kwargs["tools"] = tools
        r = self._client.messages.create(**kwargs)
        content: list[dict[str, Any]] = []
        uses: list[ToolUse] = []
        text = ""
        for b in r.content:
            if b.type == "text":
                text += b.text
                content.append({"type": "text", "text": b.text})
            elif b.type == "tool_use":
                uses.append(ToolUse(b.id, b.name, dict(b.input)))
                content.append({"type": "tool_use", "id": b.id, "name": b.name, "input": dict(b.input)})
        if not content:
            raise ProviderError("o modelo não respondeu nada")
        return LlmResponse(content, text, uses, r.stop_reason, r.usage.input_tokens, r.usage.output_tokens)


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


def to_openai_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mensagens no formato Anthropic → formato OpenAI (llama.cpp, Ollama, vLLM…)."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        blocks = [{"type": "text", "text": m["content"]}] if isinstance(m["content"], str) else m["content"]
        if m["role"] == "assistant":
            text = "".join(b.get("text", "") for b in blocks if b["type"] == "text")
            calls = [
                {"id": b["id"], "type": "function",
                 "function": {"name": b["name"], "arguments": json.dumps(b.get("input", {}))}}
                for b in blocks if b["type"] == "tool_use"
            ]
            msg: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
            continue
        texts = []
        for b in blocks:
            if b["type"] == "tool_result":
                c = b["content"]
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"],
                            "content": c if isinstance(c, str) else json.dumps(c)})
            elif b["type"] == "text":
                texts.append(b["text"])
        if texts:
            out.append({"role": "user", "content": "\n".join(texts)})
    return out


class OpenAICompatProvider:
    """Qualquer servidor compatível com /v1/chat/completions: llama.cpp, OpenRouter, 9router, vLLM…
    A chave (se houver) vai só no cabeçalho Authorization; nunca no prompt nem em log."""

    def __init__(self, *, model: str, max_tokens: int, temperature: float, base_url: str,
                 api_key: str | None = None, headers: dict[str, str] | None = None, client=None, transport=None):
        self.model, self.max_tokens, self.temperature = model, max_tokens, temperature
        h = dict(headers or {})
        if api_key:
            h["Authorization"] = f"Bearer {api_key}"
        self._client = client or httpx.Client(base_url=base_url.rstrip("/"), timeout=120, headers=h,
                                              follow_redirects=False, transport=transport)

    def _post(self, body: dict) -> httpx.Response:
        """Uma nova tentativa em falha transitória (429/5xx/tempo esgotado): endpoints gratuitos oscilam."""
        for attempt in (1, 2):
            try:
                res = self._client.post("/chat/completions", json=body)
                if res.status_code in (429, 500, 502, 503, 504) and attempt == 1:
                    time.sleep(1.5)
                    continue
                res.raise_for_status()
                return res
            except httpx.TimeoutException:
                if attempt == 2:
                    raise
                time.sleep(1.5)
        raise ProviderError("sem resposta do provedor")  # inalcançável; satisfaz o tipo

    def complete(self, *, system, messages, tools):
        body: dict[str, Any] = {
            "model": self.model,
            "messages": to_openai_messages(system, messages),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if tools:
            body["tools"] = [
                {"type": "function",
                 "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
                for t in tools
            ]
        data = self._post(body).json()
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError) as e:
            raise ProviderError("resposta fora do formato esperado") from e
        text = _THINK.sub("", msg.get("content") or "").strip()
        uses: list[ToolUse] = []
        for call in msg.get("tool_calls") or []:
            fn = call.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError as e:
                raise ProviderError("argumentos de ferramenta inválidos") from e
            if not isinstance(args, dict) or not fn.get("name"):
                raise ProviderError("chamada de ferramenta malformada")
            uses.append(ToolUse(call.get("id") or f"call-{len(uses)}", fn["name"], args))
        if not uses and not text:
            raise ProviderError("o modelo não respondeu nada")
        content = ([{"type": "text", "text": text}] if text else []) + [
            {"type": "tool_use", "id": u.id, "name": u.name, "input": u.input} for u in uses
        ]
        usage = data.get("usage") or {}
        return LlmResponse(content, text, uses, "tool_use" if uses else "end_turn",
                           int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)))


@dataclass
class FakeProvider:
    """Determinístico, para dev e testes. Responde com eco, ou segue um roteiro `script`
    (lista de LlmResponse). Registra o que recebeu (para testes de vazamento)."""

    model: str = "fake-1"
    script: list[LlmResponse] = field(default_factory=list)
    seen: list[dict[str, Any]] = field(default_factory=list)

    def complete(self, *, system, messages, tools):
        import copy

        self.seen.append({"system": system, "messages": copy.deepcopy(messages), "tools": tools})
        if self.script:
            return self.script.pop(0)
        last = messages[-1]["content"] if messages else ""
        flat = last if isinstance(last, str) else json.dumps(last)
        if "atendente" in flat.lower() and any(t["name"] == "handoff_to_human" for t in tools):
            u = ToolUse("fake-h", "handoff_to_human", {"reason": "Contato pediu atendimento humano"})
            return LlmResponse([{"type": "tool_use", "id": u.id, "name": u.name, "input": u.input}], "", [u], "tool_use", 10, 5)
        text = "Olá! Sou o agente de teste. Como posso ajudar?"
        return LlmResponse([{"type": "text", "text": text}], text, [], "end_turn", 10, 5)


#: Provedores compatíveis com a API da OpenAI. `need_url`: o endereço é escolhido pelo operador.
OPENAI_PRESETS: dict[str, dict] = {
    "openai": {"base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY", "need_url": False, "headers": {}},
    # Gemini pela camada compatível com a OpenAI do Google (chave do AI Studio).
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "key_env": "GEMINI_API_KEY",
               "need_url": False, "headers": {}},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1", "key_env": "OPENROUTER_API_KEY", "need_url": False,
                   "headers": {"X-Title": "WA-agent"}},
    "9router": {"base_url": None, "key_env": "NINEROUTER_API_KEY", "need_url": True, "headers": {}},
    # Qualquer API compatível com a da OpenAI (Groq, DeepSeek, Mistral, Together, vLLM próprio…): endereço e chave do operador.
    "custom": {"base_url": None, "key_env": None, "need_url": True, "headers": {}},
    "local": {"base_url": None, "key_env": None, "need_url": False, "headers": {}},
}

#: Provedores que aceitam chave guardada (Chaves de IA) e o nome mostrado ao operador.
PROVIDERS: tuple[str, ...] = ("anthropic", "openai", "gemini", "openrouter", "9router", "custom", "local")
PROVIDER_LABEL: dict[str, str] = {"anthropic": "Claude (Anthropic)", "openai": "ChatGPT (OpenAI)", "gemini": "Gemini (Google)",
                                  "openrouter": "OpenRouter", "9router": "9router", "custom": "Personalizado (compatível com OpenAI)",
                                  "local": "Modelo local"}
#: Precisam do endereço (no agente ou junto da chave).
NEEDS_URL: tuple[str, ...] = tuple(p for p, c in OPENAI_PRESETS.items() if c["need_url"])


def normalize_base(url: str) -> str:
    """Endereço só com host (`http://host:8080`, llama.cpp) ganha /v1; com caminho (`https://host/v1`,
    `…/v1beta/openai` do Gemini) fica como está."""
    from urllib.parse import urlsplit

    url = url.rstrip("/")
    return url + "/v1" if urlsplit(url).path in ("", "/") else url


def provider_for(agent, settings, *, client=None, transport=None) -> LlmProvider:  # noqa: ANN001
    if agent.provider == "anthropic":
        return AnthropicProvider(model=agent.model, max_tokens=agent.max_tokens, temperature=agent.temperature,
                                 credential_ref=agent.credential_ref, api_key=getattr(agent, "resolved_key", None))
    if agent.provider in OPENAI_PRESETS:
        preset = OPENAI_PRESETS[agent.provider]
        base = (agent.base_url or getattr(agent, "resolved_base_url", None) or preset["base_url"]
                or (settings.local_llm_url if agent.provider == "local" else None))
        if not base:
            raise CredentialError("informe o endereço do provedor (em Chaves de IA ou no agente)")
        # Ordem: variável de ambiente indicada no agente > chave guardada do provedor > variável padrão.
        if agent.credential_ref:
            key = resolve_credential(agent.credential_ref)
        elif getattr(agent, "resolved_key", None):
            key = agent.resolved_key
        elif preset["key_env"]:
            key = os.environ.get(preset["key_env"])
            if not key:
                raise CredentialError(f"Falta a chave de {agent.provider}: cole em Chaves de IA (ou defina {preset['key_env']})")
        else:
            key = None
        return OpenAICompatProvider(model=agent.model, max_tokens=agent.max_tokens, temperature=agent.temperature,
                                    base_url=normalize_base(base), api_key=key, headers=preset["headers"], client=client, transport=transport)
    if agent.provider == "fake":
        return FakeProvider(model=agent.model)
    raise CredentialError(f"provedor {agent.provider!r} desconhecido")
