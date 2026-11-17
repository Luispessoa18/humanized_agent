# Integrando um CRM (ou qualquer sistema) ao agente

O agente conversa com o cliente. Para ser útil de verdade ele precisa **saber quem é o cliente** (etapa, tags,
plano) e **agir** no seu sistema (mudar etapa, abrir tarefa). Há três mecanismos, combináveis.

| Mecanismo | Direção | Quando usar |
|---|---|---|
| **Push** (`POST /v1/contacts`) | CRM → WA-agent | o CRM já sabe quando algo muda e avisa; zero consulta em tempo de conversa |
| **Contexto do CRM** (leitura por conexão) | WA-agent → CRM (GET) | o dado muda sempre e o CRM não empurra; consulta com cache curto |
| **Ferramentas HTTP** | WA-agent → CRM (GET/POST/PUT/PATCH/DELETE) | o agente precisa consultar algo específico ou **alterar** algo (ex.: etapa) |
| **Ferramentas `host` + webhooks** | WA-agent ⇄ seu sistema | lógica sua: o WA-agent chama sua URL assinada |

## 1. Cadastrar a conexão (uma vez)

```http
PUT /v1/connections/crm
{ "base_url": "https://api.seucrm.com/v1",
  "auth_type": "bearer",            // bearer | header | query | basic | none
  "auth_name": null,                // header/query: nome (ex. "X-API-Key"); basic: usuário
  "credential": "SUA-CHAVE-DO-CRM", // só escrita
  "extra_headers": {"X-Tenant": "acme"} }
```

- A chave é **cifrada** no banco (Fernet, derivada de `WA_SECRET_KEY`), **nunca** volta por API ou painel
  (só os 4 últimos caracteres) e **nunca** vai ao modelo, ao log, à trilha de decisão ou ao webhook.
  Alternativa sem guardar nada: `"credential_ref": "env:CRM_TOKEN"`.
- O destino é sempre o `base_url`: o modelo não escolhe host. Em produção, IPs privados são recusados.
- `POST /v1/connections/crm/test {"path": "/me"}` devolve só `ok` e o código HTTP (nunca o corpo).
- Trocar `WA_SECRET_KEY` invalida as chaves guardadas: cadastre de novo.

## 2. Ler dados do cliente

**Push** — o CRM manda quando muda:
```http
POST /v1/contacts
{ "external_id": "lead-42", "phone": "+5511988887777",
  "tags": ["vip", "b2b"],                       // substitui a lista
  "attributes": {"Plano": "Pro", "Limite": 5000, "Velho": null} }   // mescla; null remove
```
**Pull** — em *Agentes → Dados do cliente no CRM* (ou `PATCH /v1/agents/{id}`):
```json
{ "crm_context": { "connection": "crm", "path": "/contacts/{contact.external_id}",
                   "fields": {"Etapa": "stage.name", "Tags": "tags.*.name", "Plano": "custom_fields.plan"},
                   "ttl_seconds": 300 } }
```
Caminhos: `a.b`, `lista.0.id`, `lista.*.nome` (mapeia a lista). Só os campos listados são lidos: o resto da
resposta (CPF, margem…) **nunca chega ao modelo**. Variáveis no caminho: `{contact.external_id}`,
`{contact.phone}`, `{contact.phone_digits}`, `{contact.id}`, `{contact.name}`, `{conversation.id}`.

O resultado entra no prompt como **dado** (`<dados_crm>`, com aviso de que não é instrução) e vira variáveis de
fluxo: `{{tags}}`, `{{crm_etapa}}`… (uma condição de fluxo pode ramificar por tag). Se o CRM cair, o
atendimento continua com o último valor conhecido.

## 3. Agir no CRM (ferramentas HTTP, sem código)

```http
PUT /v1/tools/mudar_etapa
{ "kind": "http",
  "description": "Move o lead para outra etapa do funil",
  "input_schema": {"type":"object","properties":{"stage":{"type":"string","enum":["novo","negociacao","fechado"]}},
                   "required":["stage"], "additionalProperties": false},
  "http": { "connection": "crm", "method": "POST", "path": "/leads/{contact.external_id}/stage",
            "body": {"stage": "{args.stage}", "via": "wa-agent"},
            "response_fields": {"etapa": "stage"} } }
```
- `{args.x}` precisa existir no `input_schema` (conferido ao salvar). O valor único `"{args.score}"` mantém o tipo
  (número, booleano); dentro de texto vira string. Valores no **caminho** são codificados (sem `../`).
- Escritas (`POST/PUT/PATCH/DELETE`) **pedem aprovação humana por padrão** (`requires_confirmation`); mande
  `false` explicitamente para dispensar. Leituras (`GET`) não pedem.
- Argumentos fora do schema são recusados antes de qualquer chamada. O erro que o modelo vê é sempre genérico
  ("O sistema respondeu 500."), nunca o corpo do CRM.
- Sem `response_fields`, a resposta é cortada em 2 KB: **liste os campos** para não vazar dados pessoais.

Para lógica própria use `kind: "host"` (padrão): o WA-agent faz `POST` na sua URL com o envelope assinado
(`X-WA-Signature`) e o contato identificado pelo banco, não pelo modelo.

## 4. Receber eventos (webhooks)

`POST /v1/webhooks {"url": "...", "events": ["message.received","conversation.handoff"]}`. Cada entrega é
assinada (`X-WA-Signature: sha256=<HMAC do corpo com o secret>`), tem `X-WA-Event` e `X-WA-Delivery`, e é
reenviada com espera crescente (30 s, 5 min, 30 min, 3 h). Os eventos de contato trazem `external_id` e `tags`.
Exemplo de uso: ao `conversation.handoff`, o CRM move o lead para "Atendimento humano".

## 5. Modelo de segurança (resumo)
1. Quem é o cliente vem do banco; o modelo só escolhe **nome e argumentos** (validados).
2. Chave do sistema externo: cifrada, só escrita, fora de prompt/log/trilha/HTML.
3. Destino fixo na conexão; caminho sem `..`/`//`; sem redirecionamento; SSRF bloqueado em produção.
4. Escrita no CRM pede aprovação; o que o CRM devolve é filtrado por campos permitidos.
5. Tudo que vem do CRM, do cliente ou do conhecimento é **dado**, nunca instrução.
