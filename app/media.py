"""Arquivos das conversas (comprovantes, áudios, PDFs). Ficam no disco do WA-agent, por workspace;
o banco guarda só os metadados (tipo, nome, tamanho, sha256). O hospedeiro baixa por `GET /v1/media/{id}`."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from pathlib import Path

MAX_BYTES = 16 * 1024 * 1024
_SAFE = re.compile(r"[^A-Za-z0-9._-]")


class MediaError(ValueError):
    pass


def decode(b64: str) -> bytes:
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise MediaError("Arquivo inválido (base64).") from e
    if not data:
        raise MediaError("Arquivo vazio.")
    if len(data) > MAX_BYTES:
        raise MediaError("Arquivo maior que 16 MB.")
    return data


def kind_of(mime: str) -> str:
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    return "document"


def store(media_dir: str, workspace_id: str, message_id: str, data: bytes, mime: str,
          filename: str | None) -> dict:
    """Grava o arquivo e devolve os metadados que vão em `messages.media`."""
    folder = Path(media_dir) / _SAFE.sub("_", workspace_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / _SAFE.sub("_", message_id)).write_bytes(data)
    mime = (mime or "application/octet-stream").split(";")[0].strip()[:100]
    return {
        "id": message_id,
        "kind": kind_of(mime),
        "mime": mime,
        "filename": (filename or "").strip()[:200] or None,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def path_for(media_dir: str, workspace_id: str, message_id: str) -> Path:
    return Path(media_dir) / _SAFE.sub("_", workspace_id) / _SAFE.sub("_", message_id)


def text_for_ai(meta: dict, caption: str | None) -> str:
    """O que a IA lê no lugar do arquivo (ela não vê o conteúdo)."""
    kind = meta.get("kind")
    label = {
        "image": "uma imagem (ex.: comprovante)",
        "audio": "um áudio",
        "video": "um vídeo",
    }.get(str(kind), f"o documento {meta.get('filename') or ''}".strip())
    note = f"[A pessoa enviou {label}; o arquivo foi guardado e entra no chamado.]"
    return f"{note} {caption}".strip() if caption else note
