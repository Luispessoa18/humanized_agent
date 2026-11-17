"""Grafo em SVG gerado no servidor (sem JS): usado nas decisões de um turno e nos fluxos.
Todo texto é escapado; o resultado é marcado como seguro só depois disso."""

from __future__ import annotations

from collections import deque
from html import escape

from markupsafe import Markup

W, H, GX, GY = 168, 62, 52, 22
COLORS = {  # (preenchimento, borda)
    "input": ("#eef2ff", "#6366f1"), "knowledge": ("#ecfdf3", "#12b76a"), "model": ("#f4f3ff", "#7a5af8"),
    "tool": ("#fff6ed", "#fb6514"), "ok": ("#ecfdf3", "#12b76a"), "error": ("#fef3f2", "#f04438"),
    "handoff": ("#fffaeb", "#f79009"), "reply": ("#f0f9ff", "#0ba5ec"), "muted": ("#f2f4f7", "#98a2b3"),
    "flow": ("#f0f9ff", "#0ba5ec"),
}


def _clip(s: str, n: int) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def render(nodes: dict[str, dict], edges: list[tuple[str, str, str]], start: str) -> Markup:
    """`nodes`: id → {title, sub?, kind}. `edges`: (de, para, rótulo). Camadas por busca em largura."""
    if not nodes:
        return Markup("")
    out_of: dict[str, list[str]] = {}
    for a, b, _ in edges:
        if a in nodes and b in nodes:
            out_of.setdefault(a, []).append(b)
    depth: dict[str, int] = {}
    q = deque([start if start in nodes else next(iter(nodes))])
    depth[q[0]] = 0
    while q:
        cur = q.popleft()
        for nxt in out_of.get(cur, []):
            if nxt not in depth:
                depth[nxt] = depth[cur] + 1
                q.append(nxt)
    for nid in nodes:  # inalcançáveis ficam numa camada extra (mostra o problema)
        depth.setdefault(nid, (max(depth.values()) + 1) if depth else 0)
    layers: dict[int, list[str]] = {}
    for nid, d in depth.items():
        layers.setdefault(d, []).append(nid)
    pos: dict[str, tuple[int, int]] = {}
    for d, ids in layers.items():
        for i, nid in enumerate(ids):
            pos[nid] = (12 + d * (W + GX), 12 + i * (H + GY))
    width = 24 + (max(layers) + 1) * (W + GX) - GX
    height = 24 + max(len(v) for v in layers.values()) * (H + GY) - GY
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" '
             f'height="{height}" role="img" class="graph"><defs><marker id="ar" viewBox="0 0 8 8" refX="7" refY="4" '
             'markerWidth="7" markerHeight="7" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#98a2b3"/></marker></defs>']
    for a, b, label in edges:
        if a not in pos or b not in pos:
            continue
        (x1, y1), (x2, y2) = pos[a], pos[b]
        sx, sy, ex, ey = x1 + W, y1 + H / 2, x2, y2 + H / 2
        if x2 <= x1:  # volta: contorna por baixo
            sx, ex = x1 + W / 2, x2 + W / 2
            sy, ey = y1 + H, y2 + H
            my = max(y1, y2) + H + 14
            parts.append(f'<path d="M{sx},{sy} C{sx},{my} {ex},{my} {ex},{ey}" fill="none" stroke="#98a2b3" '
                         'stroke-width="1.4" marker-end="url(#ar)" stroke-dasharray="4 3"/>')
        else:
            mx = (sx + ex) / 2
            parts.append(f'<path d="M{sx},{sy} C{mx},{sy} {mx},{ey} {ex},{ey}" fill="none" stroke="#98a2b3" '
                         'stroke-width="1.4" marker-end="url(#ar)"/>')
            if label:
                parts.append(f'<text x="{mx}" y="{(sy + ey) / 2 - 4}" font-size="10" fill="#667085" '
                             f'text-anchor="middle">{escape(_clip(label, 16))}</text>')
    for nid, n in nodes.items():
        x, y = pos[nid]
        fill, stroke = COLORS.get(n.get("kind", "muted"), COLORS["muted"])
        parts.append(f'<g><title>{escape(str(n.get("tip") or n.get("title", "")))}</title>'
                     f'<rect x="{x}" y="{y}" width="{W}" height="{H}" rx="10" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>'
                     f'<text x="{x + 10}" y="{y + 22}" font-size="12" font-weight="600" fill="#1c2330">{escape(_clip(n.get("title", ""), 24))}</text>'
                     f'<text x="{x + 10}" y="{y + 42}" font-size="11" fill="#475467">{escape(_clip(n.get("sub", ""), 28))}</text></g>')
    parts.append("</svg>")
    return Markup("".join(parts))


def trace_graph(input_text: str | None, trace: list[dict], status: str, reply: str | None, error: str | None = None) -> Markup:
    """Um turno da IA como grafo: entrada → conhecimento → modelo ⇄ ferramentas → desfecho."""
    nodes: dict[str, dict] = {"in": {"title": "Cliente", "sub": input_text or "", "kind": "input", "tip": input_text or ""}}
    edges: list[tuple[str, str, str]] = []
    prev = "in"

    def add(nid: str, node: dict, label: str = "") -> None:
        nonlocal prev
        nodes[nid] = node
        edges.append((prev, nid, label))
        prev = nid

    for i, s in enumerate(trace):
        step = s.get("step")
        if step == "knowledge":
            hits = s.get("hits") or []
            add(f"s{i}", {"title": "Conhecimento", "kind": "knowledge" if hits else "muted",
                          "sub": (f"{len(hits)} trecho(s): " + ", ".join(h.get("title", "") for h in hits)) if hits else "nada encontrado",
                          "tip": json_tip(hits)})
        elif step == "flow":
            add(f"s{i}", {"title": f"Fluxo: {s.get('type', '')}", "sub": s.get("node", ""), "kind": "flow", "tip": s.get("note", "")})
        elif step == "model":
            tools = s.get("tools_requested") or []
            add(f"s{i}", {"title": "Modelo", "kind": "model", "sub": ("pediu " + ", ".join(tools)) if tools else (s.get("text") or "respondeu"),
                          "tip": f"{s.get('tokens_in', 0)} → {s.get('tokens_out', 0)} tokens"})
        elif step == "tool":
            st = s.get("status") or "?"
            add(f"s{i}", {"title": f"Ferramenta {s.get('name', '')}", "sub": st,
                          "kind": "ok" if st == "ok" else ("handoff" if st == "pending_confirmation" else "error"),
                          "tip": f"{s.get('args', '')} {s.get('message', '')}"})
        elif step == "handoff":
            add(f"s{i}", {"title": "Transferiu", "sub": s.get("reason", ""), "kind": "handoff", "tip": s.get("reason", "")})
        elif step == "timing":
            add(f"s{i}", {"title": "Tempo", "kind": "muted",
                          "sub": ("leria %ss · digitaria %ss" if s.get("simulated") else "leu %ss · digitou %ss") % (
                              s.get("read_seconds", 0), round(sum(s.get("typing_seconds") or [0]), 1)),
                          "tip": f"leitura {s.get('kind')}; modelo {s.get('model_seconds')}s"})
        elif step == "guard":
            add(f"s{i}", {"title": "Trava de segurança", "sub": "frase removida", "kind": "error", "tip": s.get("note", "")})
        elif step == "schedule":
            add(f"s{i}", {"title": "Fora do horário", "sub": "IA não chamada", "kind": "muted", "tip": s.get("note", "")})
    final = {"ok": ("Resposta", "reply"), "handoff": ("Para uma pessoa", "handoff"), "error": ("Erro", "error"),
             "skipped": ("Aviso de ausência", "muted"), "discarded": ("Descartado", "muted"), "flow": ("Fluxo", "flow")}
    title, kind = final.get(status, (status, "muted"))
    add("end", {"title": title, "sub": error or reply or "", "kind": kind, "tip": error or reply or ""})
    return render(nodes, edges, "in")


def json_tip(hits: list[dict]) -> str:
    return "; ".join(f"{h.get('title', '')} ({h.get('score', '')})" for h in hits)
