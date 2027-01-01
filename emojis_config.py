"""Emojis das etapas da negociação: troque aqui, em um só lugar.

Cada valor pode ser:
  - o nome de um emoji do bot (arquivo em assets/), como "pp_ticket";
  - um emoji personalizado no formato "<:nome:123456789012345678>";
  - um emoji comum, como "✅";
  - None, para não mostrar emoji.
"""

TITULOS = {
    "funcao": "pp_ticket",
    "item": "pp_editar",
    "confirmar_item": "pp_conferir",
    "valor": "pp_valor",
    "confirmar_valor": "pp_conferir",
    "resumo": "pp_ticket",
    "confirmacao": "pp_confirmar",
    "confirmado": "pp_confirmar",
    "cancelado": "pp_cancelar",
    "pagamento": None,
    "negociacao": "pp_conferir",
    "sucesso": None,
    "protocolos": None,
    "andamento": None,
}

BOTOES = {
    "comprador": "pp_valor",
    "vendedor": "pp_participante",
    "confirmar_dado": "pp_confirmar",
    "editar_dado": "pp_editar",
    "confirmar_solicitacao": "pp_confirmar",
    "cancelar_solicitacao": "pp_cancelar",
    "qr": "ic_imagem",
    "copiar_pix": "pp_confirmar",
    "verificar_pagamento": "pp_conferir",
    "liberar": "pp_confirmar",
    "disputa": "pp_cancelar",
    "suporte": "pp_participante",
}
