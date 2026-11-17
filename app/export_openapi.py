"""Exporta a especificação OpenAPI para docs/openapi.json.

    python -m app.export_openapi            # grava docs/openapi.json
    python -m app.export_openapi --check    # falha se o arquivo estiver desatualizado (use no CI)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .config import Settings
from .main import create_app

TARGET = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"


def render() -> str:
    app = create_app(Settings(database_url="sqlite://", worker_enabled=False), object())  # type: ignore[arg-type]
    return json.dumps(app.openapi(), ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def main() -> int:
    text = render()
    if "--check" in sys.argv:
        if not TARGET.exists() or TARGET.read_text(encoding="utf-8") != text:
            print("docs/openapi.json está desatualizado: rode `python -m app.export_openapi`", file=sys.stderr)
            return 1
        print("docs/openapi.json está em dia")
        return 0
    TARGET.write_text(text, encoding="utf-8")
    print(f"gravado {TARGET} ({len(text) // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
