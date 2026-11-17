"""Horário de atendimento do agente."""

from __future__ import annotations

from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_OUT_OF_HOURS = "Oi! Nosso atendimento está fora do horário agora. Assim que voltarmos, a gente te responde por aqui."


def _parse(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


def validate_schedule(s: dict) -> dict:
    """Normaliza e valida; levanta ValueError com mensagem em português."""
    if not isinstance(s, dict):
        raise ValueError("Horário inválido")
    out: dict = {"enabled": bool(s.get("enabled", False)), "timezone": str(s.get("timezone") or "America/Sao_Paulo"),
                 "days": {}, "out_of_hours_message": str(s.get("out_of_hours_message") or DEFAULT_OUT_OF_HOURS)[:500]}
    try:
        ZoneInfo(out["timezone"])
    except Exception as e:  # noqa: BLE001
        raise ValueError("Fuso horário inválido") from e
    for day, span in (s.get("days") or {}).items():
        if day not in DAYS:
            raise ValueError(f"Dia inválido: {day}")
        if not span:
            continue
        try:
            start, end = _parse(span[0]), _parse(span[1])
        except (ValueError, IndexError, TypeError) as e:
            raise ValueError(f"Horário inválido em {day}: use HH:MM") from e
        if start >= end:
            raise ValueError(f"Em {day}, o início precisa ser antes do fim")
        out["days"][day] = [span[0], span[1]]
    return out


def is_open(schedule: dict | None, now: datetime) -> bool:
    """Sem horário configurado (ou desligado) = sempre aberto."""
    if not schedule or not schedule.get("enabled"):
        return True
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(ZoneInfo(schedule.get("timezone") or "America/Sao_Paulo"))
    span = (schedule.get("days") or {}).get(DAYS[local.weekday()])
    if not span:
        return False
    return _parse(span[0]) <= local.time() < _parse(span[1])
