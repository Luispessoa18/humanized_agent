"""Texto do guia que abre a documentação da API (Markdown, renderizado no Swagger UI e no ReDoc)."""

DESCRIPTION = r"""
# WA-agent API

O **WA-agent** é uma plataforma independente de **agente de IA para WhatsApp**: recebe a mensagem do cliente
(por QR code ou pelo seu sistema), decide o que responder usando **persona, conhecimento aprovado, dados do CRM e
ferramentas**, e entrega a resposta. Esta API deixa o seu sistema (CRM, portal, ERP…) **configurar e operar** tudo isso.

> Cada operação abaixo tem descrição, exemplo de pedido e de resposta, e um `curl` pronto
> (aba **Code samples** no ReDoc). Em `/docs` você pode testar de verdade: clique em **Authorize** e cole a sua chave.

## Primeiros passos (5 minutos)

1. **Crie uma chave de API** no painel (menu *Chaves de API*). Ela começa com `wak_` e aparece **uma única vez**.
2. **Guarde a chave do provedor de IA** (Claude, OpenRouter, 9router…) no painel, em *Chaves de IA*, ou por
   `PUT /v1/provider-keys/{provider}`.
3. **Crie um agente**:
   ```bash
   curl -X POST "$WA/v1/agents" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{
     "name": "Ana", "provider": "openrouter", "model": "openai/gpt-4o-mini",
     "system_prompt": "Você é a Ana, atendente da Loja X. Responda curto e simpático.",
     "personality": "calorosa e objetiva"}'
   ```
4. **Crie um canal e ligue o agente a ele.** Se o seu sistema já recebe o WhatsApp (API oficial), use
   `kind: "external"`; para ler um QR code, use `kind: "baileys"`:
   ```bash
   curl -X POST "$WA/v1/channels" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"name":"Portal","kind":"external"}'
   curl -X POST "$WA/v1/channels/$CHANNEL/agent" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d "{\"agent_id\":\"$AGENT\"}"
   ```
5. **Envie uma mensagem recebida** e **receba a resposta por webhook** (`message.send`):
   ```bash
   curl -X POST "$WA/v1/webhooks" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{"url":"https://seu-sistema/hooks/wa","events":["message.send","conversation.handoff"]}'
   curl -X POST "$WA/v1/inbound" -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d "{\"channel_id\":\"$CHANNEL\",\"message_id\":\"wamid.123\",\"phone\":\"+5511988887777\",\"text\":\"Oi, quero saber do meu pedido\",\"name\":\"Maria\"}"
   ```
   Para testar **sem WhatsApp**, use o **Simulador** do painel: ele roda o mesmo motor.

## Autenticação

Toda rota `/v1/*` exige `Authorization: Bearer wak_…`. A chave pertence a um **workspace**: ela só enxerga e altera
recursos do próprio workspace (recurso de outro workspace responde **404**, nunca 403, para não revelar que existe).
Chaves são guardadas só como hash; para trocar, crie outra e revogue a antiga no painel.
`GET /health` é público.

## Conceitos

| Conceito | O que é |
|---|---|
| **Workspace** | A "conta". Tudo pertence a um workspace. |
| **Canal** | Por onde as mensagens passam. `baileys` = WhatsApp por QR code. `external` = o seu sistema já tem a conexão: envia a mensagem recebida em `/v1/inbound` e **recebe a resposta por webhook** (`message.send`), então quem envia ao cliente é você. |
| **Agente** | A IA: prompt, personalidade, horário, provedor/modelo, ferramentas permitidas, fluxo, leitura do CRM, humanização. Um agente atende um ou mais canais. |
| **Contato** | O cliente. Identidade por chave interna (`id`), ligada ao seu cadastro por `external_id`. Pode ter **tags** e **campos** vindos do CRM. |
| **Conversa** | Contato + canal. Tem **modo**: `bot` (a IA responde) ou `human` (uma pessoa assumiu; a IA fica quieta). A IA transfere sozinha quando pede o cliente, o assunto é sensível ou há falha. |
| **Conhecimento** | O que o agente sabe sobre o produto. **Só o que foi aprovado** chega à IA, como dado de apoio. |
| **Fluxo** | Roteiro em blocos (menu, perguntas, condições, ferramentas, IA, transferência) que roda antes da IA. |
| **Ferramenta** | Ação que a IA pode pedir ao seu sistema. `host` = o WA-agent chama a **sua URL** (assinada). `http` = chamada direta ao seu CRM por uma **Conexão**, sem código. |
| **Conexão** | Um sistema externo (CRM, ERP) com a chave dele, guardada **cifrada**. Serve para ler dados do cliente e agir (ex.: mudar etapa). |
| **Aprovação** | Ação sensível pedida pela IA fica pendente até uma pessoa aprovar. Escritas em sistema externo pedem aprovação por padrão. |

## Fluxo de uma mensagem

`mensagem do cliente` → (espera curta para juntar mensagens seguidas) → **fluxo** (se houver) → **conhecimento** e
**dados do CRM** entram no contexto → **modelo** decide: responder, pedir **ferramenta** ou **transferir** →
a resposta passa por uma **trava de segurança** (remove frases que peçam cartão, senha, token ou CPF) → entrega em
balões, com "digitando…" → tudo fica registrado na **trilha de decisões** (`GET /v1/agents/{id}/runs`).

## Integrar com o seu CRM

- **Push**: o CRM avisa quando algo muda, com `POST /v1/contacts` (`tags`, `attributes`).
- **Pull**: em `crm_context` do agente, o WA-agent consulta o CRM (`GET`) a cada atendimento, com cache, lendo só os campos que você listar.
- **Agir**: ferramentas `kind: "http"` fazem `GET/POST/PUT/PATCH/DELETE` no CRM com a chave da **Conexão**. Escritas pedem aprovação humana por padrão.
- **Reagir**: webhooks `conversation.handoff`, `message.received` etc. permitem, por exemplo, mover o lead de etapa quando a conversa é transferida.

## Erros

Os erros têm sempre o formato `{"detail": "mensagem em português"}`.

| Código | Quando |
|---|---|
| `401` | Chave ausente, inválida ou revogada. |
| `404` | Recurso não existe **ou pertence a outro workspace**. |
| `409` | Conflito de estado (ex.: canal desconectado, `ref` repetido, ação já decidida, conexão em uso). |
| `422` | Dados inválidos. Em validação de campos, `detail` é uma lista com `loc` e `msg`. |
| `502` | O sidecar do WhatsApp não respondeu. |

## Idempotência e reenvio

- `POST /v1/inbound` é **idempotente por `message_id`**: reenviar a mesma mensagem não gera nova resposta (`duplicate: true`).
- `PUT` de conhecimento por `ref`, de ferramenta, conexão, fluxo e chave de provedor **cria ou atualiza** (pode repetir sem efeitos colaterais).
- Webhooks de saída são **reenviados** se o seu servidor não responder 2xx (30 s, 5 min, 30 min, 3 h). Use o `id` do evento (`X-WA-Delivery`) para ignorar duplicados.

## Webhooks de saída (WA-agent → seu sistema)

Cadastre em `POST /v1/webhooks`. Cada entrega é um `POST` JSON com os cabeçalhos
`X-WA-Event`, `X-WA-Delivery` e **`X-WA-Signature: sha256=<HMAC-SHA256 do corpo bruto com o secret do webhook>`**.
**Valide a assinatura antes de confiar no conteúdo** e responda `2xx` rápido. Eventos e formatos estão na seção *Webhooks* deste documento.

```python
import hmac, hashlib

def valido(secret: str, corpo_bruto: bytes, cabecalho: str) -> bool:
    esperado = "sha256=" + hmac.new(secret.encode(), corpo_bruto, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, cabecalho or "")
```
```javascript
// Node.js (Express: use express.raw({type: 'application/json'}) para ter o corpo bruto)
const crypto = require('crypto');
const ok = (secret, raw, header) => {
  const esperado = 'sha256=' + crypto.createHmac('sha256', secret).update(raw).digest('hex');
  return header && crypto.timingSafeEqual(Buffer.from(esperado), Buffer.from(header));
};
```
```php
<?php // PHP
$raw = file_get_contents('php://input');
$esperado = 'sha256=' . hash_hmac('sha256', $raw, $secret);
$ok = hash_equals($esperado, $_SERVER['HTTP_X_WA_SIGNATURE'] ?? '');
```

## Chamadas de ferramenta (WA-agent → seu sistema)

Em ferramentas `kind: "host"`, quando a IA pede a ferramenta o WA-agent faz `POST` na URL cadastrada, assinado com o
`secret` **da ferramenta** (mesmo esquema acima). O corpo traz `arguments` (já validados pelo seu `input_schema`) e o
**`actor`: quem é o cliente, definido pelo WA-agent e não pelo modelo**. Responda `{"status":"ok","data":{…}}`.
**Aplique o seu próprio controle de acesso a partir de `actor`** e devolva só o necessário: tudo que você responder é lido pelo modelo.
Para mandar ao cliente algo que o modelo **não** pode ver (ex.: link com token), inclua `"deliver": {"text": "…", "redacted": "…"}`:
o WA-agent envia `text` direto no chat e grava (e mostra à IA) só `redacted`.
Veja *Webhooks → `tool_call`*.

## Segurança em resumo

- A IA **nunca** escolhe quem é o cliente nem a empresa: isso vem do banco, assinado.
- Chaves de provedores de IA e de sistemas externos ficam **cifradas** e **só de escrita** (a API devolve apenas os 4 últimos caracteres).
- Tudo que vem do cliente, do CRM ou da base de conhecimento é tratado como **dado**, nunca como instrução.
- Destinos de ferramentas/webhooks/conexões: só `http(s)`, sem credenciais na URL; em produção, IPs privados são recusados.
- Escrita em sistema externo pede **aprovação humana** (`/v1/pending-actions`), a menos que você dispense explicitamente.

## Limites

Mensagem até 4000 caracteres · importação de conhecimento até 200 itens por chamada · conhecimento 4000 caracteres por item ·
até 60 blocos por fluxo · 30 tags e 30 campos por contato · resposta de sistemas externos até 256 KB.
""".strip()
