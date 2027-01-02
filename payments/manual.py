"""Gerador do código interno da cobrança. Não há gateway: nada aqui cria um PIX pagável.

O pagamento é recebido fora do bot e confirmado pela equipe (/confirmar_pagamento). Numa integração,
troque por uma classe que crie a cobrança de verdade (o cliente da RZMPay está em rzmpay.py, sem uso).
"""


class ManualGateway:
    def pix_code(self, ticket_code, tx_id, total_cents):
        """Referência da cobrança; não é exibida aos usuários."""
        return f"{ticket_code}-{total_cents}-{tx_id}"
