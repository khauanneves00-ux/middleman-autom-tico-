# Pagamentos com RZMPay

## Como funciona

1. Pagador e recebedor confirmam a negociação no ticket.
2. O bot publica a cobrança. O comprador clica em **Gerar Cobrança PIX** e informa nome, e-mail e CPF/CNPJ (exigidos pela API; o bot não guarda).
3. Total = valor do produto + tarifa da gateway + taxa de intermediação.
4. O pagamento só vale depois que o bot consulta a API e confere status, valor e ticket.
5. O valor do vendedor fica **pendente** na carteira.
6. Só o comprador libera, em **Confirmar Recebimento**.
7. O vendedor saca com `/sacar`.

O saldo reservado é um controle interno do bot, **não um bloqueio bancário**. O dinheiro fica na sua conta RZMPay, e o dono da conta consegue sacá-lo por fora. Mantenha na conta pelo menos o total pendente + liberado + em saque (Financeiro > Saldo Na RZMPay).

## Variáveis de ambiente

| Variável | Obrigatória | Para quê |
|---|---|---|
| `DISCORD_TOKEN` | sim | Token do bot |
| `RZMPAY_TOKEN` | pagamentos | Token da credencial; também assina o webhook |
| `RZMPAY_CLIENT_ID` | pagamentos | Client ID da credencial |
| `PAYMENTS_GUILD_ID` | pagamentos | Único servidor onde os pagamentos funcionam |
| `WEBHOOK_PORT` | não | Padrão: `PORT`, ou 8080 |
| `DATABASE_PATH` | recomendada | SQLite em disco persistente |
| `RZMPAY_BASE_URL` | não | Padrão: `https://api.rzmpay.com/api/v1` |

Sem `RZMPAY_TOKEN` e `PAYMENTS_GUILD_ID` o bot funciona como antes.

## Iniciar

```bash
pip install -r requirements.txt
python main.py          # inicia o bot e o servidor do webhook
python -m unittest discover -s tests   # testes com API simulada
```

O bot não lê o `.env` sozinho. Na hospedagem, cadastre as variáveis no painel. No computador: `uv run --env-file .env python main.py`.

## Painel da RZMPay

1. Conta aprovada (verificação de identidade concluída).
2. API > Credenciais: permissões **Gerar cobrança**, **Consultar transações**, **Solicitar saque PIX**, **Consultar saldo** e **Consultar MED**.
3. Se ativar a lista de IPs, inclua o IP fixo de saída da hospedagem.
4. Webhook: URL `https://SEU-DOMINIO/webhook/rzmpay`, com os eventos de transação e de MED (`med.opened`, `med.closed`).

O webhook exige HTTPS público. `GET /health` responde `{"ok": true}` para conferir. A assinatura `X-Webhook-Signature` é o HMAC-SHA256 do corpo com o token.

Na Discloud, `TYPE=bot` não recebe conexões de fora: é preciso um plano com site, ou hospedar onde haja domínio público. Sem webhook, o pagamento é confirmado pelo botão **Já Paguei** ou pela reconciliação, que só consulta depois que a cobrança vence (30 minutos).

## No Discord

- Financeiro: `/painel` > **Financeiro** (administradores).
- Antes da primeira cobrança: **Configurar Taxas** (tarifa por PIX e taxa de saque). A taxa de intermediação continua em **Valores E Taxas**.
- Disputas são avisadas no canal de logs privadas. Configure-o.
- Carteira: `/carteira`. Saque: `/sacar`.

## Disputas, MED e reembolso

- **Pedir Análise** bloqueia a liberação. A equipe decide em **Resolver Disputa**: `LIBERAR` ou `REEMBOLSAR`. Quem participa da negociação não decide.
- A API não tem estorno. Envie o PIX ao comprador pelo app do seu banco ou pelo painel, e registre `REEMBOLSAR` com o comprovante na justificativa.
- MED (contestação no banco) bloqueia o valor. Se o saldo já foi liberado, fica em "Bloqueado Por MED". Se já foi sacado, o prejuízo é da conta: cobre o vendedor por fora.
- Saque sem resposta fica **Em verificação** com o valor reservado. Veja no painel da RZMPay se ele existe e use **Conferir Saque** (número da gateway, ou 0). O bot nunca reenvia sozinho.

## Limitações

- Cobrança de R$ 0,75 a R$ 300,00, já com as taxas. Saque de R$ 1,00 a R$ 3.000,00.
- Não há ambiente de testes (sandbox). O primeiro teste real usa dinheiro real: comece com um valor baixo.
- Não há link de pagamento na API, por isso não existe o botão "Abrir Pagamento".
- O Discord não permite escrever na área de transferência: **Copiar PIX** mostra o código em um bloco com botão de copiar.
- Não há status "Aprovado" para saque; os estados são os da API.
- Não há endpoint de tarifas. A tarifa da gateway é a configurada no painel e é corrigida pelo valor que a API devolve na cobrança.
- A taxa de saque é descontada do vendedor.
- As etapas antes da dupla confirmação continuam em memória, como antes: um reinício nessa fase perde o preenchimento.
