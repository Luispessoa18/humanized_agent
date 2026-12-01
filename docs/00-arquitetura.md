# WA-agent — Arquitetura (rascunho para aprovação)

Plataforma independente de **agente de IA + WhatsApp**, com painel próprio. Pode rodar sozinha, ser
plugada no gateway-ops e reutilizada em outros projetos.

## 1. Princípios
1. **Independente:** não conhece empresas, tickets, SLA nem CRM. Conhece *workspaces*, *contatos*,
   *conversas*, *agentes* e *ferramentas*.
2. **Integra por contrato:** API REST + webhooks assinados (HMAC) + ferramentas HTTP/MCP registradas pelo
   sistema hospedeiro. O gateway-ops é só o primeiro cliente.
3. **Enxuto:** um processo Node, um banco, um painel. Instalação em 1 comando (`docker compose up` ou `pnpm start`).
4. **Segurança herdada do gateway-ops:** a IA não recebe segredos, escrita sensível exige confirmação humana,
   segredos nunca em log, identidade por chave interna (não só telefone).

## 2. Stack
> **Revisão (decisão do dono):** a stack passou a ser **Python** — FastAPI + SQLAlchemy/SQLite + painel em
> HTML no servidor (Jinja2 + HTMX), sem build de front. O motor de IA (Fase B) reaproveita o `services/ai`
> (Python). A única peça Node é o sidecar Baileys (`sidecar/`), pois não há equivalente maduro em Python.
> A tabela abaixo é o desenho original; onde disser Hono/React/Drizzle, leia FastAPI/Jinja2+HTMX/SQLAlchemy.

| Camada | Escolha | Motivo |
|---|---|---|
| Servidor | Node 22 + TypeScript + **Hono** | leve, fácil de embutir |
| Banco | **SQLite** (libsql) via **Drizzle**; Postgres opcional depois | zero instalação |
| WhatsApp | Interface `Channel`: adapter **Baileys** (QR) e **Cloud API** | os dois já existem no gateway-ops |
| IA | Interface `LlmProvider`: Claude, OpenAI-compatível (llama.cpp local) | substitui o `services/ai` em Python |
| Ferramentas | Registro de *tools*: HTTP (webhook do hospedeiro) e cliente MCP | o hospedeiro expõe suas ações |
| Painel | **Vite + React + Tailwind**, servido pelo próprio servidor | sem SSR, sem 2º deploy |
| Tempo real | SSE | igual ao gateway-ops |
| Fila | tabela `jobs` + worker no mesmo processo (BullMQ só se escalar) | evita Redis |
| Testes | Vitest + Playwright | |

## 3. Estrutura
```
WA-agent/
  apps/server/      # API, canais, motor da IA, worker
  apps/panel/       # painel web
  packages/sdk/     # cliente TS para hospedeiros (API + verificação de webhook)
  packages/contracts/ # schemas Zod compartilhados
  docs/  tasks/
```

## 4. Modelo de dados (mínimo)
`workspaces` · `api_keys` (hash) · `channels` (tipo, status, config cifrada) · `contacts` (`external_id` do
hospedeiro + telefones) · `conversations` · `messages` · `agents` (persona, regras, modelo, humanização,
ferramentas permitidas) · `tools` · `tool_calls` · `pending_actions` · `knowledge_entries` (aprovação humana) ·
`workflows` · `webhook_endpoints` · `deliveries` · `audit_events` (append-only, hash encadeado).

## 5. Contrato com o hospedeiro (gateway-ops)
- **Entrada:** `POST /v1/contacts` (upsert por `external_id`), `POST /v1/messages` (enviar), `POST /v1/agents/:id/run`.
- **Saída (webhooks):** `message.received`, `conversation.handoff`, `pending_action.created`, `channel.status`.
- **Identificação:** o hospedeiro resolve *quem é o contato* e devolve um **actor token** assinado; as tools
  chamadas pela IA levam esse token. Hoje isso é o `ai-bridge` + `BotOrchestrator` do gateway-ops.
- **Ferramentas:** o hospedeiro registra `tools` (nome, JSON Schema, URL, `requires_confirmation`). As 15
  ferramentas atuais de `apps/api/src/ai/tool-catalog.ts` viram o primeiro registro.

## 6. Mapeamento do que existe hoje
| gateway-ops | Destino |
|---|---|
| `services/whatsapp` (Baileys) | `apps/server/src/channels/baileys` |
| `packages/messaging` | `apps/server/src/channels` (interface + Cloud API) |
| `services/ai` (FastAPI) | `apps/server/src/ai` (reescrita em TS) |
| `apps/api/src/ai` (`classifier`, `local-ai-client`, regras, RAG) | `apps/server/src/ai` |
| `apps/api/src/automation` (workflows) | `apps/server/src/workflows` |
| `apps/web/.../automations/*` | `apps/panel` |
| `ai-bridge`, `BotOrchestrator`, `tool-catalog` | **ficam** no gateway-ops como adaptador do WA-agent |

## 7. Roadmap
- **Fase A — Núcleo:** monorepo, workspaces + API keys, Channel Baileys, conversas/mensagens, painel com QR e inbox.
- **Fase B — Agente:** `LlmProvider` (Claude + local), persona/regras, humanização, ferramentas HTTP, confirmação humana.
- **Fase C — Conhecimento e workflows:** RAG com aprovação, transcrição de áudio, editor de workflows.
- **Fase D — Integração:** SDK, webhooks, adaptador no gateway-ops (`AI_MODE=wa-agent`), migração gradual e remoção do código duplicado.
- **Fase E — Produção:** Cloud API oficial, auditoria encadeada, Postgres opcional, empacotamento.

## 8. Riscos
- Baileys fora da API oficial: risco de bloqueio e licença do `libsignal` (GPL-3.0) — ver ADR 006 do gateway-ops.
- Modelo local de 0,8B é fraco; produção deve usar Claude.
- Reescrever o motor de Python para TS tem custo; alternativa é manter `services/ai` como sidecar.
- Durante a migração há duas fontes da verdade; o gateway-ops só perde o código quando a Fase D passar nos testes E2E atuais.

## 9. Atualização (Fase B) — decisões do dono
- **Serviço separado de verdade:** o WA-agent não conhece o CRM. Um segundo portal, que já tem a conexão com a
  API oficial, também o usa: por isso existe o **canal `external`** (entrada por `/v1/inbound`, saída pelo
  webhook `message.send`). O Baileys é só mais um canal.
- **Produto:** o agente de IA atende "como uma pessoa" e é operado por comandos/painel: ativar/desativar,
  horário de atendimento, prompt base, personalidade, ferramentas permitidas, humanização.
- **Visão das decisões:** `agent_runs.trace` guarda cada passo (modelo, ferramenta, transferência, trava). A tela
  *Decisões* é a primeira versão; a visualização em grafo ("rede de decisões") entra na Fase C.
- **Por agente (Fase C):** base de conhecimento do produto (com aprovação humana antes de a IA usar), fluxos em
  blocos e regras próprias. Hoje o escopo por agente já vale para prompt, personalidade, horário, ferramentas e canais.
- **Fila persistente:** `conversations.bot_due_at` no banco substitui timers em memória (risco do ADR 007 do gateway-ops).
- **Ainda não feito:** agente reserva (fallback) quando o provedor cai (hoje a conversa vai para um humano);
  retomar conversas fora do horário quando o atendimento reabre; limite de custo por agente.

## 10. Atualização (Fase D) — adaptador no gateway-ops (2026-11-17)
- O gateway-ops ganhou `AI_MODE=wa-agent` (ADR 008 de lá): publica contatos (`external_id` = id do contato),
  as ferramentas do catálogo como `kind: host` e o webhook de `conversation.handoff`/`pending_action.created`.
- Para isso, `PUT /v1/tools/{name}` e `POST /v1/webhooks` aceitam um `secret` **definido pelo hospedeiro**
  (≥ 32, só escrita): um segredo só, guardado no `.env` dele, em vez de um por ferramenta.
