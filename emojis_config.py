"""Emojis das etapas da negociação: troque aqui, em um só lugar.

Cada valor pode ser:
  - o nome de um emoji do bot (arquivo em assets/), como "pp_ticket";
  - um emoji personalizado no formato "<:nome:123456789012345678>";
  - um emoji comum, como "✅";
  - None, para não mostrar emoji.
"""

TITULOS = {
    "funcao": "mm_funcoes",
    "item": "mm_item",
    "valor": "pp_valor",
    "resumo": "pp_ticket",
    "confirmacao": "pp_confirmar",
    "confirmado": "pp_confirmar",
    "cancelado": "mm_cancelar",
    "pagamento": "mm_carteira",
    "negociacao": "mm_negociacao",
    "sucesso": "mm_pago",
    "protocolos": "mm_seguranca",
    "andamento": None,
    "adicionar": "mm_adicionar",
    "informacoes": "mm_info_mm",
    "disputa_solicitada": "mm_confirmado",
    "disputa_assumida": "mm_suporte",
    "wallet": "mm_wallet",
    "reembolso": "mm_reembolso",
    "suporte_assumido": "mm_suporte",
    "disputa_resolvida": "mm_info_mm",
    "atencao": "mm_alerta",
}

BOTOES = {
    "comprador": "mm_cifrao",
    "vendedor": "mm_carrinho",
    "confirmar_solicitacao": "pp_confirmar",
    "cancelar_solicitacao": "mm_cancelar",
    "qr": "mm_qr",
    "copiar_pix": "mm_pix",
    "verificar_pagamento": "mm_verificar",
    "liberar": "pp_confirmar",
    "disputa": "mm_luvas",
    "suporte": "mm_suporte",
    "ambos": "mm_ambos",
    "adicionar_id": "mm_adicionar_id",
    "sacar": "mm_saque",
    "saldo": "mm_saldo",
    "extrato": "mm_extrato",
}
