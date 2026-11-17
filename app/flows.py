"""Fluxos em blocos. Executam ANTES da IA, de forma determinística: menu, perguntas, condições,
ferramentas, entrega à IA, transferência. O estado vive na conversa (`flow_state`), então o fluxo
sobrevive a reinício e cada resposta do cliente avança exatamente um trecho do grafo.

Definição:
{"name": "...", "trigger": {"on": "first_message" | "keyword", "keywords": ["menu"]}, "start": "id",
 "nodes": {"id": {"type": "message|question|menu|condition|tool|ai|handoff|end", ...}}}"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable

TYPES = ("message", "question", "menu", "condition", "tool", "ai", "handoff", "end")
MAX_NODES, MAX_STEPS, MAX_TEXT = 60, 25, 1000
OPS = ("equals", "contains", "regex", "exists")


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text.lower().strip()) if unicodedata.category(c) != "Mn")


class FlowError(ValueError):
    pass


def validate(defn: Any) -> dict:
    """Valida e normaliza. Levanta FlowError com mensagem em português."""
    if not isinstance(defn, dict):
        raise FlowError("O fluxo precisa ser um objeto JSON")
    nodes = defn.get("nodes")
    if not isinstance(nodes, dict) or not nodes:
        raise FlowError("O fluxo precisa de 'nodes'")
    if len(nodes) > MAX_NODES:
        raise FlowError(f"Máximo de {MAX_NODES} blocos")
    start = defn.get("start")
    if start not in nodes:
        raise FlowError("'start' precisa apontar para um bloco existente")
    trig = defn.get("trigger") or {"on": "first_message"}
    if trig.get("on") not in ("first_message", "keyword"):
        raise FlowError("trigger.on deve ser first_message ou keyword")
    if trig["on"] == "keyword" and not [k for k in trig.get("keywords", []) if str(k).strip()]:
        raise FlowError("Gatilho por palavra-chave precisa de ao menos uma palavra")

    def ref(nid: str, target: Any, what: str) -> None:
        if target is not None and target not in nodes:
            raise FlowError(f"Bloco '{nid}': {what} aponta para '{target}', que não existe")

    for nid, n in nodes.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", str(nid)):
            raise FlowError(f"Id de bloco inválido: '{nid}' (use letras, números, _ e -)")
        t = n.get("type") if isinstance(n, dict) else None
        if t not in TYPES:
            raise FlowError(f"Bloco '{nid}': tipo inválido (use {', '.join(TYPES)})")
        for key in ("text", "instructions", "message", "retry_text"):
            if len(str(n.get(key, ""))) > MAX_TEXT:
                raise FlowError(f"Bloco '{nid}': '{key}' passa de {MAX_TEXT} caracteres")
        if t in ("message", "question", "menu") and not str(n.get("text", "")).strip():
            raise FlowError(f"Bloco '{nid}': falta o texto")
        if t == "question":
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", str(n.get("var", ""))):
                raise FlowError(f"Bloco '{nid}': 'var' inválida (letras minúsculas, números e _)")
            if n.get("pattern"):
                try:
                    re.compile(n["pattern"])
                except re.error as e:
                    raise FlowError(f"Bloco '{nid}': expressão inválida") from e
        if t == "menu":
            opts = n.get("options")
            if not isinstance(opts, list) or not 1 <= len(opts) <= 9:
                raise FlowError(f"Bloco '{nid}': menu precisa de 1 a 9 opções")
            for o in opts:
                if not str(o.get("label", "")).strip():
                    raise FlowError(f"Bloco '{nid}': opção sem rótulo")
                ref(nid, o.get("next"), "opção")
        if t == "condition":
            for b in n.get("branches") or []:
                if (b.get("when") or {}).get("op") not in OPS:
                    raise FlowError(f"Bloco '{nid}': operador deve ser {', '.join(OPS)}")
                ref(nid, b.get("next"), "ramo")
        if t == "tool" and not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", str(n.get("tool", ""))):
            raise FlowError(f"Bloco '{nid}': nome de ferramenta inválido")
        for key in ("next", "on_error", "else", "fallback"):
            ref(nid, n.get(key), key)
    return {"name": str(defn.get("name", ""))[:80], "trigger": trig, "start": start, "nodes": nodes}


def render_text(text: str, vars_: dict[str, Any], contact_name: str | None) -> str:
    first = (contact_name or "").split(" ")[0]
    ctx = {**{k: str(v)[:200] for k, v in vars_.items()}, "contact.name": contact_name or "", "contact.first_name": first}
    return re.sub(r"\{\{\s*([\w.]+)\s*\}\}", lambda m: ctx.get(m.group(1), ""), text)


def trigger_matches(defn: dict, text: str, first_message: bool) -> bool:
    trig = defn.get("trigger") or {}
    if trig.get("on") == "first_message":
        return first_message
    t = fold(text)
    return any(fold(str(k)) in t for k in trig.get("keywords", []) if str(k).strip())


def _cond(when: dict, vars_: dict[str, Any]) -> bool:
    val = str(vars_.get(when.get("var", ""), ""))
    op, ref = when["op"], str(when.get("value", ""))
    if op == "exists":
        return bool(val)
    if op == "equals":
        return fold(val) == fold(ref)
    if op == "contains":
        return fold(ref) in fold(val)
    try:
        return re.search(ref, val, re.IGNORECASE) is not None
    except re.error:
        return False


@dataclass
class Outcome:
    messages: list[str] = field(default_factory=list)
    handoff: str | None = None
    ai_extra: str | None = None  # None = fluxo não entrega à IA
    finished: bool = False
    trace: list[dict] = field(default_factory=list)


def advance(defn: dict, state: dict, text: str | None, contact_name: str | None,
            call_tool: Callable[[str, dict], dict]) -> tuple[Outcome, dict | None]:
    """Avança o fluxo. `text` é a resposta do cliente (None ao iniciar). Devolve (resultado, novo estado
    ou None quando termina). Nunca roda mais de MAX_STEPS blocos (proteção contra laço)."""
    nodes, out = defn["nodes"], Outcome()
    vars_: dict[str, Any] = dict(state.get("vars") or {})
    cur: str | None = state["node"]
    waiting = state.get("waiting")
    answer = text

    def say(t: str) -> None:
        out.messages.append(render_text(t, vars_, contact_name))

    def note(nid: str, typ: str, msg: str = "") -> None:
        out.trace.append({"step": "flow", "node": nid, "type": typ, "note": msg})

    # 1) a resposta do cliente resolve o bloco que estava esperando
    if waiting and answer is not None:
        n = nodes[cur]
        if waiting == "question":
            pat = n.get("pattern")
            if pat and not re.search(pat, answer.strip()):
                say(n.get("retry_text") or "Não entendi. " + n["text"])
                note(cur, "question", "resposta fora do formato")
                return out, {**state, "vars": vars_}
            vars_[n["var"]] = answer.strip()[:300]
            note(cur, "question", f"{n['var']} recebido")
            cur = n.get("next")
        else:  # menu
            a, chosen = fold(answer), None
            for i, o in enumerate(n["options"], 1):
                if a == str(i) or a == fold(o["label"]) or (fold(o["label"]) in a and len(a) >= 3) or \
                        any(fold(str(k)) in a for k in o.get("keywords", []) if str(k).strip()):
                    chosen = o
                    break
            if not chosen:
                say(n.get("retry_text") or "Não entendi. Responda com o número da opção.\n" + _menu_text(n))
                note(cur, "menu", "opção não reconhecida")
                if n.get("fallback"):
                    cur = n["fallback"]
                else:
                    return out, {**state, "vars": vars_}
            else:
                note(cur, "menu", f"escolheu: {chosen['label']}")
                cur = chosen.get("next")
        waiting = None

    # 2) executa blocos até precisar de resposta, entregar à IA ou terminar
    for _ in range(MAX_STEPS):
        if cur is None:
            out.finished = True
            return out, None
        n = nodes[cur]
        t = n["type"]
        if t == "message":
            say(n["text"]); note(cur, t); cur = n.get("next")
        elif t == "question":
            say(n["text"]); note(cur, t, "aguardando resposta")
            return out, {"flow_id": state.get("flow_id"), "node": cur, "vars": vars_, "waiting": "question"}
        elif t == "menu":
            out.messages.append(render_text(_menu_text(n), vars_, contact_name)); note(cur, t, "aguardando escolha")
            return out, {"flow_id": state.get("flow_id"), "node": cur, "vars": vars_, "waiting": "menu"}
        elif t == "condition":
            nxt = n.get("else")
            for b in n.get("branches") or []:
                if _cond(b["when"], vars_):
                    nxt = b.get("next"); break
            note(cur, t, f"→ {nxt}"); cur = nxt
        elif t == "tool":
            args = {k: (render_text(v, vars_, contact_name) if isinstance(v, str) else v) for k, v in (n.get("args") or {}).items()}
            res = call_tool(n["tool"], args)
            ok = res.get("status") in ("ok", "pending_confirmation")
            if n.get("save_as"):
                vars_[n["save_as"]] = _compact(res.get("data") if ok else "")
            note(cur, t, f"{n['tool']} → {res.get('status')}")
            cur = n.get("next") if ok else (n.get("on_error") or n.get("next"))
        elif t == "ai":
            note(cur, t, "entregou à IA")
            out.ai_extra = render_text(n.get("instructions", ""), vars_, contact_name)
            out.finished = True
            return out, {"flow_id": state.get("flow_id"), "node": None, "waiting": None, "mode": "ai",
                         "extra": out.ai_extra, "vars": vars_}
        elif t == "handoff":
            if n.get("message"):
                say(n["message"])
            out.handoff = str(n.get("reason") or "Fluxo transferiu para uma pessoa")[:300]
            note(cur, t, out.handoff)
            out.finished = True
            return out, None
        else:  # end
            if n.get("text"):
                say(n["text"])
            note(cur, t)
            out.finished = True
            return out, None
    out.handoff = "Fluxo excedeu o limite de passos"
    out.finished = True
    return out, None


def _menu_text(n: dict) -> str:
    return n["text"] + "\n" + "\n".join(f"{i}. {o['label']}" for i, o in enumerate(n["options"], 1))


def _compact(data: Any) -> str:
    import json

    return data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, default=str)[:200]


def graph_of(defn: dict):
    """Fluxo → nós e arestas para `graph.render`."""
    nodes, edges = {}, []
    for nid, n in defn["nodes"].items():
        t = n["type"]
        title = {"message": "Mensagem", "question": "Pergunta", "menu": "Menu", "condition": "Condição", "tool": "Ferramenta",
                 "ai": "IA responde", "handoff": "Transferir", "end": "Fim"}[t]
        sub = n.get("text") or n.get("tool") or n.get("instructions") or n.get("reason") or ""
        nodes[nid] = {"title": f"{nid} · {title}", "sub": sub, "tip": sub,
                      "kind": {"ai": "model", "handoff": "handoff", "tool": "tool", "end": "muted", "menu": "knowledge"}.get(t, "flow")}
        if t == "menu":
            for o in n["options"]:
                if o.get("next"):
                    edges.append((nid, o["next"], o["label"]))
            if n.get("fallback"):
                edges.append((nid, n["fallback"], "outro"))
        elif t == "condition":
            for b in n.get("branches") or []:
                if b.get("next"):
                    edges.append((nid, b["next"], f"{b['when'].get('var')} {b['when']['op']} {b['when'].get('value', '')}"))
            if n.get("else"):
                edges.append((nid, n["else"], "senão"))
        else:
            if n.get("next"):
                edges.append((nid, n["next"], ""))
            if n.get("on_error"):
                edges.append((nid, n["on_error"], "erro"))
    return nodes, edges
