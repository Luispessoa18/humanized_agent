# CLAUDE.md — WA-agent

Plataforma independente de WhatsApp + agente de IA. Arquitetura: `docs/00-arquitetura.md` (fonte da verdade;
atualize no mesmo commit se divergir). Origem do código: gateway-ops (`services/whatsapp`, `apps/api/src/ai`).

## Stack
Python 3.12, FastAPI, SQLAlchemy 2 + SQLite, Jinja2 + HTMX (painel em HTML; sem build de front), sidecar Node/Baileys em `sidecar/`.
(Decisão do dono: Python em vez de TypeScript — a arquitetura original previa Hono/React.)

## Regras
1. **Independente:** nada de empresas/tickets/SLA aqui. O hospedeiro liga contatos por `external_id`.
2. **Escopo por workspace** em toda consulta; recurso de outro workspace → 404.
3. **Sidecar sem regra de negócio** e sem porta pública; eventos assinados com HMAC.
4. **Segredos nunca em log**; chaves de API só como hash; IA nunca recebe credenciais (herdado do gateway-ops).
5. **Toda rota POST do painel** exige `X-CSRF`; toda rota `/v1` exige chave de API; teste para cada.
6. Mensagens do usuário sempre escapadas no HTML (Jinja autoescape — não usar `|safe`).
7. Textos de UI em pt-BR; código, tabelas e endpoints em inglês. Datas em UTC no banco.
8. Commits: Conventional Commits, sem linha `Co-Authored-By`. Rode `python -m pytest` antes de concluir.

## Comandos
`.venv/Scripts/python -m pytest` · `.venv/Scripts/python -m uvicorn app.main:app_factory --factory --reload` · `cd sidecar && npm test`
