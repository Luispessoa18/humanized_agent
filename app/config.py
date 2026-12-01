"""Configuração por variáveis de ambiente (prefixo WA_)."""

from __future__ import annotations

import os
from dataclasses import dataclass


def load_dotenv(path: str = ".env") -> None:
    """Lê `.env` (CHAVE=valor) para o ambiente. Variáveis já definidas no sistema vencem. O arquivo
    guarda as chaves de LLM/CRM fora do banco e fora do git (.gitignore)."""
    try:
        with open(path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "sim")


@dataclass(frozen=True)
class Settings:
    env: str = "dev"
    database_url: str = "sqlite:///data/wa-agent.db"
    admin_password: str = "admin"
    secret_key: str = "dev-secret-key-change-me-0123456789abcdef"
    sidecar_url: str = "http://127.0.0.1:3010"
    sidecar_secret: str = "dev-sidecar-secret-change-me-0123456789"
    timezone: str = "America/Sao_Paulo"
    #: Processa a fila da IA e os webhooks em segundo plano (desligado nos testes).
    worker_enabled: bool = True
    #: Permite ferramentas/webhooks em IPs privados/loopback (necessário em dev: o hospedeiro é local).
    allow_private_urls: bool = True
    local_llm_url: str = "http://127.0.0.1:8080"
    #: Chave mestra da API de administração (/admin/v1). Vazia = API de administração desligada.
    admin_api_key: str = ""
    #: Pasta dos arquivos das conversas (comprovantes, áudios, PDFs).
    media_dir: str = "data/media"

    @property
    def is_prod(self) -> bool:
        return self.env == "production"


def load_settings() -> Settings:
    load_dotenv()
    env = os.environ.get("WA_ENV", "dev")
    base = Settings(env=env)
    s = Settings(
        env=env,
        database_url=os.environ.get("WA_DATABASE_URL", base.database_url),
        admin_password=os.environ.get("WA_ADMIN_PASSWORD", base.admin_password),
        secret_key=os.environ.get("WA_SECRET_KEY", base.secret_key),
        sidecar_url=os.environ.get("WA_SIDECAR_URL", base.sidecar_url).rstrip("/"),
        sidecar_secret=os.environ.get("WA_SIDECAR_SECRET", base.sidecar_secret),
        timezone=os.environ.get("WA_TIMEZONE", base.timezone),
        worker_enabled=_flag("WA_WORKER", True),
        allow_private_urls=_flag("WA_ALLOW_PRIVATE_URLS", env != "production"),
        local_llm_url=os.environ.get("WA_LOCAL_LLM_URL", base.local_llm_url).rstrip("/"),
        admin_api_key=os.environ.get("WA_ADMIN_API_KEY", ""),
        media_dir=os.environ.get("WA_MEDIA_DIR", base.media_dir),
    )
    if s.is_prod:
        for name in ("WA_ADMIN_PASSWORD", "WA_SECRET_KEY", "WA_SIDECAR_SECRET"):
            if name not in os.environ:
                raise RuntimeError(f"{name} é obrigatório em produção")
        if len(s.secret_key) < 32 or len(s.sidecar_secret) < 32:
            raise RuntimeError("WA_SECRET_KEY e WA_SIDECAR_SECRET precisam ter ao menos 32 caracteres")
        if len(s.admin_password) < 12:
            raise RuntimeError("WA_ADMIN_PASSWORD precisa ter ao menos 12 caracteres em produção")
        if s.admin_api_key and len(s.admin_api_key) < 32:
            raise RuntimeError("WA_ADMIN_API_KEY precisa ter ao menos 32 caracteres")
    return s
