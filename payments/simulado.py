"""Gateway FICTÍCIA do ambiente de simulação. Não usa rede, credenciais nem dinheiro.

É o único ponto que "fala com a gateway". Numa integração real, troque por uma classe que
crie a cobrança de verdade (o cliente da RZMPay continua em rzmpay.py, sem uso hoje).
"""


class SimulatedGateway:
    def pix_code(self, ticket_code, tx_id, total_cents):
        """Copia e cola fictício, único por negociação. Nenhum banco aceita este texto."""
        return f"PIX-SIMULACAO-{ticket_code}-VALOR-{total_cents}-N{tx_id}"
