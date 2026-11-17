"""Laço de um turno da IA: modelo → ferramentas → resposta. Sem banco, sem rede própria: as
ferramentas entram por `execute`, o que torna o laço testável e deixa a política (confirmação,
assinatura do ator, escopo) fora do alcance do modelo."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .providers import LlmProvider, estimate_cost
from .safety import GUARD_RULES, sanitize_reply, wrap_customer

HANDOFF_TOOL: dict[str, Any] = {
    "name": "handoff_to_human",
    "description": (
        "Transfere a conversa para uma pessoa da equipe. Use quando o cliente pedir um humano, "
        "quando o assunto for sensível ou quando você não conseguir resolver com as ferramentas."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"reason": {"type": "string", "maxLength": 300}},
        "required": ["reason"],
        "additionalProperties": False,
    },
}

MAX_ROUNDS = 6


@dataclass
class TurnResult:
    reply: str | None
    handoff_reason: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    sanitized: bool = False
    trace: list[dict[str, Any]] = field(default_factory=list)


def build_system(persona: str, contact_name: str | None, extra: str = "", personality: str = "") -> str:
    first = (contact_name or "").split(" ")[0] or "o cliente"
    parts = [persona.strip() or "Você atende clientes pelo WhatsApp de forma humana, curta e acolhedora, em português do Brasil.",
             f"Você está falando com {first}.", GUARD_RULES]
    if personality.strip():
        parts.insert(1, "Personalidade e jeito de falar: " + personality.strip())
    if extra:
        parts.append(extra)
    return "\n\n".join(parts)


def build_messages(history: list[tuple[str, str]], message: str) -> list[dict[str, Any]]:
    """`history`: (papel, texto) em ordem; papel é 'user' ou 'assistant'."""
    msgs: list[dict[str, Any]] = []
    for role, text in history[-10:]:
        msgs.append({"role": role, "content": wrap_customer(text) if role == "user" else text})
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    # O provedor exige alternância: junta mensagens seguidas do mesmo papel.
    merged: list[dict[str, Any]] = []
    for m in msgs:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"] += "\n" + m["content"]
        else:
            merged.append(m)
    if merged and merged[-1]["role"] == "user":
        merged[-1]["content"] += "\n" + wrap_customer(message)
    else:
        merged.append({"role": "user", "content": wrap_customer(message)})
    return merged


def run_turn(
    *,
    provider: LlmProvider,
    system: str,
    history: list[tuple[str, str]],
    message: str,
    tools: list[dict[str, Any]],
    execute: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> TurnResult:
    """`tools`: definições (name, description, input_schema) que o agente PODE usar.
    `execute(nome, args)` devolve {"status": ..., ...} e é quem aplica política e escopo."""
    offered = tools + [HANDOFF_TOOL]
    allowed = {t["name"] for t in offered}
    messages = build_messages(history, message)
    out = TurnResult(reply=None)
    for _ in range(MAX_ROUNDS):
        res = provider.complete(system=system, messages=messages, tools=offered)
        out.input_tokens += res.input_tokens
        out.output_tokens += res.output_tokens
        out.trace.append({"step": "model", "stop_reason": res.stop_reason, "tokens_in": res.input_tokens,
                          "tokens_out": res.output_tokens, "text": res.text[:200],
                          "tools_requested": [u.name for u in res.tool_uses]})
        if res.stop_reason == "refusal":
            out.handoff_reason = "Modelo recusou responder"
            break
        if not res.tool_uses:
            out.reply = res.text.strip() or None
            break
        messages.append({"role": "assistant", "content": res.content})
        results = []
        for use in res.tool_uses:
            if use.name == "handoff_to_human":
                out.handoff_reason = str(use.input.get("reason", "Pedido de atendimento humano"))[:300]
                out.trace.append({"step": "handoff", "reason": out.handoff_reason})
                payload: dict[str, Any] = {"status": "ok", "data": {"handoff": True}}
            elif use.name not in allowed:
                payload = {"status": "denied", "message": "Ferramenta não permitida."}
                out.trace.append({"step": "tool", "name": use.name, "status": "denied"})
            else:
                payload = execute(use.name, use.input)
                out.tool_calls.append({"tool": use.name, "status": payload.get("status")})
                out.trace.append({"step": "tool", "name": use.name, "status": payload.get("status"),
                                  "args": json.dumps(use.input, ensure_ascii=False, default=str)[:200],
                                  "message": str(payload.get("message", ""))[:150]})
            results.append({"type": "tool_result", "tool_use_id": use.id,
                            "content": json.dumps(payload, ensure_ascii=False, default=str)})
        messages.append({"role": "user", "content": results})
    else:
        out.handoff_reason = out.handoff_reason or "Limite de rodadas de ferramenta atingido"
    if out.reply:
        out.reply, out.sanitized = sanitize_reply(out.reply)
        if out.sanitized:
            out.trace.append({"step": "guard", "note": "Frase que pedia dado sensível foi removida"})
    out.cost_usd = estimate_cost(provider.model, out.input_tokens, out.output_tokens)
    return out
