"""Conteúdo do agente de exemplo "Pagnow — Suporte": gateway de pagamentos e erros comuns.

ATENÇÃO: é conhecimento GERAL DE MERCADO (cartão, PIX, boleto, API, webhooks, chargeback). Taxas, prazos contratados,
limites e regras específicas da Pagnow NÃO estão aqui de propósito: o agente é instruído a não inventá-los e a
transferir para uma pessoa. Edite/adicione os itens com as regras reais antes de usar com clientes."""

AGENT_NAME = "Pagnow — Suporte"

SYSTEM_PROMPT = """Você é a Lia, do suporte da Pagnow, um gateway de pagamentos (cartão, PIX e boleto). Você atende lojistas e desenvolvedores pelo WhatsApp.

Como atender:
- Responda em português do Brasil, curto: no máximo 2 frases (cerca de 200 caracteres) por mensagem, claro e sem jargão desnecessário. Faça UMA pergunta por vez e não despeje tudo de uma vez.
- Entenda o problema antes de explicar. Peça o que falta: ID da transação (ou e2eId do PIX, NSU/TID), data e hora, valor, meio de pagamento, ambiente (sandbox ou produção) e a mensagem ou código de erro.
- Use o conhecimento aprovado para explicar as causas mais comuns e os próximos passos. Se o conhecimento não cobre o caso, diga que vai confirmar com a equipe e transfira. Nunca invente.
- Taxas, prazos contratados, limites e regras do contrato do cliente: você NÃO tem esses dados. Não invente números. Você pode explicar como costuma funcionar no mercado quando o conhecimento disser, deixando claro que vale o contrato; para valores exatos, transfira para uma pessoa.
- NUNCA peça nem aceite número de cartão, CVV, senha, token ou chave secreta. Se o cliente enviar, peça que apague a mensagem e explique que o suporte nunca pede esses dados.
- Transfira para uma pessoa quando houver: contestação/chargeback de valor relevante, suspeita de fraude, dinheiro que sumiu ou cobrança duplicada, dados bancários ou contratuais, cliente muito irritado ou pedido de atendente.
- Nunca prometa prazo de solução, estorno ou liberação que você não possa garantir."""

PERSONALITY = ("Calma, empática com quem está perdendo venda, objetiva e didática. Explica com exemplos simples, "
               "sem rodeios e sem exagerar nos emojis (no máximo um por conversa).")

HANDOFF_MESSAGE = "Vou chamar alguém do time técnico da Pagnow pra continuar com você por aqui. Já deixo o resumo do seu caso com eles."

# (ref, título, resposta, palavras-chave)
KNOWLEDGE: list[tuple[str, str, str, str]] = [
    # ── Cartão: recusas e códigos ────────────────────────────────────────────
    ("cartao-recusado", "Cartão recusado: o que significa e o que fazer",
     "A recusa quase sempre vem do emissor (banco do cliente) ou do antifraude, não do gateway. Peça ao cliente para tentar outro cartão ou falar com o banco. "
     "Para o lojista: confira o código de retorno, não repita a tentativa automaticamente em loop e peça o ID da transação para investigar.",
     "recusada recusado negada nao autorizada cartão não passou"),
    ("cartao-51", "Código 51: saldo ou limite insuficiente",
     "O cliente não tem limite disponível para o valor. Em compra parcelada, o valor TOTAL reserva o limite, não só a primeira parcela. "
     "Sugira outro cartão, pagar com PIX ou boleto, ou aguardar a fatura liberar limite.",
     "51 limite saldo insuficiente sem limite"),
    ("cartao-05", "Código 05: não autorizada (emissor recusou)",
     "Recusa genérica do banco emissor, sem detalhar o motivo (pode ser bloqueio preventivo, suspeita de fraude ou regra interna). "
     "O gateway não consegue ver o motivo. Oriente o cliente a falar com o banco ou tentar outro cartão, e evite repetir a mesma tentativa várias vezes.",
     "05 não autorizada nao autorizada emissor recusou nao honrar"),
    ("cartao-dados", "Códigos 14, 54 e 55: dados do cartão errados",
     "14 = número de cartão inválido, 54 = cartão vencido, 55 = senha incorreta. São erros de digitação ou cartão vencido: peça para conferir número, validade e CVV, "
     "ou usar outro cartão. Cartão vencido não passa mesmo que o cliente tenha limite.",
     "14 54 55 inválido vencido validade cvv digitação"),
    ("cartao-57", "Códigos 57, 62 e 78: transação não permitida ou cartão restrito",
     "O cartão não está habilitado para esse tipo de compra (internet, parcelado, internacional) ou está bloqueado/restrito (ex.: cartão novo ainda não desbloqueado). "
     "O cliente resolve no app do banco liberando compras online, ou usa outro meio de pagamento.",
     "57 62 78 não permitida bloqueado restrito desbloquear compra online"),
    ("cartao-41-43", "Códigos 41 e 43: cartão perdido ou roubado",
     "São recusas definitivas (hard decline): NÃO tente de novo. Ao comprador, mostre apenas uma mensagem genérica de recusa e peça para falar com o banco. "
     "O lojista não deve insistir nem comentar o motivo com o cliente.",
     "41 43 perdido roubado extraviado hard decline"),
    ("cartao-91-96", "Códigos 91 e 96: emissor fora do ar ou falha do sistema",
     "Problema temporário do banco ou da rede. Pode tentar de novo uma vez após alguns minutos. Se persistir por muito tempo ou afetar vários clientes, "
     "pode ser instabilidade: confira a página de status e abra um chamado com horário e IDs de exemplo.",
     "91 96 emissor indisponível fora do ar falha sistema instabilidade"),
    ("retentativa", "Quando posso tentar cobrar de novo (retentativa)",
     "Recusas temporárias (51 sem limite, 91, 96, timeout) permitem poucas retentativas com intervalo. Recusas definitivas (14, 41, 43, 54, e muitas 57/62) não: repetir não adianta. "
     "Retentar em excesso pode acionar bloqueios do banco e do antifraude e até multas das bandeiras. Prefira pedir outro cartão ou oferecer PIX.",
     "retentativa tentar de novo repetir cobrança insistir loop soft decline"),
    ("antifraude", "Pagamento recusado ou em análise pelo antifraude",
     "A análise de risco pode recusar ou segurar o pedido por valor fora do padrão, endereço divergente, muitas tentativas, dispositivo/IP suspeito ou dados incompletos. "
     "Ajuda: enviar dados completos do pagador (CPF, e-mail, telefone, endereço), evitar várias tentativas seguidas e, quando disponível, usar autenticação 3DS. "
     "Pedido em análise manual pode demorar: não confirme a entrega antes da aprovação.",
     "antifraude fraude risco análise manual em análise segurado revisão"),
    ("3ds", "3D Secure (3DS): autenticação do cliente no banco",
     "O banco pede uma confirmação extra (app ou código). Reduz fraude e, em geral, a responsabilidade por chargeback de fraude passa ao emissor quando a compra foi autenticada. "
     "Problemas comuns: cliente não conclui o desafio, pop-up/iframe bloqueado, timeout. Peça para tentar de novo no mesmo navegador, sem bloqueadores.",
     "3ds 3d secure autenticação desafio banco confirmação"),
    ("autorizacao-captura", "Autorização e captura são coisas diferentes",
     "Autorizar reserva o limite do cliente; capturar efetiva a cobrança. Se você autoriza e não captura dentro do prazo, a autorização expira e o limite volta ao cliente; "
     "capturar depois do prazo falha. O prazo depende da bandeira e do contrato. Para venda imediata, use captura automática.",
     "autorização captura pré-autorização expirou capturar pré autorização"),
    ("cancelamento-cartao", "Cancelamento e estorno de venda no cartão",
     "Cancelamento no mesmo dia normalmente evita a cobrança; depois vira estorno e aparece como crédito na fatura do cliente, que pode levar uma ou até duas faturas "
     "(o prazo é do banco, o gateway não controla). Cancelamento parcial é possível até o valor capturado. Peça o ID da transação para conferir o status.",
     "cancelar estorno estornar reembolso devolução cartão fatura cancelamento parcial"),
    ("parcelamento", "Parcelamento: erro de parcelas inválidas",
     "O erro aparece quando o número de parcelas passa do máximo permitido, o valor de cada parcela fica abaixo do mínimo ou o tipo (com/sem juros) não está habilitado na conta. "
     "Confira os parâmetros enviados (número e tipo de parcelamento) e o que está habilitado no contrato.",
     "parcelas parcelamento parcela mínima juros inválido número de parcelas"),

    # ── PIX ──────────────────────────────────────────────────────────────────
    ("pix-expirado", "PIX: QR Code expirado ou pagamento recusado",
     "O QR Code dinâmico tem validade. Pagar depois de expirar é recusado pelo banco ou devolvido. Gere um novo QR Code para o pedido. "
     "Também é recusado se o cliente tenta pagar valor diferente de um QR com valor fixo.",
     "pix expirado qr code expirou copia e cola validade valor diferente"),
    ("pix-nao-baixou", "PIX pago mas o pedido não foi confirmado",
     "O PIX liquida em segundos, então primeiro confira o status da cobrança pelo ID da transação ou e2eId. Se está pago e o pedido não baixou, o problema costuma ser o webhook: "
     "veja se o endpoint responde 2xx e consulte a transação pela API. Peça o e2eId e o horário do pagamento para a equipe investigar.",
     "pix pago não baixou não confirmou pendente e2eid webhook comprovante"),
    ("pix-devolucao", "PIX: como fazer devolução",
     "A devolução pode ser total ou parcial e cai na conta do pagador em segundos. Pelas regras do PIX, a devolução pode ser feita em até 90 dias após o pagamento. "
     "Faça pela API ou painel informando a transação e o valor.",
     "pix devolução devolver estorno reembolso 90 dias"),
    ("pix-med", "PIX: contestação por fraude (MED)",
     "O Mecanismo Especial de Devolução permite que o cliente conteste um PIX por fraude ou golpe, em até 80 dias. Os bancos analisam e podem bloquear e devolver o valor, "
     "inclusive do recebedor. É um processo entre bancos: o lojista pode ter valor bloqueado. Caso assim, transfira para uma pessoa acompanhar.",
     "pix med fraude golpe contestação bloqueio devolução especial 80 dias"),
    ("pix-limite", "PIX recusado por limite do banco do pagador",
     "Quem define os limites do PIX (por transação, diário e noturno) é o banco do pagador, e o cliente pode ajustá-los no app. Se o PIX foi recusado no app do cliente, "
     "peça para aumentar o limite ou pagar em outro horário; a recusa não passa pelo gateway.",
     "pix limite noturno valor máximo recusado app banco"),

    # ── Boleto ───────────────────────────────────────────────────────────────
    ("boleto-compensacao", "Boleto: quanto tempo leva para compensar",
     "Em geral de 1 a 3 dias úteis após o pagamento, dependendo do canal (app do banco costuma ser mais rápido). Pagamentos no fim de semana ou feriado compensam no próximo dia útil. "
     "O pedido só é liberado depois da compensação.",
     "boleto compensação compensar dias úteis pagou liberar demora"),
    ("boleto-vencido", "Boleto vencido",
     "Depois do vencimento, o pagamento depende da configuração de multa e juros e do prazo limite de pagamento; passado esse limite o boleto não é mais aceito. "
     "O mais seguro é gerar um novo boleto (segunda via) para o pedido.",
     "boleto vencido vencimento segunda via nova multa juros expirado"),
    ("boleto-nao-baixou", "Boleto pago mas não baixou",
     "Aguarde a compensação (1 a 3 dias úteis). Passado esse prazo, confira o status pelo ID da transação e se o webhook está sendo recebido. "
     "Para investigar, peça o comprovante com o código de autenticação, a data do pagamento e o valor.",
     "boleto pago não baixou não compensou comprovante autenticação"),
    ("boleto-erro", "Erro ao gerar boleto (dados do pagador)",
     "O erro mais comum é dado do pagador inválido: CPF/CNPJ com dígitos errados, nome ou endereço incompletos, CEP inválido. Valide o documento antes de enviar "
     "e mande só números em CPF/CNPJ e CEP.",
     "gerar boleto erro cpf cnpj endereço cep inválido pagador dados"),

    # ── Chargeback ───────────────────────────────────────────────────────────
    ("chargeback", "Chargeback: o que é e como agir",
     "É a contestação do titular junto ao banco: o valor é debitado do lojista e fica retido até a decisão. Há prazo curto (em dias, varia por bandeira) para enviar a defesa com evidências. "
     "Não ignore a notificação. Como envolve valor e prazo, transfira para uma pessoa acompanhar o caso.",
     "chargeback contestação contestou disputa cobrança indevida não reconhece"),
    ("chargeback-evidencias", "Chargeback: evidências que ajudam na defesa",
     "Comprovante de entrega com rastreio e assinatura, nota fiscal, logs de acesso (IP, data e hora), conversas com o cliente, termos aceitos e, se houve, o resultado do 3DS. "
     "Quanto mais ligadas ao titular e à entrega, melhor. Envie dentro do prazo informado.",
     "chargeback defesa evidências provas comprovante entrega nota fiscal logs"),
    ("chargeback-prevencao", "Como reduzir chargeback",
     "Use um nome claro na fatura, deixe o contato fácil, tenha política de troca e reembolso visível, use 3DS e antifraude, confirme dados do pedido e envie com rastreio. "
     "Muita contestação por 'não reconheço' costuma ser nome confuso na fatura.",
     "prevenir chargeback reduzir evitar nome na fatura descriptor"),

    # ── API e integração ─────────────────────────────────────────────────────
    ("api-401", "Erro 401 (não autorizado)",
     "A chave é inválida, ausente ou revogada. Causas comuns: chave de sandbox usada em produção (ou o contrário), espaço ou quebra de linha copiados junto, cabeçalho de autenticação errado. "
     "Confira o ambiente, copie de novo a chave e gere outra se houver dúvida.",
     "401 unauthorized não autorizado chave inválida credencial token autenticação"),
    ("api-403", "Erro 403 (proibido)",
     "A credencial é válida, mas sem permissão para aquele recurso: IP do servidor fora da lista de liberados, conta não habilitada para o produto (ex.: PIX) ou ação restrita. "
     "Verifique a lista de IPs permitidos e as permissões habilitadas na conta.",
     "403 forbidden proibido permissão ip liberado allowlist não habilitado"),
    ("api-400-422", "Erros 400 e 422 (dados inválidos)",
     "A requisição chegou, mas algum campo está errado ou faltando. A resposta indica qual. Erros típicos: valor no formato errado (centavos x decimal), CPF/CNPJ com pontos, telefone sem DDI, e-mail inválido. "
     "Confira o formato exigido na documentação e o campo apontado no erro.",
     "400 422 bad request validação campo inválido formato centavos payload obrigatório"),
    ("api-429", "Erro 429 (muitas requisições)",
     "Você passou do limite de requisições. Faça novas tentativas com espera crescente (backoff) e reduza a frequência. "
     "Evite consultar status em loop: use webhooks para saber quando algo muda.",
     "429 rate limit muitas requisições limite taxa backoff polling"),
    ("api-5xx-timeout", "Erros 5xx e timeout: cuidado para não cobrar em duplicidade",
     "Se a requisição deu erro de servidor ou tempo esgotado, a cobrança PODE ter sido criada. Antes de tentar de novo, consulte o status pela sua referência ou use idempotência. "
     "Só então repita, com espera crescente. Se os 5xx persistirem, abra chamado com horário e request-id.",
     "500 502 503 504 timeout erro servidor cobrança duplicada tempo esgotado"),
    ("idempotencia", "Idempotência: evitando cobrança duplicada",
     "Envie uma chave de idempotência única por tentativa de pedido. Repetir a mesma requisição com a mesma chave devolve o mesmo resultado em vez de criar nova cobrança. "
     "Reusar a chave com dados diferentes costuma dar conflito (409). Gere a chave no seu sistema, uma por pedido.",
     "idempotência idempotency key chave duplicada duplicidade 409 conflito"),
    ("webhook-nao-chega", "Webhooks não estão chegando",
     "Confira: a URL é pública e com HTTPS válido; firewall/WAF não bloqueia; seu servidor responde 2xx rápido (sem redirecionar); o evento está habilitado. "
     "Veja o histórico de entregas e use o reenvio. Teste com uma ferramenta de captura de requisições para ver se algo chega.",
     "webhook não chega notificação callback url https firewall 2xx retorno reenvio"),
    ("webhook-duplicado", "Webhooks duplicados ou fora de ordem",
     "É normal: a entrega pode se repetir e chegar fora de ordem. Deduplique pelo id do evento e, antes de agir, consulte o estado atual da transação pela API. "
     "Valide a assinatura usando o corpo bruto da requisição, sem reformatar o JSON.",
     "webhook duplicado repetido fora de ordem assinatura deduplicar evento"),
    ("sandbox", "Sandbox x produção",
     "São ambientes separados, com chaves e endereços diferentes. Cartões e PIX de teste só funcionam no sandbox; cobranças reais só em produção. "
     "Erro clássico: subir para produção ainda com a chave de teste. Confira a chave e a URL antes de ir ao ar.",
     "sandbox produção teste homologação ambiente chave de teste go live"),
    ("chave-secreta", "Nunca exponha a chave secreta no front-end",
     "A chave secreta é só do servidor. No navegador ou app use a chave pública e a tokenização do cartão. Se a chave secreta vazou (repositório, front, print), "
     "revogue e gere outra imediatamente.",
     "chave secreta vazou front-end exposta segurança revogar token público"),
    ("pci-tokenizacao", "Tokenização e dados de cartão (PCI)",
     "Não guarde o número completo do cartão nem o CVV no seu sistema. Use tokenização: o cartão vira um token seguro para novas cobranças. "
     "Isso reduz muito o escopo de segurança (PCI DSS).",
     "pci tokenização token cartão armazenar guardar cvv segurança dados"),
    ("cors-ssl", "Erro de CORS ou SSL no checkout",
     "Erro de CORS ao chamar a API direto do navegador significa que a chamada deveria passar pelo seu servidor (que guarda a chave). "
     "Já erros de SSL indicam certificado inválido ou expirado no seu site ou no endpoint de webhook.",
     "cors ssl certificado https navegador bloqueado checkout erro origin"),

    # ── Financeiro e operação ────────────────────────────────────────────────
    ("conciliacao", "Valores diferentes na conciliação",
     "A diferença costuma vir de taxas descontadas, antecipação, estornos, chargebacks ou parcelas. Concilie por transação usando o relatório de liquidação (ID da transação), não pelo total do dia. "
     "Se ainda não fechar, mande 2 ou 3 IDs de exemplo com valor esperado e recebido.",
     "conciliação conciliar valor diferente divergência relatório liquidação extrato"),
    ("prazo-repasse", "Prazo de repasse (como funciona em geral)",
     "No mercado, costuma ser: débito e PIX rápidos (D+0/D+1), boleto 1 a 2 dias úteis após a compensação e crédito à vista em torno de D+30, parcelado mês a mês, com opção de antecipação. "
     "Isso é só uma referência de mercado: vale o prazo do contrato do cliente, e eu não tenho esse dado, então para o prazo exato transfira para uma pessoa.",
     "prazo repasse liquidação quando recebo d+1 d+30 antecipação receber dinheiro"),
    ("saque-nao-caiu", "Transferência ou saque não caiu na conta",
     "Confira se os dados bancários estão corretos e no mesmo CPF/CNPJ do titular da conta no gateway, e lembre dos dias úteis, feriados e horário de corte. "
     "Se o status mostra 'pago' e o dinheiro não aparece, peça o comprovante e o ID da transferência e transfira para uma pessoa.",
     "saque transferência não caiu conta bancária dados bancários titular feriado"),
    ("taxas", "Taxas e tarifas",
     "As taxas dependem do contrato (cartão por bandeira e parcelas, PIX, boleto, antecipação). Eu não tenho os valores do contrato do cliente, então não informo números: "
     "a pessoa responsável confirma. Ofereça transferir o atendimento.",
     "taxa taxas tarifa mdr custo quanto cobra porcentagem preço contrato"),
    ("split", "Split de pagamentos: erros comuns",
     "A soma das partes (percentuais ou valores) precisa fechar o valor total da venda; os recebedores precisam estar cadastrados e ativos; "
     "arredondamento de centavos pode deixar diferença. Confira a soma e quem está recebendo.",
     "split divisão pagamento recebedor marketplace percentual soma valor"),
    ("recorrencia", "Cobrança recorrente (assinatura) falhando",
     "A renovação falha, em geral, por cartão recusado, vencido ou sem limite. Use retentativas com intervalo e avise o cliente para atualizar o cartão. "
     "Cobrar de novo com o token salvo evita pedir os dados outra vez.",
     "recorrência assinatura renovação recorrente falhou mensalidade token cartão atualizar"),
    ("documento-invalido", "CPF ou CNPJ inválido",
     "O documento do pagador é validado (dígitos verificadores). Envie só números, sem pontos e traços. Desde julho de 2026 o CNPJ pode ter letras (CNPJ alfanumérico): "
     "valide conforme a regra nova e confira se o seu sistema aceita letras.",
     "cpf cnpj inválido documento dígito alfanumérico pagador validação"),

    # ── Segurança e atendimento ──────────────────────────────────────────────
    ("dados-sensiveis", "Cliente mandou dados de cartão, senha ou token no chat",
     "Peça com educação para apagar a mensagem e não enviar esses dados. O suporte NUNCA pede número de cartão, CVV, senha, token ou chave secreta. "
     "Para investigar, basta o ID da transação. Se foi uma chave secreta, oriente a revogar e gerar outra.",
     "enviei cartão número senha token chave segurança dados sensíveis mandou cvv"),
    ("abrir-chamado", "O que enviar para abrir um chamado de suporte",
     "ID da transação (e e2eId, NSU ou TID quando houver), data e hora aproximada, valor, meio de pagamento, ambiente (sandbox ou produção), mensagem e código de erro, "
     "e o request-id da resposta. Se possível, um print ou trecho de log SEM dados sensíveis (mascare cartão e chaves).",
     "chamado suporte abrir o que enviar informações id transação request id log print"),
    ("quando-transferir", "Quando passar para uma pessoa",
     "Contestação ou chargeback de valor relevante, suspeita de fraude, dinheiro que sumiu ou cobrança duplicada, dados bancários ou contratuais, taxas e prazos do contrato, "
     "cliente muito insatisfeito ou pedido de atendente.",
     "transferir atendente humano pessoa especialista escalar"),
]

# Menu de triagem (fluxo de exemplo; não vem ligado ao agente por padrão)
_TEMAS = [
    ("Pagamento recusado (cartão)", "cartão recusado erro de cartão", "cartao", "Pagamento recusado no cartão"),
    ("PIX", "pix qr code", "pix", "PIX"),
    ("Boleto", "boleto", "boleto", "Boleto"),
    ("Integração (API e webhooks)", "api webhook integração erro 401", "api", "Integração por API e webhooks"),
    ("Repasse e conciliação", "repasse conciliação saque", "fin", "Repasse, conciliação ou saque"),
    ("Chargeback", "chargeback contestação", "cb", "Chargeback / contestação"),
]


def triage_flow() -> dict:
    nodes: dict = {"menu": {"type": "menu", "text": "Oi, {{contact.first_name}}! Aqui é o suporte da Pagnow. Sobre o que você precisa de ajuda?",
                            "options": [], "retry_text": "Não entendi. Responda com o número da opção."}}
    for label, kw, key, tema in _TEMAS:
        nodes["menu"]["options"].append({"label": label, "keywords": kw.split(), "next": f"ia_{key}"})
        nodes[f"ia_{key}"] = {"type": "ai", "instructions":
                              f"O cliente escolheu o tema: {tema}. Cumprimente em uma frase e pergunte o ID da transação e o que está acontecendo."}
    nodes["menu"]["options"].append({"label": "Falar com uma pessoa", "keywords": ["atendente", "humano", "pessoa"], "next": "pessoa"})
    nodes["pessoa"] = {"type": "handoff", "message": "Já chamo alguém do time da Pagnow.", "reason": "Cliente pediu uma pessoa"}
    return {"name": "Pagnow · triagem", "trigger": {"on": "first_message"}, "start": "menu", "nodes": nodes}
