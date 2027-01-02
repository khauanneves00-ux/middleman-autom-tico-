# Pagamentos: confirmação manual pela equipe

Não há gateway de pagamento. O bot **não gera PIX pagável, não recebe e não envia dinheiro**: ele registra saldos. A equipe recebe o pagamento por fora, confere que o valor entrou e só então usa `/confirmar_pagamento`. Saques também são pagos por fora e depois marcados com `/confirmar_saque`.

## Fluxo

1. Abra um ticket, defina comprador, vendedor, item e valor. Os dois clicam em **Confirmar** (não há cancelar).
2. O ticket é limpo e, 5 segundos depois, saem **Informações do Middleman** e o pagamento.
3. Um administrador confere o recebimento e usa `/confirmar_pagamento` dentro do ticket. Fora dele, informe `id:` (número da transação ou código do ticket).
4. Saem, com 3 segundos de intervalo: pagamento confirmado, Protocolos de Segurança e Atendimento em Andamento.
5. O comprador clica em **Liberar Dinheiro**. O saldo entra na carteira do vendedor e o ticket é excluído em 5 minutos.
6. O vendedor usa o painel da Wallet (ou `/carteira`) e pede o saque.
7. Um administrador envia o PIX e usa `/confirmar_saque id:<número da solicitação>`.

## Painel da Wallet

Defina o canal em `/painel middleman` > Configurações > Disputas E Suporte. O dono do servidor publica o painel com `/painel wallet` nesse canal. Botões: Sacar, Ver Saldo e Ver Extrato (saques concluídos), todos com resposta privada.

## Disputas e suporte

- Canais da equipe: `/painel middleman` > Configurações > Disputas E Suporte. Sem canal, o aviso vai para a log privada.
- Uma disputa aberta bloqueia os saques do comprador e do vendedor, sem mover saldo.
- Depois da decisão, o bot avisa no ticket e o exclui em 1 minuto. A equipe finaliza somente por `/finalizar disputa` dentro do ticket (se o canal foi apagado, `/finalizar disputa ticket:MM-000001`). Comprador vencedor recebe o valor do item (a taxa não é devolvida); vendedor vencedor recebe o valor do item; **Ambos** divide o valor do item (sem a taxa) meio a meio, e o centavo que sobrar vai para o comprador.
- Quem participa da negociação não pode assumir nem decidir.

## Encerramento

`/finalizar ticket` (somente equipe). Com dinheiro retido ou disputa aberta o ticket não fecha. A exclusão automática exige o canal de log privada.

## Comandos de administrador

| Comando | ID | O que faz |
|---|---|---|
| `/confirmar_pagamento` | negociação | Confirma o pagamento recebido |
| `/confirmar_entrega` | negociação | Confirma o recebimento no lugar do comprador |
| `/reembolsar` | negociação | Devolve o valor do item (sem a taxa) à carteira do comprador enquanto o valor não foi liberado |
| `/confirmar_saque` | saque | Marca o saque como pago (depois de enviar o PIX) e avisa o usuário |
| `/consultar_transacao` | negociação | Mostra dados, estado, movimentações e disputas |

O ID da negociação é o número da transação (`3`) ou o código do ticket (`MM-000001`).

## Taxas

A única taxa é a do Middleman (`/painel` > Configurações > Valores E Taxas), paga pelo comprador. O vendedor recebe o valor do produto e saca sem desconto.

## Variáveis (todas opcionais, além de `DISCORD_TOKEN`)

| Variável | Para quê |
|---|---|
| `PAYMENTS_GUILD_ID` | Limitar os pagamentos a um servidor. Sem ela, vale em todos. |
| `DATABASE_PATH` | Banco principal do bot |
| `PAYMENTS_DATABASE_PATH` | Banco financeiro. Padrão: `intermediacao-pagamentos.db` ao lado do principal |

Os saldos ficam em um banco separado. Na hospedagem, use disco persistente.

## Rodar e testar

```bash
pip install -r requirements.txt
python main.py
python -m unittest discover -s tests
```

## Integração com gateway no futuro

- `payments/manual.py` é o ponto que gera a cobrança. `payments/rzmpay.py` (cliente da API) e `payments/webhook.py` (assinatura) estão guardados, sem uso.
- A lógica real completa (webhook, reconciliação, MED, saques pela API) está no commit `e8aead3` deste repositório.
- Uma integração real também precisa decidir quem paga a tarifa da gateway, que hoje não existe no sistema.
