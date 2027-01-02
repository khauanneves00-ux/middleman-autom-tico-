"""Emojis personalizados do bot (assets/*/*.png).

Ao iniciar, o bot envia os que faltam como emojis do aplicativo e usa o nome e o ID que o Discord devolve
(<:nome:ID>). Se algum não estiver disponível, o painel aparece sem ele. Para trocar um desenho já enviado,
apague o emoji no Developer Portal (ou use outro nome)."""
import logging, os
import discord

import emojis_config

# Coleção atual de ícones (assets/icones2/ic_*.png)
NEW = tuple(f"ic_{n}" for n in ("tag", "megafone", "loja", "usuario", "grupo", "escudo", "engrenagem", "documento",
                                "calendario", "relogio", "saco", "cartao", "imagem", "proibido", "play", "esquerda",
                                "direita", "check", "cancelar", "lapis", "lixeira", "ticket", "lista", "grafico"))
NEW_DIR = os.path.join(os.path.dirname(__file__), "assets", "icones2")
# nome usado nas telas -> ícone da coleção
ALIASES = {
    "premium_3d_info": "documento", "premium_3d_megafone": "megafone", "premium_3d_engrenagem": "engrenagem",
    "premium_3d_lixeira": "lixeira", "premium_3d_play": "play",
    "ga_nome": "lapis", "ga_descricao": "documento", "ga_foto": "imagem", "ga_preco": "saco", "ga_promocao": "tag",
    "ga_editar_nome": "lapis", "ga_excluir_vermelho": "lixeira", "ga_desativar": "proibido", "ga_ativar": "play",
    "ga_status": "grafico", "ga_anterior": "esquerda", "ga_info": "documento", "ga_engrenagem": "engrenagem",
    "an_engrenagem": "engrenagem", "an_ingresso": "ticket", "an_camadas": "cartao", "an_voltar": "esquerda",
    "an_megafone_off": "proibido", "an_megafone_on": "megafone", "an_grafico": "grafico", "an_usuario": "usuario",
    "an_limite": "proibido", "an_documento": "documento", "an_grupo": "grupo", "an_lixeira": "lixeira",
    "an_confirmar": "check", "an_megafone": "megafone", "an_etiqueta": "tag", "an_canal": "lista",
    "pp_valor": "saco", "pp_conferir": "escudo", "pp_ticket": "ticket", "pp_participante": "grupo",
    "pp_cancelar": "cancelar", "pp_definir": "saco", "pp_editar": "lapis", "pp_confirmar": "check",
}
# coleção roxa do Moon Middleman (assets/moon/mm_*.png), na ordem da imagem de referência
MOON = tuple(f"mm_{n}" for n in (
    "adicionar", "adicionar_id", "funcoes", "vendedor", "comprador", "negociacao",
    "item", "info_mm", "confirmar", "confirmado", "carteira", "qr",
    "pix", "verificar", "pago", "disputa", "assumida", "wallet",
    "sacar", "saldo", "extrato", "reembolso", "sino", "megafone",
    "estrela", "bloqueio", "seguranca", "cancelar", "ajuda", "grafico",
    "saque", "suporte", "cifrao", "carrinho", "luvas", "alerta", "ambos"))
MOON_DIR = os.path.join(os.path.dirname(__file__), "assets", "moon")
# telas que já tinham ícone de comunicado, estatística ou cancelamento
MOON_ALIASES = {"an_megafone": "megafone", "an_megafone_on": "megafone", "an_grafico": "grafico",
                "ga_status": "grafico", "pp_cancelar": "cancelar"}
# sem equivalente na coleção: continuam com o desenho anterior
NAMES = tuple(f"premium_3d_{n}" for n in ("coroa", "pausa", "ligado", "desligado"))
EMOJIS = {}  # nome -> discord.PartialEmoji, preenchido em load()
DIR = os.path.join(os.path.dirname(__file__), "assets", "premium")
ICONS = ("ga_olho",)
ICON_DIR = os.path.join(os.path.dirname(__file__), "assets", "icones")
PANEL = tuple(f"an_{n}" for n in ("pincel", "comandos", "pasta", "envelope", "cursor"))
PANEL_DIR = os.path.join(os.path.dirname(__file__), "assets", "painel")
# ícones dos botões de edição das embeds dos planos
PLAN = tuple(f"pl_{n}" for n in ("titulo", "descricao", "banner", "botao"))
PLAN_DIR = os.path.join(os.path.dirname(__file__), "assets", "planos")
log = logging.getLogger("discord.premium")

def deal_icon(name):
    """Emoji das propostas, ou None se não carregou."""
    return EMOJIS.get(f"pp_{name}")

def deal_text(name):
    emoji = deal_icon(name)
    return f"{emoji} " if emoji else ""

def ui_icon(name):
    """Ícone do painel administrativo, ou None se não carregou."""
    return EMOJIS.get(f"an_{name}")

def ui_text(name):
    emoji = ui_icon(name)
    return f"{emoji} " if emoji else ""

def get(plan_name, name):
    """O emoji, se o plano for Premium; senão None."""
    return EMOJIS.get(f"premium_3d_{name}") if "premium" in plan_name.lower() else None

def text(plan_name, name):
    """Emoji seguido de espaço para títulos; vazio fora do Premium."""
    emoji = get(plan_name, name)
    return f"{emoji} " if emoji else ""

def icon(name):
    """Ícone da tela Gerenciar anúncios, ou None se não carregou."""
    return EMOJIS.get(f"ga_{name}")

def icon_text(name):
    emoji = icon(name)
    return f"{emoji} " if emoji else ""

def new_text(name):
    emoji = EMOJIS.get(f"ic_{name}")
    return f"{emoji} " if emoji else ""

def moon_text(name):
    emoji = EMOJIS.get(f"mm_{name}")
    return f"{emoji} " if emoji else ""

def resolve(value):
    """Nome de emoji do bot, "<:nome:id>" ou emoji comum -> emoji pronto para usar, ou None."""
    if not value:
        return None
    if value.startswith("<") or not value.isascii():
        return discord.PartialEmoji.from_str(value)
    return EMOJIS.get(value)

def title_text(key):
    """Emoji (com espaço) do título configurado em emojis_config.TITULOS."""
    emoji = resolve(emojis_config.TITULOS.get(key))
    return f"{emoji} " if emoji else ""

def button_emoji(key):
    return resolve(emojis_config.BOTOES.get(key))

async def load(client):
    try:
        have = {x.name: x for x in await client.fetch_application_emojis()}
    except Exception as ex:
        return log.warning("emojis do Premium indisponíveis: %s", ex)
    for folder, name in [(DIR, n) for n in NAMES] + [(ICON_DIR, n) for n in ICONS] + [(PANEL_DIR, n) for n in PANEL] + [(NEW_DIR, n) for n in NEW] + [(PLAN_DIR, n) for n in PLAN] + [(MOON_DIR, n) for n in MOON]:
        try:
            x = have.get(name)
            if x is None:
                with open(os.path.join(folder, f"{name}.png"), "rb") as f:
                    x = await client.create_application_emoji(name=name, image=f.read())
            EMOJIS[name] = discord.PartialEmoji(name=x.name, id=x.id)
        except Exception as ex:
            log.warning("emoji %s indisponível (arquivo %s): %s", name, os.path.join(folder, f"{name}.png"), ex)
    for old, new in ALIASES.items():
        if emoji := EMOJIS.get(f"ic_{new}"): EMOJIS[old] = emoji
    for old, new in MOON_ALIASES.items():
        if emoji := EMOJIS.get(f"mm_{new}"): EMOJIS[old] = emoji
    log.info("emojis carregados: %s", " ".join(map(str, EMOJIS.values())))
