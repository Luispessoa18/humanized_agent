"""Humanização: tempo de leitura e de digitação parecidos com os de uma pessoa.

Duas situações de leitura:
- **fria** (cold): a conversa ficou parada por muito tempo (`idle_after_seconds`). Quem está longe do chat
  demora para ver a mensagem: 30 a 90 s aleatórios.
- **quente** (warm): o chat está aberto, a troca é rápida: só um tempo curto de leitura (2 a 6 s).
Depois da leitura vem o tempo de **digitar** a resposta, proporcional ao tamanho (média humana ≈ 4 caracteres/s)
com variação aleatória. Tudo é calculado aqui, de forma pura e testável (o gerador aleatório é injetável)."""

from __future__ import annotations

import copy
import random
from datetime import datetime, timezone
from typing import Any

#: Padrão de TODO agente novo. Média de digitação no celular ≈ 40-50 palavras/min ≈ 3-4 caracteres/s.
DEFAULT_HUMANIZATION: dict[str, Any] = {
    "wait_seconds": 4,            # junta mensagens seguidas antes de responder
    "typing": True,               # mostra "digitando…" e espera o tempo de digitar
    "chars_per_second": 4,        # velocidade média de digitação
    "typing_jitter": 0.3,         # variação aleatória (±30%) do tempo de digitar
    "min_typing_seconds": 1.5,    # nem a resposta mais curta sai instantânea
    "max_typing_seconds": 25,     # nem a mais longa deixa o cliente esperando minutos
    "max_balloons": 3,
    "read_delay": {
        "enabled": True,
        "idle_after_seconds": 300,  # conversa parada há mais que isto = "fria"
        "cold_min": 30, "cold_max": 90,
        "warm_min": 2, "warm_max": 6,
    },
}

#: Gerador aleatório do módulo; os testes trocam por um com semente fixa.
rng = random.Random()


def effective(stored: dict | None) -> dict[str, Any]:
    """Mescla o que está salvo no agente com o padrão. Agente antigo (sem `read_delay`) usava o padrão
    anterior de digitação (25 caracteres/s, rápido demais): esse valor é trocado pelo padrão novo."""
    stored = copy.deepcopy(stored or {})
    legacy = "read_delay" not in stored
    read = {**DEFAULT_HUMANIZATION["read_delay"], **(stored.pop("read_delay", None) or {})}
    if legacy:
        stored.pop("chars_per_second", None)
    out = {**copy.deepcopy(DEFAULT_HUMANIZATION), **stored}
    out["read_delay"] = read
    return out


def _num(d: dict, key: str, lo: float, hi: float, label: str) -> float:
    try:
        v = float(d[key])
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"{label}: informe um número") from None
    if not lo <= v <= hi:
        raise ValueError(f"{label} precisa ficar entre {lo:g} e {hi:g}")
    return v


def validate(patch: dict, current: dict | None) -> dict[str, Any]:
    """Aplica `patch` (parcial) sobre a configuração atual e valida os limites. Levanta ValueError em português."""
    merged = effective(current)
    for k, v in (patch or {}).items():
        if k == "read_delay" and isinstance(v, dict):
            merged["read_delay"] = {**merged["read_delay"], **{kk: vv for kk, vv in v.items() if kk in DEFAULT_HUMANIZATION["read_delay"]}}
        elif k in DEFAULT_HUMANIZATION and k != "read_delay":
            merged[k] = v
    _num(merged, "wait_seconds", 0, 60, "Espera para juntar mensagens (s)")
    _num(merged, "chars_per_second", 1, 100, "Velocidade de digitação (caracteres/s)")
    _num(merged, "typing_jitter", 0, 0.9, "Variação da digitação")
    lo = _num(merged, "min_typing_seconds", 0, 30, "Tempo mínimo de digitação (s)")
    hi = _num(merged, "max_typing_seconds", 1, 120, "Tempo máximo de digitação (s)")
    if lo > hi:
        raise ValueError("O tempo mínimo de digitação não pode passar do máximo")
    if not 1 <= int(_num(merged, "max_balloons", 1, 6, "Balões por resposta")) <= 6:
        raise ValueError("Balões por resposta: de 1 a 6")
    merged["typing"] = bool(merged["typing"])
    rd = merged["read_delay"]
    rd["enabled"] = bool(rd["enabled"])
    _num(rd, "idle_after_seconds", 30, 604800, "Considerar conversa parada após (s)")
    for a, b, label, top in (("cold_min", "cold_max", "Leitura com conversa parada", 600), ("warm_min", "warm_max", "Leitura com chat aberto", 120)):
        x, y = _num(rd, a, 0, top, f"{label}: mínimo"), _num(rd, b, 0, top, f"{label}: máximo")
        if x > y:
            raise ValueError(f"{label}: o mínimo não pode passar do máximo")
    return merged


def aware(dt: datetime | None) -> datetime | None:
    """O SQLite devolve datas sem fuso; tudo no banco é UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def plan_read(hz: dict, gap_seconds: float | None, r: random.Random | None = None) -> tuple[str, float]:
    """(tipo, segundos de leitura). `gap_seconds`: tempo desde a última atividade (None = primeira mensagem)."""
    r = r or rng
    rd = hz["read_delay"]
    if not rd["enabled"]:
        return "off", 0.0
    cold = gap_seconds is None or gap_seconds > rd["idle_after_seconds"]
    lo, hi = (rd["cold_min"], rd["cold_max"]) if cold else (rd["warm_min"], rd["warm_max"])
    return ("cold" if cold else "warm"), round(r.uniform(lo, hi), 1)


def typing_seconds(text: str, hz: dict, r: random.Random | None = None) -> float:
    """Quanto tempo uma pessoa levaria para digitar `text`: tamanho ÷ velocidade, com variação aleatória e limites."""
    r = r or rng
    base = len(text) / max(float(hz["chars_per_second"]), 0.5)
    jitter = float(hz["typing_jitter"])
    secs = base * r.uniform(1 - jitter, 1 + jitter)
    return round(min(max(secs, float(hz["min_typing_seconds"])), float(hz["max_typing_seconds"])), 1)


def pause_between_balloons(r: random.Random | None = None) -> float:
    """Respiro entre um balão e o próximo."""
    return round((r or rng).uniform(0.6, 1.6), 1)
