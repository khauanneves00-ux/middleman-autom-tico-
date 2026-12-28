# Pagamentos: AMBIENTE DE SIMULAÇÃO

Nenhum dinheiro real é movimentado. O bot não cria cobranças, não envia PIX, não saca e não chama a RZMPay. Não precisa de credenciais.

## Fluxo de teste

1. Abra um ticket, defina pagador, recebedor, produto e valor. Os dois confirmam.
2. O painel **Pagamento Da Negociação** aparece com um PIX fictício (`PIX-SIMULACAO-...`).
3. Um administrador usa `/simular_pagamento id:MM-000001`.
4. O comprador clica em **Confirmar Recebimento Do Produto**.
5. O vendedor confere em `/carteira` e pede `/sacar`.
6. Um administrador usa `/simular_saque id:<número da solicitação>`.

## Comandos de administrador

| Comando | ID | O que faz |
|---|---|---|
| `/simular_pagamento` | negociação | Aprova o pagamento |
| `/simular_entrega` | negociação | Confirma o recebimento no lugar do comprador |
| `/simular_reembolso` | negociação | Reembolsa enquanto o valor não foi liberado |
| `/simular_saque` | saque | Conclui o saque e avisa o usuário |
| `/consultar_transacao` | negociação | Mostra dados, estado, movimentações e disputas |

O ID da negociação é o número da transação (`3`) ou o código do ticket (`MM-000001`). Quem participa da negociação não pode reembolsá-la nem decidir a disputa dela.

## Taxas

A única taxa é a do Middleman (`/painel` > Configurações > Valores E Taxas), paga pelo comprador. O vendedor recebe o valor do produto e saca sem desconto.

## Variáveis (todas opcionais, além de `DISCORD_TOKEN`)

| Variável | Para quê |
|---|---|
| `PAYMENTS_GUILD_ID` | Limitar a simulação a um servidor. Sem ela, vale em todos. |
| `DATABASE_PATH` | Banco principal do bot |
| `SIMULATION_DATABASE_PATH` | Banco da simulação. Padrão: `intermediacao-simulacao.db` ao lado do principal |

O saldo fictício fica em um banco separado, para nunca virar saldo real numa integração futura. Na hospedagem, use disco persistente.

## Rodar e testar

```bash
pip install -r requirements.txt
python main.py
python -m unittest discover -s tests
```

## Integração real no futuro

- `payments/simulado.py` é o ponto que gera a cobrança. `payments/rzmpay.py` (cliente da API) e `payments/webhook.py` (assinatura) estão guardados, sem uso.
- A lógica real completa (webhook, reconciliação, MED, saques pela API) está no commit `e8aead3` deste repositório.
- Uma integração real também precisa decidir quem paga a tarifa da gateway, que hoje não existe no sistema.
