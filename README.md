# WA-agent

Painel + API de **WhatsApp com agente de IA**, independente e reutilizável. O gateway-ops (e outros
sistemas) integram por API `/v1` e chaves de API. Arquitetura e roadmap: `docs/00-arquitetura.md`.

**Stack:** Python 3.12 · FastAPI · SQLite (SQLAlchemy) · Jinja2 + HTMX (painel em HTML no servidor) ·
sidecar Node com Baileys (única parte fora de Python: conexão por QR code).

## Rodar em dev

**Windows (CMD, sem Docker):** dê dois cliques em `start.bat` (ou rode `start.bat` no CMD). Ele prepara o
ambiente na primeira vez, abre o sidecar em outra janela, sobe o painel e abre o navegador.

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt     # Linux/Mac: .venv/bin/pip
cd sidecar && npm install && cd ..

# terminal 1 — sidecar do WhatsApp
cd sidecar && WA_SIDECAR_SECRET=dev-sidecar-secret-change-me-0123456789 WA_AGENT_URL=http://127.0.0.1:8000 \
  DATA_DIR=../data/sessions PORT=3010 node src/server.js

# terminal 2 — servidor + painel
.venv/Scripts/python -m uvicorn app.main:app_factory --factory --reload
```

Abra http://127.0.0.1:8000 (senha dev: `admin`) → **Canais** → adicionar → **Conectar** → ler o QR.
Ou tudo junto: `docker compose up --build`.

Testes: `.venv/Scripts/python -m pytest` · sidecar: `cd sidecar && npm test`.

## Documentação da API (Swagger / OpenAPI)

Com o servidor no ar:

| Onde | O que é |
|---|---|
| `/docs` | **Swagger UI**: clique em *Authorize*, cole a chave `wak_…` e teste cada rota de verdade |
| `/redoc` | Leitura mais confortável, com a aba *Code samples* (curl de cada operação) |
| `/openapi.json` | A especificação OpenAPI 3.1 (para gerar clientes: `openapi-generator`, `openapi-python-client`…) |
| `docs/openapi.json` | A mesma especificação, versionada no repositório |

A documentação tem guia de primeiros passos, conceitos, erros, idempotência, verificação de assinatura (Python, Node, PHP), exemplo de pedido
e de resposta de **cada** operação, os 6 eventos de webhook e o formato da chamada de ferramentas. Ela é **verificada pelos testes**: rota nova
sem documentação, exemplo que não cabe no esquema, resposta real diferente da documentada ou segredo nos exemplos quebram a suíte.
Depois de mudar a API: `python -m app.export_openapi` (e `--check` no CI).

## Simulador

Menu **Simulador**: converse com o agente sem WhatsApp, como **cliente cadastrado** (com id, tags e campos) ou **número desconhecido**.
Usa o mesmo motor das conversas reais e mostra o caminho de cada resposta. Não envia nada a WhatsApp nem a webhooks, e as ferramentas
são simuladas, a menos que você marque "ferramentas reais". Não espera de verdade: em vez disso mostra quanto o agente **leria** e **digitaria**.

## Humanização (padrão de todo agente)

O agente age como uma pessoa. Em *Agentes → Naturalidade* (ou `humanization` na API):

| Situação | Padrão |
|---|---|
| Conversa **parada** (sem troca há mais de 5 min) | demora **30 a 90 s**, sorteados, para "ler" |
| **Chat aberto** (troca em andamento) | lê em **2 a 6 s** e já responde |
| Digitação | "digitando…" pelo tempo de escrever a resposta: **4 caracteres/s** (média humana no celular), ±30% aleatório, entre 1,5 e 25 s por balão |
| Depois de ler | marca como **lida** (tique azul); o tempo que o modelo já levou pensando conta como tempo de digitar |
| Juntar mensagens | espera 4 s por mensagens seguidas antes de responder |

Tudo é configurável. Em canal `external` o atraso vale, mas não existe "digitando…" (quem envia é o seu sistema). Cada conversa espera em
paralelo, então uma resposta "lendo" por 90 s não trava as outras. Para um atendimento mais rápido, suba `chars_per_second` (ex.: 8) e reduza
`cold_min/cold_max`.

## Agente de exemplo: gateway de pagamentos (Pagnow)

Botão em *Agentes → Agente de exemplo*, ou `python -m app.seed_pagnow --provider 9router --model <modelo> --base-url <endereço>`.
Cria **Pagnow — Suporte**: persona de suporte técnico de gateway, **47 itens de conhecimento aprovados** (recusas de cartão e códigos de retorno,
PIX, boleto, chargeback, erros de API 4xx/5xx, idempotência, webhooks, sandbox x produção, conciliação, repasse…) e um fluxo de triagem
(`Pagnow · triagem`, não ligado por padrão). É conhecimento **geral de mercado**: taxas, prazos contratados e limites da Pagnow **não** estão lá de
propósito (o agente não inventa e transfere); edite com as regras reais. Rodar de novo não duplica nem sobrescreve o que você editou.
A chave do provedor você cola em *Chaves de IA*.

## Dois jeitos de ligar um WhatsApp

| Canal | Quando usar | Como funciona |
|---|---|---|
| **WhatsApp por QR code** (`baileys`) | número próprio, sem API oficial | o sidecar mantém a sessão; leia o QR em *Canais* |
| **Externo** (`external`) | o seu sistema/portal já tem a conexão (ex.: API oficial) | você manda a mensagem recebida em `POST /v1/inbound`; a resposta da IA volta no webhook `message.send` e o **seu** sistema envia |

## O agente de IA

Em **Agentes**: ativar/desativar, prompt base, personalidade, horário de atendimento (fora dele a IA não
responde e avisa uma vez), naturalidade (espera, "digitando…", balões), provedor (Claude, modelo local ou
teste), ferramentas permitidas e canais. **Decisões** mostra o caminho de cada resposta (entrada, o que o
modelo pediu, ferramentas, transferência, custo). Em **Conversas**: *Assumir* e *Devolver à IA*.
Responder pelo painel assume a conversa.

Regras de segurança do motor: o contato vem do banco e vai **assinado** ao seu sistema (o modelo só escolhe
nome e argumentos da ferramenta, validados por JSON Schema); ações marcadas `requires_confirmation` esperam
aprovação em **Aprovações**; a chave do LLM é só referência (`env:ANTHROPIC_API_KEY`), nunca guardada;
resposta que peça cartão/senha/token/CPF é cortada; falha da IA transfere para uma pessoa.

## API v1 (Authorization: Bearer wak_…)

Crie a chave em **Chaves de API**. Documentação interativa em `/docs`.

| Método | Rota | Para quê |
|---|---|---|
| GET/POST | `/v1/channels` (`kind`: `baileys` \| `external`) | listar / criar canal |
| POST | `/v1/channels/{id}/start` · GET `/v1/channels/{id}` | iniciar sessão QR / ver status |
| POST | `/v1/channels/{id}/agent` | vincular agente ao canal |
| POST | `/v1/inbound` | **canal externo:** mensagem recebida (idempotente por `message_id`) |
| POST | `/v1/messages` | enviar texto `{channel_id, to, text}` |
| POST | `/v1/contacts` | upsert por `external_id` (chave do seu sistema) |
| GET | `/v1/conversations` · `/v1/conversations/{id}/messages` | ler conversas |
| PUT | `/v1/conversations/{id}/mode` | `bot` ou `human` |
| GET/POST/PATCH | `/v1/agents` · `/v1/agents/{id}` | criar, ver, ajustar (enabled, schedule, prompt, personalidade…) |
| GET | `/v1/agents/{id}/runs` | trilha de decisões |
| PUT/GET/DELETE | `/v1/tools/{nome}` | ferramentas do seu sistema (o `secret` aparece só na criação) |
| GET/POST/DELETE | `/v1/webhooks` | endpoints de eventos (o `secret` aparece só na criação) |
| GET/POST | `/v1/pending-actions` · `/{id}/approve` · `/{id}/reject` | aprovações |

**Webhooks de saída** (corpo JSON, cabeçalhos `X-WA-Signature: sha256=<HMAC do corpo com o secret>`,
`X-WA-Event`, `X-WA-Delivery`; reenvio com espera crescente): `message.received`, `message.send`,
`conversation.handoff`, `pending_action.created`, `pending_action.decided`, `channel.status`.

**Chamada de ferramenta** (WA-agent → seu sistema): `POST <url da ferramenta>` com
`{tool, arguments, conversation_id, channel_id, actor:{workspace_id, id, external_id, name, phone}}`,
assinada com o `secret` da ferramenta. Responda `{"status":"ok","data":{...}}`. Para mandar ao cliente algo que a IA não
pode ver (ex.: link com token), inclua `"deliver": {"text": "…", "redacted": "…"}`: o WA-agent envia `text` no chat e guarda só `redacted`. **Aplique o seu próprio
escopo a partir de `actor`** e devolva só o necessário: o que você responder o modelo lê.

## Provedores de IA
Menu **Chaves de IA** (e o mesmo cartão dentro de cada agente): cole a chave de cada provedor **uma vez** (Claude, OpenRouter,
9router, modelo local). Todos os agentes daquele provedor passam a usá-la sozinhos. Para o **9router** guarde também o endereço
(ex.: `http://host:20128/v1`). A chave fica **cifrada** no banco, só para escrita: depois só aparecem os 4 últimos caracteres.
No agente basta escolher o provedor e o modelo (ex.: `oc/deepseek-v4.1-flash-free`).

Avançado (opcional, dentro do agente): apontar uma variável de ambiente (`env:NOME`) ou um endereço só para aquele agente.
Ordem de uso da chave: variável indicada no agente > chave guardada do provedor > variável padrão
(`ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY`, `NINEROUTER_API_KEY`, também lida do arquivo `.env`).
API: `PUT /v1/provider-keys/{provider}` com `{"credential": "...", "base_url": "..."}`.
Falha transitória (429/5xx) tem uma nova tentativa; se o provedor cair de vez, a conversa vai para uma pessoa.

## Integrar um CRM
Conexões (URL + chave do sistema, cifrada), leitura de etapa/tags/campos, ferramentas HTTP que escrevem no CRM
(com aprovação) e webhooks: veja **`docs/01-integracao-crm.md`**. Em *Conhecimento* cada agente tem a própria base
(só o que uma pessoa aprovou chega à IA) e em *Fluxos* há roteiros em blocos que rodam antes da IA.

## Estado
- **Fase A:** canais por QR, inbox, status de entrega, chaves de API.
- **Fase B:** agentes, canal externo, ferramentas assinadas, confirmação humana, handoff, horário, trilha de
  decisões, webhooks com reenvio, fila persistente.
- **Fase C (esta):** conexões com CRM (chave cifrada), ferramentas HTTP (GET/POST/PUT/PATCH/DELETE), contexto do
  CRM no prompt e nos fluxos, tags/campos por push, conhecimento por agente com aprovação, fluxos em blocos com
  mapa visual, grafo das decisões.
- **Falta:** transcrição de áudio (Whisper) — exige baixar a mídia no sidecar; Cloud API oficial direta;
  Alembic; SSE; fallback entre agentes; cifrar também os segredos de ferramentas/webhooks.

## Produção (hidrachat.cloud) e painel admin

Em produção o serviço roda como **Hidrachat** em `https://hidrachat.cloud` (nginx + Let's Encrypt; site em
`/etc/nginx/sites-available/hidrachat.cloud`). O uvicorn e o sidecar ouvem **só em 127.0.0.1** (8765 e 3765); a porta
8765 não fica aberta no firewall. `/internal/` é bloqueado no nginx; `/login` e a API têm limite por IP.

- `/` landing pública · `/login` entra no painel · `/docs` API.
- **`/admin`** (mesma senha do painel): todos os clientes (workspaces), agentes, requisições à API, tokens e custo
  estimado por período, cliente, agente e modelo; criar cliente, gerar/revogar chave, suspender, preço por modelo.
- **API de administração `/admin/v1`** com `Authorization: Bearer $WA_ADMIN_API_KEY` (só no `.env`, nunca para cliente):
  `GET/POST /admin/v1/workspaces` (`external_ref` único, devolve a 1ª chave uma vez), `PATCH /admin/v1/workspaces/{id}`
  (`name`, `active`), `GET/POST /admin/v1/workspaces/{id}/keys`, `POST …/keys/{key_id}/revoke`, `GET /admin/v1/usage?days=&workspace_id=`.
- Cliente suspenso: as chaves dele recebem 403 e a IA não responde nas conversas dele.
- Cada chamada a `/v1` e `/admin/v1` fica em `api_requests` (rota, status, tempo, IP, prefixo da chave; nunca corpo
  nem chave), 90 dias. Custo = tokens × preço do modelo (`model_prices`, editável em *Admin › Preços*; senão a tabela
  de `ai/providers.py`). Cada turno grava `provider` e `model` usados.
- Produção exige `WA_ADMIN_PASSWORD` com 12+ caracteres e `WA_ADMIN_API_KEY` com 32+ (se definida).

## Segurança
Chaves de API só como hash; eventos do sidecar e webhooks assinados (HMAC); painel com CSRF e cookie
`SameSite=Lax`; sidecar sem porta pública; mensagens escapadas no HTML; URLs de ferramenta/webhook só
http(s) e, em produção, sem IP privado (SSRF). Segredos de ferramentas e webhooks ficam em texto no banco
(necessário para assinar): proteja o arquivo `data/` e cifre antes de multiusuário. Baileys não é oficial:
risco de bloqueio do número e licença do `libsignal` (GPL-3.0) — ver ADR 006 do gateway-ops.
