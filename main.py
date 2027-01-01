# -*- coding: utf-8 -*-
"""Bot de intermediação - sistema inicial de tickets com Discord Components V2.
   Compatível com discord.py >= 2.6.0 e hospedagem Discloud.
   Checkpoint 0: configuração persistente + painel público + abertura/fechamento.
"""

import os
import asyncio
import sqlite3
import logging
import html
import io
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from urllib.parse import urlparse
from typing import Optional
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

import premium
from payments import ui as payments
from payments.money import parse_cents

if not hasattr(discord.ui, "LayoutView"):
    raise RuntimeError("Este bot usa Discord Components V2. É necessário discord.py 2.6.0 ou superior.")

# ============================================================
# CONFIGURAÇÃO PRINCIPAL
# ============================================================
# Token lido das variáveis de ambiente configuradas no painel da Discloud.
# DISCORD_TOKEN é o nome recomendado; BOT_TOKEN e TOKEN também são aceitos.
TOKEN = (
    os.getenv("DISCORD_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("TOKEN")
    or ""
).strip()

# O banco fica ao lado deste arquivo por padrão. Se a hospedagem oferecer
# um diretório persistente específico, ele pode ser informado em DATABASE_PATH.
DATABASE = os.getenv(
    "DATABASE_PATH",
    str(Path(__file__).resolve().parent / "intermediacao.db")
).strip()
if not DATABASE:
    DATABASE = str(Path(__file__).resolve().parent / "intermediacao.db")
PREFIX = "!"  # Reservado para futuros comandos prefixados.
ACCENT_COLOR = 0x9D00FF  # Roxo padrão da identidade visual.
GAP = discord.SeparatorSpacing.large

# Descrição padrão da central: um texto só, editável por inteiro no painel.
# Emojis do bot são escritos como :nome: e trocados pelo emoji na hora de montar a mensagem.
SECTION_LINES = (
    ":an_documento: **Termos:** Consulte os termos do serviço antes de solicitar um Middleman.\n"
    ":pp_conferir: **Regras:** Conheça as regras que valem durante toda a negociação.\n"
    ":pp_valor: **Taxas:** Veja quanto é cobrado pela intermediação."
)
DEFAULT_PANEL_DESCRIPTION = (
    "Negocie com mais segurança usando nosso serviço de Middleman. "
    "Nossa equipe acompanha a intermediação do início ao fim.\n\n" + SECTION_LINES
)
EMPTY_TEXT = {
    "main": DEFAULT_PANEL_DESCRIPTION,
    "terms": "Os termos do serviço ainda não foram configurados.",
    "rules": "As regras do serviço ainda não foram configuradas.",
    "fees": "As informações sobre as taxas ainda não foram configuradas.",
}
# Limite do Discord é 4000 por mensagem; a folga é para o cabeçalho do editor, que mostra a prévia junto.
MAX_PUBLIC_TEXT = 3500

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("intermediacao")

# ============================================================
# BANCO DE DADOS SQLITE
# ============================================================

def db_connect():
    database_path = Path(DATABASE).expanduser()
    database_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(database_path), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_database():
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id INTEGER PRIMARY KEY,
                panel_channel_id INTEGER,
                ticket_category_id INTEGER,
                log_channel_id INTEGER,
                public_log_channel_id INTEGER,
                staff_role_ids TEXT NOT NULL DEFAULT '',
                admin_role_ids TEXT NOT NULL DEFAULT '',
                ticket_limit INTEGER NOT NULL DEFAULT 1,
                middleman_inactivity_minutes INTEGER NOT NULL DEFAULT 5,
                panel_title TEXT NOT NULL DEFAULT 'Central de Intermediação',
                panel_description TEXT NOT NULL DEFAULT 'Precisa de ajuda? Abra uma solicitação pelo botão abaixo. Nossa equipe atenderá você assim que possível.',
                middleman_fee_type TEXT NOT NULL DEFAULT 'fixed',
                middleman_fee_value REAL NOT NULL DEFAULT 0,
                middleman_fee_rules TEXT NOT NULL DEFAULT '[]',
                middleman_panel_title TEXT NOT NULL DEFAULT 'Central de Middleman',
                middleman_panel_description TEXT NOT NULL DEFAULT 'Negocie com mais segurança usando nosso serviço de Middleman. Nossa equipe acompanha a intermediação do início ao fim.',
                middleman_panel_banner_url TEXT NOT NULL DEFAULT '',
                middleman_panel_thumbnail_url TEXT NOT NULL DEFAULT '',
                middleman_panel_message_id INTEGER,
                middleman_terms TEXT NOT NULL DEFAULT '', 
                middleman_rules TEXT NOT NULL DEFAULT '',
                middleman_fees_title TEXT NOT NULL DEFAULT 'Taxas do Middleman',
                middleman_fees_description TEXT NOT NULL DEFAULT '',
                middleman_terms_title TEXT NOT NULL DEFAULT 'Termos do Middleman',
                middleman_terms_banner_url TEXT NOT NULL DEFAULT '',
                middleman_terms_thumbnail_url TEXT NOT NULL DEFAULT '',
                middleman_rules_title TEXT NOT NULL DEFAULT 'Regras do Middleman',
                middleman_rules_banner_url TEXT NOT NULL DEFAULT '',
                middleman_rules_thumbnail_url TEXT NOT NULL DEFAULT '',
                middleman_fees_banner_url TEXT NOT NULL DEFAULT '',
                middleman_fees_thumbnail_url TEXT NOT NULL DEFAULT '',
                updated_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS open_tickets (
                channel_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                ticket_code TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ticket_sequence (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                value INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("INSERT OR IGNORE INTO ticket_sequence (id, value) VALUES (1, 0)")
        # Histórico de tickets encerrados, usado pela Análise.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ticket_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                ticket_code TEXT,
                opened_by INTEGER NOT NULL,
                closed_by INTEGER,
                confirmed INTEGER NOT NULL DEFAULT 0,
                amount TEXT,
                closed_at TEXT NOT NULL
            )
        """)
        # Migração segura para bancos criados por versões anteriores.
        config_columns = [row[1] for row in conn.execute("PRAGMA table_info(guild_config)").fetchall()]
        if "public_log_channel_id" not in config_columns:
            conn.execute("ALTER TABLE guild_config ADD COLUMN public_log_channel_id INTEGER")
        migrations = {
            "middleman_inactivity_minutes": "INTEGER NOT NULL DEFAULT 5",
            "middleman_fee_type": "TEXT NOT NULL DEFAULT 'fixed'",
            "middleman_fee_value": "REAL NOT NULL DEFAULT 0",
            "middleman_fee_rules": "TEXT NOT NULL DEFAULT '[]'",
            "middleman_panel_title": "TEXT NOT NULL DEFAULT 'Central de Middleman'",
            "middleman_panel_description": "TEXT NOT NULL DEFAULT 'Negocie com mais segurança usando nosso serviço de Middleman. Nossa equipe acompanha a intermediação do início ao fim.'",
            "middleman_panel_banner_url": "TEXT NOT NULL DEFAULT ''",
            "middleman_panel_thumbnail_url": "TEXT NOT NULL DEFAULT ''",
            "middleman_panel_message_id": "INTEGER",
            "middleman_terms": "TEXT NOT NULL DEFAULT ''",
            "middleman_rules": "TEXT NOT NULL DEFAULT ''",
            "middleman_fees_title": "TEXT NOT NULL DEFAULT 'Taxas do Middleman'",
            "middleman_fees_description": "TEXT NOT NULL DEFAULT ''",
            "middleman_terms_title": "TEXT NOT NULL DEFAULT 'Termos do Middleman'",
            "middleman_terms_banner_url": "TEXT NOT NULL DEFAULT ''",
            "middleman_terms_thumbnail_url": "TEXT NOT NULL DEFAULT ''",
            "middleman_rules_title": "TEXT NOT NULL DEFAULT 'Regras do Middleman'",
            "middleman_rules_banner_url": "TEXT NOT NULL DEFAULT ''",
            "middleman_rules_thumbnail_url": "TEXT NOT NULL DEFAULT ''",
            "middleman_fees_banner_url": "TEXT NOT NULL DEFAULT ''",
            "middleman_fees_thumbnail_url": "TEXT NOT NULL DEFAULT ''"
        }
        for column, definition in migrations.items():
            if column not in config_columns:
                conn.execute(f"ALTER TABLE guild_config ADD COLUMN {column} {definition}")
        conn.execute("UPDATE guild_config SET middleman_terms = '' WHERE middleman_terms = ?", (
            "Ao solicitar um Middleman, os participantes concordam em seguir as orientações da equipe e fornecer informações verdadeiras sobre a negociação.",
        ))
        conn.execute("UPDATE guild_config SET middleman_rules = '' WHERE middleman_rules = ?", (
            "Nunca conclua a negociação fora do atendimento. Confira os participantes, o item e o valor antes de confirmar. A equipe não se responsabiliza por acordos feitos fora do processo de intermediação.",
        ))
        if conn.execute("PRAGMA user_version").fetchone()[0] < 1:
            conn.execute(
                "UPDATE guild_config SET middleman_panel_description = "
                "TRIM(middleman_panel_description) || char(10) || char(10) || ?", (SECTION_LINES,))
            conn.execute("PRAGMA user_version = 1")
        columns = [row[1] for row in conn.execute("PRAGMA table_info(open_tickets)").fetchall()]
        if "ticket_code" not in columns:
            conn.execute("ALTER TABLE open_tickets ADD COLUMN ticket_code TEXT")


def ensure_config(guild_id: int):
    with db_connect() as conn:
        conn.execute("INSERT OR IGNORE INTO guild_config (guild_id, middleman_panel_description) VALUES (?, ?)",
                     (guild_id, DEFAULT_PANEL_DESCRIPTION))


def get_config(guild_id: int):
    ensure_config(guild_id)
    with db_connect() as conn:
        return conn.execute("SELECT * FROM guild_config WHERE guild_id = ?", (guild_id,)).fetchone()


def update_config(guild_id: int, field: str, value):
    allowed = {
        "panel_channel_id", "ticket_category_id", "log_channel_id", "public_log_channel_id",
        "staff_role_ids", "admin_role_ids", "ticket_limit", "middleman_inactivity_minutes",
        "panel_title", "panel_description", "middleman_fee_type", "middleman_fee_value", "middleman_fee_rules",
        "middleman_panel_title", "middleman_panel_description", "middleman_panel_banner_url",
        "middleman_panel_thumbnail_url", "middleman_panel_message_id", "middleman_terms", "middleman_rules",
        "middleman_fees_title", "middleman_fees_description",
        "middleman_terms_title", "middleman_terms_banner_url", "middleman_terms_thumbnail_url",
        "middleman_rules_title", "middleman_rules_banner_url", "middleman_rules_thumbnail_url",
        "middleman_fees_banner_url", "middleman_fees_thumbnail_url"
    }
    if field not in allowed:
        raise ValueError("Campo de configuração não permitido.")
    ensure_config(guild_id)
    with db_connect() as conn:
        conn.execute(
            f"UPDATE guild_config SET {field} = ?, updated_at = ? WHERE guild_id = ?",
            (value, datetime.now(timezone.utc).isoformat(), guild_id)
        )


def role_ids_to_list(value: Optional[str]):
    if not value:
        return []
    result = []
    for item in value.split(","):
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            continue
    return result


def count_user_tickets(guild_id: int, user_id: int) -> int:
    with db_connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM open_tickets WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id)
        ).fetchone()[0]


def generate_ticket_code() -> str:
    """Gera um identificador sequencial único e persistente para cada atendimento."""
    with db_connect() as conn:
        conn.execute("UPDATE ticket_sequence SET value = value + 1 WHERE id = 1")
        number = conn.execute("SELECT value FROM ticket_sequence WHERE id = 1").fetchone()[0]
    return f"MM-{number:06d}"


def save_ticket(channel_id: int, guild_id: int, user_id: int, ticket_code: str):
    with db_connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO open_tickets "
            "(channel_id, guild_id, user_id, created_at, ticket_code) VALUES (?, ?, ?, ?, ?)",
            (channel_id, guild_id, user_id, datetime.now(timezone.utc).isoformat(), ticket_code)
        )


def remove_ticket(channel_id: int):
    with db_connect() as conn:
        conn.execute("DELETE FROM open_tickets WHERE channel_id = ?", (channel_id,))


def get_ticket(channel_id: int):
    with db_connect() as conn:
        return conn.execute("SELECT * FROM open_tickets WHERE channel_id = ?", (channel_id,)).fetchone()

def parse_history_amount(value):
    """Converte o valor digitado na negociação em número, ou None se não for um valor."""
    match = re.fullmatch(r"R\$\s*(\d[\d.]*,\d{2})", format_brl_display(value))
    return parse_money_decimal(match.group(1)) if match else None


def record_ticket_history(guild_id: int, record, data, closed_by=None):
    """Guarda o resultado do ticket. closed_by só é informado quando foi um middleman."""
    try:
        data = data or {}
        confirmed = data.get("stage") == "confirmed"
        amount = parse_history_amount(data.get("amount")) if confirmed else None
        with db_connect() as conn:
            conn.execute(
                "INSERT INTO ticket_history (guild_id, ticket_code, opened_by, closed_by, confirmed, amount, closed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (guild_id, record["ticket_code"], record["user_id"], closed_by, int(confirmed),
                 str(amount) if amount is not None else None, datetime.now(timezone.utc).isoformat())
            )
    except Exception:
        # A estatística nunca pode impedir o fechamento do ticket.
        log.exception("Não foi possível registrar o ticket no histórico.")


BRASILIA = timezone(timedelta(hours=-3))


def ticket_statistics(guild_id: int):
    with db_connect() as conn:
        opened = conn.execute("SELECT COUNT(*) FROM open_tickets WHERE guild_id = ?", (guild_id,)).fetchone()[0]
        rows = conn.execute("SELECT * FROM ticket_history WHERE guild_id = ?", (guild_id,)).fetchall()
    now = datetime.now(timezone.utc)
    today = now.astimezone(BRASILIA).replace(hour=0, minute=0, second=0, microsecond=0)

    def summary(since=None):
        selected = [r for r in rows if since is None or datetime.fromisoformat(r["closed_at"]) >= since]
        return {
            "closed": len(selected),
            "done": sum(r["confirmed"] for r in selected),
            "value": sum((Decimal(r["amount"]) for r in selected if r["amount"]), Decimal("0")),
        }

    middlemen = {}
    for row in rows:
        if row["closed_by"]:
            middlemen[row["closed_by"]] = middlemen.get(row["closed_by"], 0) + 1
    return {
        "open": opened,
        "all": summary(),
        "today": summary(today),
        "week": summary(now - timedelta(days=7)),
        "month": summary(now - timedelta(days=30)),
        "middlemen": sorted(middlemen.items(), key=lambda item: -item[1])[:5],
    }


# ============================================================
# BOT E PERMISSÕES
# ============================================================
intents = discord.Intents.default()
intents.guilds = True
intents.message_content = True  # Ative também Message Content Intent no Developer Portal.

bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)


async def load_emojis():
    """Envia os emojis de assets/ para o aplicativo (só os que faltam) antes de montar as telas."""
    await premium.load(bot)
    init_database()
    await payments.setup(bot, {
        "get_config": get_config, "get_ticket": get_ticket, "is_admin_member": is_admin_member,
        "role_ids_to_list": role_ids_to_list, "calculate_middleman_fee": calculate_middleman_fee,
    }, DATABASE)


bot.setup_hook = load_emojis


def is_admin_member(member: discord.Member, config) -> bool:
    if member.guild_permissions.administrator:
        return True
    allowed = role_ids_to_list(config["admin_role_ids"])
    return any(role.id in allowed for role in member.roles)


def is_staff_member(member: discord.Member, config) -> bool:
    if member.guild_permissions.administrator or is_admin_member(member, config):
        return True
    allowed = role_ids_to_list(config["staff_role_ids"])
    return any(role.id in allowed for role in member.roles)


def config_summary(guild: discord.Guild, config) -> str:
    panel = guild.get_channel(config["panel_channel_id"]) if config["panel_channel_id"] else None
    category = guild.get_channel(config["ticket_category_id"]) if config["ticket_category_id"] else None
    logs = guild.get_channel(config["log_channel_id"]) if config["log_channel_id"] else None
    public_logs = guild.get_channel(config["public_log_channel_id"]) if config["public_log_channel_id"] else None
    staff = [guild.get_role(rid) for rid in role_ids_to_list(config["staff_role_ids"])]
    admins = [guild.get_role(rid) for rid in role_ids_to_list(config["admin_role_ids"])]
    staff = [r.mention for r in staff if r]
    admins = [r.mention for r in admins if r]
    return (
        f"• **Canal Do Painel:** {panel.mention if panel else 'Não configurado'}\n"
        f"• **Categoria Dos Atendimentos:** {category.name if isinstance(category, discord.CategoryChannel) else 'Não configurada'}\n"
        f"• **Logs Privadas:** {logs.mention if logs else 'Não configurado'}\n"
        f"• **Logs Públicas:** {public_logs.mention if public_logs else 'Não configurado'}\n"
        f"• **Equipe De Atendimento:** {', '.join(staff) if staff else 'Nenhum cargo definido'}\n"
        f"• **Administradores:** {', '.join(admins) if admins else 'Somente administradores do servidor'}\n"
        f"• **Limite Por Pessoa:** {config['ticket_limit']} atendimento(s) aberto(s)"
    )


# ============================================================
# VIEWS COMPONENTS V2
# ============================================================
def emoji(name):
    """Emoji pelo nome usado nas telas, ou None se não carregou."""
    return premium.EMOJIS.get(name)


def em(name):
    """Emoji seguido de espaço, para títulos e linhas."""
    found = emoji(name)
    return f"{found} " if found else ""


def with_emojis(text):
    """Troca :nome: pelo emoji do bot; emojis já no formato <:nome:id> ficam como estão."""
    def replace(match):
        found = emoji(match.group(1)) if match.group(1) else None
        return str(found) if found else match.group(0)
    return re.sub(r"<a?:\w+:\d+>|:(\w+):", replace, text or "")


def md(text):
    return discord.ui.TextDisplay(text)


def sep():
    return discord.ui.Separator(spacing=GAP)


def box(*items, colour=ACCENT_COLOR):
    return discord.ui.Container(*items, accent_colour=discord.Colour(colour))


def layout(*items, timeout=None, mention=None, colour=ACCENT_COLOR):
    view = discord.ui.LayoutView(timeout=timeout)
    if mention:  # mensagem V2 não aceita texto solto: a menção vai dentro da view
        view.add_item(md(mention))
    view.add_item(box(*items, colour=colour))
    return view


class CloseTicketButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Finalizar Atendimento", style=discord.ButtonStyle.secondary,
                         custom_id="intermediacao:close_ticket", emoji=emoji("pp_confirmar"))

    async def callback(self, interaction: discord.Interaction):
        await close_ticket(interaction)


class PublicTicketPanel(discord.ui.LayoutView):
    """Primeira mensagem pública: informações do serviço e consulta de taxas."""
    def __init__(self, guild_id=None, draft=None):
        super().__init__(timeout=None)
        cfg = get_config(guild_id) if guild_id else None
        if draft:
            title, description, banner_url, thumbnail_url = draft
        else:
            title = cfg["middleman_panel_title"] if cfg else "Central de Middleman"
            description = cfg["middleman_panel_description"] if cfg else DEFAULT_PANEL_DESCRIPTION
            banner_url = (cfg["middleman_panel_banner_url"] or "").strip() if cfg else ""
            thumbnail_url = (cfg["middleman_panel_thumbnail_url"] or "").strip() if cfg else ""
        description = with_emojis((description or "").strip() or EMPTY_TEXT["main"])
        items = []
        if banner_url:
            items.append(discord.ui.MediaGallery(
                discord.MediaGalleryItem(media=banner_url, description="Banner do painel Middleman")
            ))
        items.append(md(f"## {with_emojis(title) or 'Central de Middleman'}"))
        items.append(discord.ui.Separator())
        if thumbnail_url:
            items.append(discord.ui.Section(
                md(description),
                accessory=discord.ui.Thumbnail(thumbnail_url, description="Imagem de perfil do Middleman")
            ))
        else:
            items.append(md(description))
        items += [
            discord.ui.Separator(),
            discord.ui.ActionRow(
                PublicInfoButton("Termos", "middleman:terms"),
                PublicInfoButton("Regras", "middleman:rules"),
                PublicInfoButton("Taxas", "middleman:fees")
            )
        ]
        self.add_item(box(*items))


async def refresh_middleman_public_panel(guild: discord.Guild):
    """Atualiza a mensagem pública já publicada, sem exigir novo comando."""
    cfg = get_config(guild.id)
    message_id = cfg["middleman_panel_message_id"]
    channel_id = cfg["panel_channel_id"]
    if not message_id or not channel_id:
        return
    channel = guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.warning("Não foi possível localizar o canal do painel Middleman para atualizar a mensagem.")
            return
    if not isinstance(channel, discord.TextChannel):
        return
    try:
        message = await channel.fetch_message(message_id)
        await message.edit(view=PublicTicketPanel(guild.id))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        log.exception("Não foi possível atualizar a mensagem pública do painel Middleman.")


class MiddlemanRequestSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="Middleman Pix", value="pix", description="Abrir atendimento"),
            discord.SelectOption(label="Middleman Trade (indisponível)", value="trade", description="Em breve")
        ]
        super().__init__(placeholder="Selecione o tipo de Middleman", min_values=1, max_values=1,
                         options=options, custom_id="intermediacao:request_type")

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "trade":
            return await interaction.response.send_message("O Middleman Trade ainda está indisponível. No momento, trabalhamos apenas com Middleman Pix.", ephemeral=True)
        await create_ticket(interaction)


class MiddlemanRequestPanel(discord.ui.LayoutView):
    """Segunda mensagem pública, com a escolha do tipo de atendimento."""
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(box(
            md("## Solicitar Middleman"),
            md("Escolha a modalidade para abrir um atendimento com a equipe."),
            discord.ui.Separator(),
            discord.ui.ActionRow(MiddlemanRequestSelect())
        ))


def middleman_info_view(title: str, content: str, banner_url: str = "", thumbnail_url: str = ""):
    """Cria a visualização V2 de termos, regras ou taxas com imagens próprias."""
    items = []
    if banner_url:
        items.append(discord.ui.MediaGallery(
            discord.MediaGalleryItem(media=banner_url, description=f"Banner - {title}"[:1024])
        ))
    items.append(md(f"## {with_emojis(title)}"))
    items.append(discord.ui.Separator())
    if thumbnail_url:
        items.append(discord.ui.Section(
            md(with_emojis(content)),
            accessory=discord.ui.Thumbnail(thumbnail_url, description=f"Imagem - {title}"[:1024])
        ))
    else:
        items.append(md(with_emojis(content)))
    return layout(*items, timeout=180)


class PublicInfoButton(discord.ui.Button):
    def __init__(self, label, custom_id):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, custom_id=custom_id)

    async def callback(self, interaction: discord.Interaction):
        section = self.custom_id.rsplit(":", 1)[-1]
        cfg = get_config(interaction.guild.id)
        await interaction.response.send_message(view=section_view(section, cfg), ephemeral=True)


def section_view(section, cfg, draft=None):
    """Mensagem de Termos, Regras ou Taxas; a prévia do painel usa a mesma montagem."""
    title, content, banner, thumbnail = draft or [cfg[field] or "" for field in PANEL_SECTIONS[section][:4]]
    title = title.strip() or f"{PANEL_SECTIONS[section][4]} do Middleman"
    content = content.strip() or EMPTY_TEXT[section]
    return middleman_info_view(title, content, banner.strip(), thumbnail.strip())


class TicketControlView(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(box(
            md(f"## {em('pp_ticket')}Atendimento Aberto\nDescreva sua solicitação."),
            discord.ui.ActionRow(CloseTicketButton())
        ))


# ============================================================
# PAINEL ADMINISTRATIVO CENTRAL
# ============================================================
# Uma única mensagem privada: cada ação redesenha o painel com os valores salvos.

PANEL_SECTIONS = {
    "main": ("middleman_panel_title", "middleman_panel_description", "middleman_panel_banner_url", "middleman_panel_thumbnail_url", "Painel público"),
    "terms": ("middleman_terms_title", "middleman_terms", "middleman_terms_banner_url", "middleman_terms_thumbnail_url", "Termos"),
    "rules": ("middleman_rules_title", "middleman_rules", "middleman_rules_banner_url", "middleman_rules_thumbnail_url", "Regras"),
    "fees": ("middleman_fees_title", "middleman_fees_description", "middleman_fees_banner_url", "middleman_fees_thumbnail_url", "Taxas")
}

PANEL_PAGES = {
    "ticket": "Ticket",
    "look": "Personalização",
    "stats": "Análises",
    "settings": "Configurações"
}
PAGE_ICONS = {"ticket": "an_ingresso", "look": "an_pincel", "stats": "an_grafico", "settings": "an_engrenagem"}

# Subpágina -> (título, página anterior)
# Subpágina -> (título, página anterior, emoji)
PANEL_SUBPAGES = {
    "category": ("Categoria Do Ticket", "ticket", "an_pasta"),
    "staff": ("Cargos De Atendimento", "ticket", "an_usuario"),
    "logs": ("Logs Dos Tickets", "ticket", "an_canal"),
    "admins": ("Cargos Administradores", "settings", "an_comandos"),
    "fees": ("Valores E Taxas", "settings", "pp_valor"),
    "publish": ("Publicação", "settings", "an_megafone"),
    "editor": ("Editar Mensagem", "look", "an_pincel")
}
SECTION_ABOUT = {
    "main": "Primeira mensagem do canal, com os botões de Termos, Regras e Taxas.",
    "terms": "Mensagem exibida pelo botão **Termos**.",
    "rules": "Mensagem exibida pelo botão **Regras**.",
    "fees": "Mensagem exibida pelo botão **Taxas**."
}


def configured_channel(guild, channel_id):
    return guild.get_channel(channel_id) if channel_id else None


def configured_roles(guild, value):
    return [role for role in (guild.get_role(rid) for rid in role_ids_to_list(value)) if role]


async def deny_if_not_admin(interaction: discord.Interaction) -> bool:
    """Revalida a permissão em toda ação do painel. Retorna True quando bloqueou."""
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("Este painel só funciona dentro de um servidor.", ephemeral=True)
        return True
    if not is_admin_member(interaction.user, get_config(interaction.guild.id)):
        await interaction.response.send_message("Você não tem permissão para administrar este sistema.", ephemeral=True)
        return True
    return False


class PanelButton(discord.ui.Button):
    def __init__(self, label, handler, icon=None, style=discord.ButtonStyle.secondary):
        super().__init__(label=label, style=style, emoji=emoji(icon) if icon else None)
        self.handler = handler

    async def callback(self, interaction: discord.Interaction):
        await self.handler(interaction)


class AdminPanel(discord.ui.LayoutView):
    def __init__(self, guild: discord.Guild, page="home", section="main", notice=None, draft=None, saved=False):
        super().__init__(timeout=900)
        self.guild = guild
        self.page = page
        self.section = section
        self.draft = draft  # [título, texto, banner, miniatura] ainda não salvos no editor
        self.saved = saved
        cfg = get_config(guild.id)

        if page == "home":
            self.add_item(box(*self.build_home(cfg), *([md(f"-# {notice}")] if notice else [])))
            return
        if page == "editor":
            self.build_editor(cfg, notice)
            return
        title, parent, icon = PANEL_SUBPAGES.get(page) or (PANEL_PAGES[page], "home", PAGE_ICONS[page])
        items = getattr(self, f"build_{page}")(cfg)
        if notice:
            items.append(md(f"-# {notice}"))
        self.add_item(box(md(f"## {em(icon)}{title}"), *items))
        self.add_item(discord.ui.ActionRow(PanelButton("Voltar", self.go(parent), "an_voltar")))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return not await deny_if_not_admin(interaction)

    async def show(self, interaction, page=None, section=None, notice=None, draft=None, saved=False):
        await interaction.response.edit_message(
            view=AdminPanel(interaction.guild, page or self.page, section or self.section, notice, draft, saved)
        )
        self.stop()

    def go(self, page, section=None):
        async def handler(interaction):
            await self.show(interaction, page, section)
        return handler

    # ---------- Páginas ----------
    def nav(self, key, label=None):
        title, _, icon = PANEL_SUBPAGES[key]
        return PanelButton(label or title, self.go(key), icon)

    def build_home(self, cfg):
        guild = self.guild
        missing = [name for name, ok in (
            ("categoria", configured_channel(guild, cfg["ticket_category_id"])),
            ("equipe", configured_roles(guild, cfg["staff_role_ids"])),
            ("log privada", configured_channel(guild, cfg["log_channel_id"])),
            ("canal do painel", configured_channel(guild, cfg["panel_channel_id"])),
            ("taxas", get_middleman_fee_rules(guild.id)),
        ) if not ok]
        buttons = [PanelButton(name, self.go(key), PAGE_ICONS[key]) for key, name in PANEL_PAGES.items()]
        if payments.enabled(guild.id):
            buttons.append(PanelButton("Financeiro", payments.open_finance, "pp_valor"))
        return [
            md("## Middleman Automatic"),
            md("> Gerencie os tickets, a personalização, as análises e as configurações do Middleman:"),
            sep(),
            md(f"**Pendências:** {', '.join(missing)}" if missing else "**Situação:** Tudo configurado"),
            sep(),
            discord.ui.ActionRow(*buttons),
        ]

    def build_ticket(self, cfg):
        category = configured_channel(self.guild, cfg["ticket_category_id"])
        staff = configured_roles(self.guild, cfg["staff_role_ids"])
        private = configured_channel(self.guild, cfg["log_channel_id"])
        public = configured_channel(self.guild, cfg["public_log_channel_id"])

        async def limit(interaction):
            await interaction.response.send_modal(TicketLimitModal(self))

        async def inactivity(interaction):
            await interaction.response.send_modal(MiddlemanInactivityModal(self))

        return [
            md("> Configure o sistema de atendimento e gerencie as permissões da equipe:"),
            discord.ui.Separator(),
            md(f"**Categoria Atual:**\n{category.name if category else 'Nenhuma'}"),
            sep(),
            md(f"**Cargos Responsáveis Pelo Atendimento:**\n{' '.join(r.mention for r in staff) or 'Nenhum'}"),
            sep(),
            md(f"**Canais De Logs:**\n• **Privado:** {private.mention if private else 'Não definido'}\n"
               f"• **Público:** {public.mention if public else 'Não definido'}"),
            sep(),
            md(f"**Limite De Tickets Por Pessoa:** {cfg['ticket_limit']}\n"
               f"**Fechamento Por Inatividade:** {cfg['middleman_inactivity_minutes']} min"),
            sep(),
            discord.ui.ActionRow(self.nav("category"), self.nav("staff"), PanelButton("Limite De Tickets", limit, "an_limite")),
            discord.ui.ActionRow(self.nav("logs"), PanelButton("Inatividade", inactivity, "ic_relogio")),
        ]

    def build_settings(self, cfg):
        admins = configured_roles(self.guild, cfg["admin_role_ids"])
        channel = configured_channel(self.guild, cfg["panel_channel_id"])
        return [
            md("> Gerencie os administradores, as taxas e a publicação dos painéis:"),
            discord.ui.Separator(),
            md(f"### {em('an_usuario')}Administradores\n> Cargos com acesso ao painel e aos tickets:\n\n"
               f"{' '.join(r.mention for r in admins) or 'Somente os administradores do servidor'}"),
            sep(),
            md(f"### {em('pp_valor')}Taxas\n> Cobrança aplicada conforme o valor da negociação:\n\n"
               f"• **Faixas Cadastradas:** {len(get_middleman_fee_rules(self.guild.id))}"),
            sep(),
            md(f"### {em('an_canal')}Canal Do Painel\n> Canal onde os membros solicitam um Middleman:\n\n"
               f"{channel.mention if channel else 'Não definido'}"),
            sep(),
            discord.ui.ActionRow(self.nav("admins"), self.nav("fees"), self.nav("publish")),
        ]

    def build_stats(self, cfg):
        stats = ticket_statistics(self.guild.id)

        async def refresh(interaction):
            await self.show(interaction)

        total = stats["all"]
        items = [
            md("> Acompanhe o desempenho dos atendimentos em cada período:"),
            discord.ui.Separator(),
            md("### Visão Geral\n"
               f"• **Total De Tickets:** {stats['open'] + total['closed']}\n"
               f"• **Abertos Agora:** {stats['open']}\n"
               f"• **Encerrados:** {total['closed']}\n"
               f"• **Atendimentos Realizados:** {total['done']}\n"
               f"• **Valor Movimentado:** R$ {money_text(total['value'])}"),
        ]
        for label, key in (("Hoje", "today"), ("Últimos 7 Dias", "week"), ("Últimos 30 Dias", "month")):
            data = stats[key]
            items += [discord.ui.Separator(), md(
                f"### {em('ic_calendario')}{label}\n• **Encerrados:** {data['closed']}\n"
                f"• **Atendimentos:** {data['done']}\n• **Valor:** R$ {money_text(data['value'])}")]
        ranking = "\n".join(f"• <@{uid}>: {count}" for uid, count in stats["middlemen"]) or "• Sem dados"
        items += [
            discord.ui.Separator(),
            md(f"### {em('an_usuario')}Tickets Finalizados Por Middleman\n{ranking}"),
            discord.ui.Separator(visible=False),
            md("> Atendimento realizado é o confirmado pelos dois participantes:"),
            discord.ui.ActionRow(PanelButton("Atualizar", refresh, "an_grafico")),
        ]
        return items

    def channel_picker(self, field, placeholder, channel_type, success):
        current = configured_channel(self.guild, get_config(self.guild.id)[field])
        defaults = [discord.SelectDefaultValue(id=current.id, type=discord.SelectDefaultValueType.channel)] if current else []
        select = discord.ui.ChannelSelect(
            placeholder=placeholder, channel_types=[channel_type],
            min_values=1, max_values=1, default_values=defaults
        )

        async def selected(interaction):
            channel = interaction.guild.get_channel(select.values[0].id)
            if channel is None:
                try:
                    channel = await interaction.guild.fetch_channel(select.values[0].id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    channel = None
            if channel is None or channel.type != channel_type:
                return await self.show(interaction, notice="Seleção inválida. Tente outra opção.")
            update_config(interaction.guild.id, field, channel.id)
            await self.show(interaction, notice=f"{success} salvo.")

        select.callback = selected
        return discord.ui.ActionRow(select)

    def role_picker(self, field, placeholder, success):
        roles = configured_roles(self.guild, get_config(self.guild.id)[field])[:10]
        select = discord.ui.RoleSelect(
            placeholder=placeholder, min_values=0, max_values=10,
            default_values=[discord.SelectDefaultValue(id=r.id, type=discord.SelectDefaultValueType.role) for r in roles]
        )

        async def selected(interaction):
            update_config(interaction.guild.id, field, ",".join(str(role.id) for role in select.values))
            await self.show(interaction, notice=f"{success} salvos.")

        select.callback = selected
        return discord.ui.ActionRow(select)

    def build_category(self, cfg):
        category = configured_channel(self.guild, cfg["ticket_category_id"])
        return [
            md("> Selecione a categoria na qual os tickets de atendimento serão criados:\n\n"
               f"**Categoria Atual:** {category.name if category else 'Nenhuma'}"),
            discord.ui.Separator(),
            self.channel_picker("ticket_category_id", "Selecione a categoria", discord.ChannelType.category, "Categoria"),
        ]

    def role_list(self, value):
        return "\n".join(f"• {r.mention}" for r in configured_roles(self.guild, value))

    def build_staff(self, cfg):
        return [
            md("> Os cargos selecionados poderão visualizar e finalizar os tickets abertos a partir de agora:\n\n"
               "> A nova seleção substituirá a lista atual:\n\n"
               f"**Cargos Atuais:**\n{self.role_list(cfg['staff_role_ids']) or 'Nenhum cargo de atendimento.'}"),
            discord.ui.Separator(),
            self.role_picker("staff_role_ids", "Selecione os cargos", "Cargos de atendimento"),
        ]

    def build_admins(self, cfg):
        return [
            md("> Os cargos selecionados poderão acessar o painel e todos os tickets:\n\n"
               "> A nova seleção substituirá a lista atual:\n\n"
               f"**Cargos Atuais:**\n{self.role_list(cfg['admin_role_ids']) or 'Nenhum cargo administrador.'}"),
            discord.ui.Separator(),
            self.role_picker("admin_role_ids", "Selecione os cargos", "Cargos administradores"),
        ]

    def build_logs(self, cfg):
        private = configured_channel(self.guild, cfg["log_channel_id"])
        public = configured_channel(self.guild, cfg["public_log_channel_id"])
        return [
            md("> Selecione os canais que recebem os registros dos atendimentos:"),
            discord.ui.Separator(),
            md(f"### {em('an_canal')}Log Privada\n> Necessária para finalizar tickets e arquivar o histórico:\n\n"
               f"**Canal Atual:** {private.mention if private else 'Nenhum'}"),
            self.channel_picker("log_channel_id", "Selecione a log privada", discord.ChannelType.text, "Log privada"),
            sep(),
            md(f"### {em('an_megafone')}Log Pública\n> Registro das negociações concluídas:\n\n"
               f"**Canal Atual:** {public.mention if public else 'Nenhum'}"),
            self.channel_picker("public_log_channel_id", "Selecione a log pública", discord.ChannelType.text, "Log pública"),
        ]

    def build_fees(self, cfg):
        rules = get_middleman_fee_rules(self.guild.id)
        lines = []
        for rule in rules[:20]:
            fee = f"R$ {money_text(rule['value'])}" if rule["type"] == "fixed" else f"{rule['value']}%"
            lines.append(f"• **R$ {money_text(rule['min'])} a R$ {money_text(rule['max'])}:** {fee}")
        if len(rules) > 20:
            lines.append(f"-# e mais {len(rules) - 20} faixa(s)")

        def add(kind):
            async def handler(interaction):
                await interaction.response.send_modal(MiddlemanFeeRangeModal(kind, self))
            return handler

        async def clear(interaction):
            await self.show(interaction, "fees", "confirm_clear")

        async def confirm(interaction):
            update_config(interaction.guild.id, "middleman_fee_rules", "[]")
            update_config(interaction.guild.id, "middleman_fee_value", 0)
            await self.show(interaction, "fees", "main", "Faixas removidas.")

        async def cancel(interaction):
            await self.show(interaction, "fees", "main")

        if self.section == "confirm_clear":
            actions = [PanelButton("Apagar Todas", confirm, "an_confirmar"),
                       PanelButton("Cancelar", cancel, "pp_cancelar", discord.ButtonStyle.danger)]
        else:
            actions = [
                PanelButton("Taxa Fixa", add("fixed"), "pp_valor"),
                PanelButton("Taxa Percentual", add("percent"), "an_etiqueta"),
                PanelButton("Limpar Faixas", clear, "an_lixeira"),
            ]
        return [
            md("> Configure a cobrança conforme o valor da negociação:"),
            discord.ui.Separator(),
            md("\n".join(lines) or "> Nenhuma faixa foi cadastrada até o momento:"),
            sep(),
            discord.ui.ActionRow(*actions),
        ]

    def build_look(self, cfg):
        items = [md("> Personalize as mensagens públicas do sistema de Middleman:")]

        def category(title, icon, description):
            items.extend([sep(), md(f"### {em(icon)}{title}\n> {description}")])

        def entry(title, description, key):
            items.append(discord.ui.Section(
                md(f"**{title}**\n> {description}"),
                accessory=PanelButton("Configurar", self.go("editor", key), "an_engrenagem")))

        category("Painel Público", "an_megafone", "Configure a mensagem publicada no canal do painel:")
        entry("Painel Do Middleman", "Título, descrição e imagens da primeira mensagem:", "main")
        category("Informações", "an_documento", "Configure o que cada botão do painel público mostra:")
        entry("Termos", "Mensagem de termos do serviço:", "terms")
        entry("Regras", "Mensagem de regras da negociação:", "rules")
        entry("Taxas", "Mensagem explicativa sobre as taxas:", "fees")
        return items

    def build_editor(self, cfg, notice=None):
        section = self.section if self.section in PANEL_SECTIONS else "main"
        fields = PANEL_SECTIONS[section][:4]
        label = PANEL_SECTIONS[section][4]
        stored = [cfg[field] or "" for field in fields]
        draft = list(self.draft or stored)
        changed = draft != stored
        status = ("> Existem alterações pendentes, clique em **Salvar** para aplicá-las:" if changed else
                  "> As alterações foram salvas com sucesso, confira o resultado abaixo:" if self.saved else
                  "> Confira abaixo a prévia atual da mensagem:")
        head = f"## {em('an_pincel')}{label}\n> {SECTION_ABOUT[section]}\n\n{status}"
        if notice:
            head += f"\n\n-# {notice}"
        self.add_item(box(md(head)))

        if section == "main":
            preview = PublicTicketPanel(self.guild.id, draft)
        else:
            preview = section_view(section, cfg, draft)
        for item in preview.walk_children():
            if isinstance(item, discord.ui.Button):
                item.disabled = True  # prévia: os botões não agem
        for item in list(preview.children):
            self.add_item(item)
        preview.stop()

        async def emoji_list(interaction):
            names = [name for name in premium.EMOJIS if name.startswith("ic_")]
            lines = "\n".join(f"{emoji(name)} `:{name}:`" for name in names) or "Nenhum emoji carregado."
            await interaction.response.send_message(
                f"Escreva o código no título ou na descrição para usar o emoji:\n{lines}"[:2000], ephemeral=True)

        def field(label, index, icon):
            async def handler(interaction):
                await interaction.response.send_modal(MiddlemanSectionModal(self, section, index, draft))
            return PanelButton(label, handler, icon)

        async def save(interaction):
            try:
                for name, value in zip(fields, draft):
                    update_config(interaction.guild.id, name, value)
            except Exception:
                log.exception("Falha ao salvar a configuração da seção Middleman.")
                return await interaction.response.send_message("Ocorreu um erro ao salvar. Tente novamente.", ephemeral=True)
            await self.show(interaction, saved=True)
            await refresh_middleman_public_panel(interaction.guild)

        self.add_item(discord.ui.ActionRow(
            field("Título", 0, "pl_titulo"), field("Descrição", 1, "pl_descricao"),
            field("Banner", 2, "pl_banner"), field("Miniatura", 3, "ga_foto"),
            PanelButton("Emojis", emoji_list, "ic_tag")))
        self.add_item(discord.ui.ActionRow(PanelButton("Salvar", save, "an_confirmar"),
                                           PanelButton("Voltar", self.go("look", section), "an_voltar")))

    def build_publish(self, cfg):
        channel = configured_channel(self.guild, cfg["panel_channel_id"])

        async def publish(interaction):
            await publish_middleman_panel(interaction, self)

        return [
            md("> Selecione o canal e publique os painéis onde os membros pedem um Middleman:\n\n"
               f"**Canal Atual:** {channel.mention if channel else 'Nenhum'}"),
            self.channel_picker("panel_channel_id", "Selecione o canal", discord.ChannelType.text, "Canal"),
            sep(),
            discord.ui.ActionRow(PanelButton("Publicar Painéis", publish, "an_megafone_on")),
        ]


class PanelModal(discord.ui.Modal):
    """Modal aberto pelo painel: ao salvar, redesenha a mesma mensagem."""
    def __init__(self, panel: AdminPanel, **kwargs):
        super().__init__(**kwargs)
        self.panel = panel

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return not await deny_if_not_admin(interaction)


class MiddlemanInactivityModal(PanelModal):
    def __init__(self, panel):
        super().__init__(panel, title="Inatividade Dos Tickets")
        cfg = get_config(panel.guild.id)
        self.minutes = discord.ui.TextInput(
            label="Minutos Sem Atividade Para Fechar", placeholder="Ex.: 5",
            default=str(int(cfg["middleman_inactivity_minutes"] or 5)), min_length=1, max_length=4
        )
        self.add_item(self.minutes)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            value = int(str(self.minutes.value).strip())
            if not 1 <= value <= 1440:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message("Informe um número inteiro entre 1 e 1440 minutos.", ephemeral=True)
        update_config(interaction.guild.id, "middleman_inactivity_minutes", value)
        await self.panel.show(interaction, notice="Inatividade salva.")


class TicketLimitModal(PanelModal):
    def __init__(self, panel):
        super().__init__(panel, title="Limite De Tickets")
        self.limit = discord.ui.TextInput(
            label="Máximo Por Pessoa (1 a 10)",
            default=str(get_config(panel.guild.id)["ticket_limit"]), min_length=1, max_length=2
        )
        self.add_item(self.limit)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            value = int(str(self.limit.value).strip())
            if not 1 <= value <= 10:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message("Informe um número inteiro entre 1 e 10.", ephemeral=True)
        update_config(interaction.guild.id, "ticket_limit", value)
        await self.panel.show(interaction, notice="Limite salvo.")


class MiddlemanSectionModal(PanelModal):
    """Edita um campo da mensagem pública; só vai para o banco ao clicar em Salvar."""
    FIELDS = (
        ("Título", "Título exibido nessa mensagem", 100),
        ("Descrição", "Use :nome: para os emojis do bot (botão Emojis)", MAX_PUBLIC_TEXT),
        ("Banner", "Link HTTPS direto da imagem; vazio remove", 500),
        ("Miniatura", "Link HTTPS direto da imagem; vazio remove", 500),
    )

    def __init__(self, panel, section, index, draft):
        label, placeholder, limit = self.FIELDS[index]
        super().__init__(panel, title=f"{label}: {PANEL_SECTIONS[section][4]}"[:45])
        self.section, self.index, self.draft = section, index, list(draft)
        current = draft[index] or ""
        self.value_input = discord.ui.TextInput(
            label=label, default=current[:4000] or None, placeholder=placeholder, required=index == 0,
            max_length=max(limit, min(len(current), 4000)),
            style=discord.TextStyle.paragraph if index == 1 else discord.TextStyle.short
        )
        self.add_item(self.value_input)

    async def on_submit(self, interaction: discord.Interaction):
        value = str(self.value_input.value).strip()
        if self.index == 0 and not value:
            return await interaction.response.send_message("O título não pode ficar vazio.", ephemeral=True)
        if self.index >= 2 and value:
            parsed = urlparse(value)
            if parsed.scheme != "https" or not parsed.netloc:
                return await interaction.response.send_message("As imagens precisam usar links HTTPS válidos.", ephemeral=True)
        draft = list(self.draft)
        draft[self.index] = value
        if len(with_emojis(draft[0])) + len(with_emojis(draft[1])) > MAX_PUBLIC_TEXT:
            return await interaction.response.send_message(
                "Texto grande demais para uma mensagem do Discord. Encurte o título ou a descrição.", ephemeral=True)
        await self.panel.show(interaction, section=self.section, draft=draft)


class MiddlemanFeeRangeModal(PanelModal):
    def __init__(self, fee_type, panel):
        super().__init__(panel, title="Nova Faixa De Taxa Fixa" if fee_type == "fixed" else "Nova Faixa Percentual")
        self.fee_type = fee_type
        self.minimum = discord.ui.TextInput(label="Valor Mínimo (R$)", placeholder="Ex.: 0,00", max_length=16)
        self.maximum = discord.ui.TextInput(label="Valor Máximo (R$)", placeholder="Ex.: 100,00", max_length=16)
        self.fee = discord.ui.TextInput(label="Taxa Em Reais" if fee_type == "fixed" else "Porcentagem (%)", placeholder="Ex.: 2,50" if fee_type == "fixed" else "Ex.: 5", max_length=16)
        self.add_item(self.minimum)
        self.add_item(self.maximum)
        self.add_item(self.fee)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            minimum = parse_money_decimal(self.minimum.value)
            maximum = parse_money_decimal(self.maximum.value)
            value = parse_money_decimal(self.fee.value)
            if minimum < 0 or maximum <= minimum or value <= 0:
                raise ValueError
            if self.fee_type == "percent" and value > 100:
                return await interaction.response.send_message("A porcentagem precisa estar entre 0 e 100.", ephemeral=True)
            rules = get_middleman_fee_rules(interaction.guild.id)
            for existing in rules:
                if minimum <= Decimal(str(existing["max"])) and maximum >= Decimal(str(existing["min"])):
                    return await interaction.response.send_message("Essa faixa se sobrepõe a uma faixa já cadastrada. Ajuste os valores para não haver conflito.", ephemeral=True)
            rules.append({"min": str(minimum), "max": str(maximum), "type": self.fee_type, "value": str(value)})
            rules.sort(key=lambda rule: Decimal(str(rule["min"])))
            update_config(interaction.guild.id, "middleman_fee_rules", json.dumps(rules, ensure_ascii=False))
        except (ValueError, InvalidOperation):
            return await interaction.response.send_message("Valores inválidos. Informe números válidos e um valor máximo maior que o mínimo.", ephemeral=True)
        await self.panel.show(interaction, section="main", notice="Faixa adicionada.")



# ============================================================
# FLUXO DE INTERMEDIAÇÃO - DISCORD COMPONENTS V2
# ============================================================
negotiations = {}

INACTIVITY_STAGES = {
    "add_participant", "transition_participant_added", "roles", "transition_item",
    "item", "item_confirm", "transition_amount", "amount", "amount_confirm",
    "transition_review", "review"
}


def mark_ticket_activity(data):
    data["last_activity"] = asyncio.get_running_loop().time()


async def watch_ticket_inactivity(channel, data):
    """Fecha tickets abandonados apenas no fluxo inicial, nunca após a confirmação dupla."""
    try:
        while negotiations.get(channel.id) is data:
            if data.get("stage") not in INACTIVITY_STAGES:
                return
            cfg = get_config(channel.guild.id)
            minutes = max(1, int(cfg["middleman_inactivity_minutes"] or 5))
            last = data.get("last_activity", asyncio.get_running_loop().time())
            remaining = minutes * 60 - (asyncio.get_running_loop().time() - last)
            if remaining > 0:
                await asyncio.sleep(min(remaining, 5))
                continue
            # Revalida imediatamente antes de fechar para não afetar a próxima etapa.
            if negotiations.get(channel.id) is not data or data.get("stage") not in INACTIVITY_STAGES:
                return
            await auto_close_inactive_ticket(channel, data)
            return
    except asyncio.CancelledError:
        raise
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        log.exception("Falha ao verificar inatividade do ticket %s.", channel.id)


async def auto_close_inactive_ticket(channel, data):
    guild = channel.guild
    record = get_ticket(channel.id)
    if not record:
        negotiations.pop(channel.id, None)
        return
    cfg = get_config(guild.id)
    log_channel = guild.get_channel(cfg["log_channel_id"]) if cfg["log_channel_id"] else None
    ticket_code = record["ticket_code"] or f"MM-LEGADO-{channel.id}"
    if not isinstance(log_channel, discord.TextChannel):
        log.warning("Ticket %s não foi fechado por inatividade porque o canal de logs privadas não está configurado.", ticket_code)
        data["last_activity"] = asyncio.get_running_loop().time()
        return
    if isinstance(log_channel, discord.TextChannel):
        try:
            transcript, filename = await create_ticket_transcript(
                channel, ticket_code, "Sistema (inatividade)", data
            )
            await log_channel.send(
                view=log_components_view(
                    "Ticket Middleman Fechado Por Inatividade",
                    f"O ticket foi fechado automaticamente após {int(cfg['middleman_inactivity_minutes'] or 5)} minuto(s) sem atividade, antes das confirmações.\n\n• **Canal:** {channel.name}\n• **Código:** `{ticket_code}`",
                    icon="ic_relogio"
                )
            )
            await log_channel.send(file=discord.File(transcript, filename=filename))
        except (discord.HTTPException, OSError, ValueError):
            log.exception("Não foi possível arquivar o ticket inativo %s.", ticket_code)
            # Preserva o ticket caso não seja possível arquivar o histórico.
            data["last_activity"] = asyncio.get_running_loop().time()
            return
    try:
        await channel.send(
            view=log_components_view(
                "Ticket Fechado Por Inatividade",
                "Este ticket foi fechado automaticamente porque não houve atividade dentro do prazo configurado, antes da confirmação dos dois participantes.",
                icon="ic_relogio"
            )
        )
    except discord.HTTPException:
        pass
    record_ticket_history(guild.id, record, data)
    remove_ticket(channel.id)
    negotiations.pop(channel.id, None)
    try:
        await channel.delete(reason=f"Ticket Middleman {ticket_code} fechado por inatividade")
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Não foi possível excluir o ticket inativo %s.", ticket_code)





def log_components_view(title, description=None, sections=None, footer=None, icon=None, colour=ACCENT_COLOR):
    """Monta avisos, registros e recibos usando exclusivamente Discord Components V2."""
    components = [md(f"## {em(icon) if icon else ''}{title}")]
    if description:
        components.extend([discord.ui.Separator(), md(description)])
    section_text = "\n\n".join(
        f"**{heading}**\n{value}" for heading, value in (sections or [])
    )
    if section_text:
        components.extend([sep(), md(section_text[:3900])])
    if footer:
        components.extend([discord.ui.Separator(), md(f"-# {footer}")])
    return layout(*components, colour=colour)

def add_participant_view(ticket_code=None):
    select = discord.ui.UserSelect(
        placeholder="Selecione a outra pessoa da negociação",
        min_values=1,
        max_values=1
    )
    select.callback = participant_selected
    add_id_button = AddParticipantByIdButton("Adicionar Por ID", "middleman:add_id")
    return layout(
        md(f"## {em('pp_participante')}Adicionar Participante\nSelecione a pessoa ou informe o ID."),
        discord.ui.ActionRow(select),
        discord.ui.ActionRow(add_id_button),
        timeout=3600
    )

def role_layout(channel_id):
    data = negotiations[channel_id]
    buyer = f"<@{data['payer']}>" if data["payer"] else "Não selecionado"
    seller = f"<@{data['receiver']}>" if data["receiver"] else "Não selecionado"
    return layout(
        md(f"## {premium.title_text('funcao')}Escolha Sua Função\n"
           "Identifique sua participação nesta negociação selecionando uma das opções abaixo.\n\n"
           "O **comprador** será responsável pelo pagamento, enquanto o **vendedor** ficará responsável "
           "pela entrega do item negociado."),
        discord.ui.Separator(),
        md(f"**Comprador:** {buyer}\n**Vendedor:** {seller}"),
        discord.ui.ActionRow(
            MiddlemanRoleButton(channel_id, "payer", "Sou o Comprador"),
            MiddlemanRoleButton(channel_id, "receiver", "Sou o Vendedor")
        ),
        timeout=3600
    )

def transaction_details_layout(channel_id):
    data = negotiations[channel_id]
    item = data["item"] or "—"
    amount = data["amount"] or "—"
    return layout(
        md(f"## {em('pp_conferir')}Negociação\n**Item:** {discord.utils.escape_markdown(item)}\n"
           f"**Valor:** {discord.utils.escape_markdown(format_brl_display(amount))}"),
        timeout=3600
    )


def item_prompt_layout(channel_id):
    data = negotiations[channel_id]
    return layout(
        md(f"## {premium.title_text('item')}Informações do Item\n"
           "Informe abaixo qual item está sendo negociado.\n\n"
           "**Envie uma mensagem diretamente neste chat** descrevendo o produto que você está vendendo. "
           "O Moon Middleman identificará automaticamente a informação enviada e apresentará uma "
           "confirmação antes de continuar."),
        discord.ui.Separator(),
        md("Certifique-se de informar corretamente o **nome do item** para evitar divergências "
           "durante a negociação."),
        timeout=3600, mention=f"<@{data['receiver']}>"
    )


def amount_prompt_layout(channel_id):
    data = negotiations[channel_id]
    return layout(
        md(f"## {premium.title_text('valor')}Valor da Negociação\n"
           "Informe o valor total da negociação.\n\n"
           "**Envie uma mensagem diretamente neste chat** contendo o valor combinado entre o comprador "
           "e o vendedor. O Moon Middleman identificará automaticamente o valor informado e apresentará "
           "uma confirmação para você verificar antes de continuar."),
        discord.ui.Separator(),
        md("Informe o valor corretamente, considerando o **preço acordado** entre os participantes."),
        timeout=3600, mention=f"<@{data['payer']}>"
    )


def safe_text(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))


def input_confirmation_layout(channel_id, field, editing=False):
    """Confirmação do item ("item") ou do valor ("amount"). Editando, fica sem botões."""
    data = negotiations[channel_id]
    is_item = field == "item"
    value = data[f"pending_{field}"]
    if editing:
        what = "o nome do item" if is_item else "o valor"
        return layout(
            md(f"## {premium.title_text('item' if is_item else 'valor')}{'Editar Item' if is_item else 'Editar Valor'}\n"
               f"**Envie novamente {what}** neste chat. A confirmação será atualizada nesta mesma mensagem."),
            timeout=3600
        )
    if is_item:
        title = f"{premium.title_text('confirmar_item')}Confirmação do Item"
        body = f"Confira as informações que você enviou:\n\n**Item informado:**\n{safe_text(value)}"
        hint = "Verifique se o **nome do item** está correto antes de prosseguir."
    else:
        title = f"{premium.title_text('confirmar_valor')}Confirmação do Valor"
        body = ("Confira o valor informado para esta negociação:\n\n"
                f"**Valor informado:**\n{format_brl_display(value)}")
        hint = "Verifique se o valor corresponde ao que foi **combinado entre os participantes**."
    return layout(
        md(f"## {title}\n{body}"),
        discord.ui.Separator(),
        md(hint),
        discord.ui.ActionRow(
            InputButton(channel_id, field, "confirm"),
            InputButton(channel_id, field, "edit")
        ),
        timeout=3600
    )


def parse_money_decimal(value):
    cleaned = str(value).strip().replace("R$", "").replace(" ", "")
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    return Decimal(cleaned)


def money_text(value):
    return f"{Decimal(str(value)):.2f}".replace(".", ",")


def format_brl_display(value):
    """Formata valores monetários exibidos ao usuário como R$ 0,00."""
    raw = str(value or "").strip()
    if not raw:
        return raw
    # Aceita tanto 150, 150.00, 150,00 quanto valores já prefixados com R$.
    match = re.match(r"^\s*(?:R\$\s*)?(-?\d[\d.,]*)(.*)$", raw, flags=re.IGNORECASE)
    if not match:
        return raw
    number, suffix = match.groups()
    try:
        if "," in number:
            normalized = number.replace(".", "").replace(",", ".")
        elif number.count(".") > 1:
            normalized = number.replace(".", "")
        elif "." in number and len(number.rsplit(".", 1)[-1]) == 3:
            normalized = number.replace(".", "")
        else:
            normalized = number
        amount = Decimal(normalized).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"R$ {money_text(amount)}{suffix}"
    except (InvalidOperation, ValueError):
        return raw


def get_middleman_fee_rules(guild_id):
    cfg = get_config(guild_id)
    try:
        data = json.loads(cfg["middleman_fee_rules"] or "[]")
        return data if isinstance(data, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


def calculate_middleman_fee(guild_id, amount_text):
    cleaned = str(amount_text).replace("R$", "").replace(" ", "")
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    cleaned = re.sub(r"[^0-9.]", "", cleaned)
    try:
        base = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return Decimal("0.00"), "Não foi possível calcular (valor inválido)", "Não calculado"
    if base < 0:
        return Decimal("0.00"), "Valor inválido", "Não calculado"

    selected = None
    for rule in get_middleman_fee_rules(guild_id):
        try:
            minimum = Decimal(str(rule["min"]))
            maximum = Decimal(str(rule["max"]))
            if minimum <= base <= maximum:
                selected = rule
                break
        except (KeyError, InvalidOperation, TypeError):
            continue

    if selected:
        value = Decimal(str(selected["value"]))
        fee = value if selected["type"] == "fixed" else base * value / Decimal("100")
        fee = min(fee, base).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        net = (base - fee).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        label = f"R$ {money_text(fee)}"
        return fee, label, f"R$ {money_text(net)}"

    # Compatibilidade com a taxa única das versões anteriores, caso não existam faixas.
    cfg = get_config(guild_id)
    fee_value = Decimal(str(cfg["middleman_fee_value"] or 0))
    if not get_middleman_fee_rules(guild_id) and fee_value > 0:
        fee = fee_value if cfg["middleman_fee_type"] == "fixed" else base * fee_value / Decimal("100")
        fee = min(fee, base).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        net = (base - fee).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return fee, f"R$ {money_text(fee)}", f"R$ {money_text(net)}"

    net = base.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return Decimal("0.00"), "Sem faixa configurada para este valor", f"R$ {money_text(net)}"


def summary_layout(channel_id):
    """Resumo do que será confirmado; sai do canal quando o painel de pagamento aparece."""
    d = negotiations[channel_id]
    guild_id = get_ticket(channel_id)["guild_id"]
    fee_decimal, fee_label, _net_label = calculate_middleman_fee(guild_id, d["amount"])
    base = parse_money_decimal(d["amount"])
    total_due = (base + fee_decimal).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    fee_text = f"R$ {money_text(fee_decimal)}" if fee_label.startswith("R$") else fee_label
    simulation = f"\n-# {payments.SIM}" if payments.enabled(guild_id) else ""
    return layout(
        md(f"## {premium.title_text('resumo')}Resumo da Negociação\n"
           "Confira abaixo os dados informados para esta negociação. Verifique se todas as informações "
           "estão corretas antes de confirmar a solicitação de atendimento."),
        discord.ui.Separator(),
        md(f"**Comprador:** <@{d['payer']}>\n"
           f"**Vendedor:** <@{d['receiver']}>\n"
           f"**Produto:** {safe_text(d['item'])}"),
        discord.ui.Separator(),
        md(f"**Valor da negociação:** {discord.utils.escape_markdown(format_brl_display(d['amount']))}\n"
           f"**Taxa do Middleman:** {fee_text}\n"
           f"### Total: R$ {money_text(total_due)}{simulation}")
    )


def confirmation_layout(channel_id):
    return layout(
        md(f"## {premium.title_text('confirmacao')}Confirmação da Solicitação\n"
           "**A negociação foi registrada!**\n\n"
           "Antes de iniciar o atendimento, confirme se os participantes e as informações apresentados "
           "no resumo estão corretos."),
        discord.ui.Separator(),
        md("**Atenção:** ao confirmar, você demonstra que está de acordo com os dados informados para "
           "esta solicitação de Middleman."),
        discord.ui.ActionRow(
            WorkflowActionButton(channel_id, "confirm_attendance", "Confirmar Solicitação"),
            WorkflowActionButton(channel_id, "cancel_attendance", "Cancelar Solicitação")
        ),
        timeout=3600
    )


def confirmation_response_layout(user_id, cancelled=False, complete=False):
    """Resposta separada: a mensagem de confirmação original nunca é editada."""
    colour = ACCENT_COLOR
    if cancelled:
        title = f"{premium.title_text('cancelado')}Solicitação Cancelada"
        body = (f"O participante <@{user_id}> cancelou a solicitação de atendimento.\n\n"
                "**A solicitação não será continuada.**")
        colour = 0xFF0000
    else:
        title = f"{premium.title_text('confirmado')}Solicitação Confirmada"
        body = f"O participante <@{user_id}> confirmou a solicitação de atendimento.\n\n" + (
            "**Os dois participantes confirmaram.** A negociação seguirá para a próxima etapa." if complete
            else "Aguardando a confirmação do outro participante para dar continuidade à negociação.")
    return layout(md(f"## {title}\n{body}"), colour=colour)


def keep_confirmation_message(data, message):
    """Tira a mensagem de confirmação de tudo o que apaga mensagens de etapa."""
    data.get("stage_messages", {}).pop(message.id, None)
    data["workflow_message"] = None


async def finish_confirmation(channel, data):
    """Depois das duas confirmações: abre o pagamento."""
    # O resumo só sai se o painel de pagamento, que repete os valores, foi mesmo publicado.
    summary = data.get("summary_message")
    if await payments.on_confirmed(channel, data) and summary:
        await delete_messages_slowly([summary], "Não foi possível apagar o resumo da negociação.")
        data.get("stage_messages", {}).pop(summary.id, None)
        data["summary_message"] = None

async def track_stage_message(data, message):
    """Registra uma mensagem pertencente à etapa atual para removê-la na transição."""
    if message is None:
        return
    tracked = data.setdefault("stage_messages", {})
    tracked[message.id] = message


async def send_stage_message_once(channel, data, key, **kwargs):
    """Garante no processo atual que cada mensagem identificada por etapa seja enviada uma vez."""
    lock = data.setdefault("stage_send_lock", asyncio.Lock())
    async with lock:
        sent_keys = data.setdefault("stage_send_keys", set())
        if key in sent_keys:
            return None
        # Reserva a chave antes da chamada HTTP, impedindo callbacks concorrentes.
        sent_keys.add(key)
    try:
        message = await channel.send(**kwargs)
    except Exception:
        async with lock:
            data.setdefault("stage_send_keys", set()).discard(key)
        raise
    await track_stage_message(data, message)
    return message


async def delete_messages_slowly(messages, log_message):
    """Apaga mensagens em sequência, com intervalo para evitar rajadas na API do Discord."""
    seen = set()
    for msg in messages:
        if not msg or msg.id in seen:
            continue
        seen.add(msg.id)
        try:
            await msg.delete()
            # Pequena pausa entre exclusões para evitar várias requisições simultâneas.
            await asyncio.sleep(0.35)
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.exception(log_message)
            await asyncio.sleep(0.6)


async def clear_stage_messages(channel, data):
    """Apaga mensagens do bot e dos participantes pertencentes somente à etapa atual."""
    tracked = list(data.get("stage_messages", {}).values())
    # Inclui referências mantidas por campos legados para não deixar embeds antigas.
    for key in ("workflow_message", "details_message", "summary_message"):
        msg = data.get(key)
        if msg and all(existing.id != msg.id for existing in tracked):
            tracked.append(msg)

    # Exclui de baixo para cima: mensagem mais recente primeiro.
    # Isso evita que a interface pareça apagar a primeira mensagem da sequência.
    tracked.sort(
        key=lambda msg: getattr(msg, "created_at", datetime.min.replace(tzinfo=timezone.utc)),
        reverse=True
    )
    await delete_messages_slowly(
        tracked,
        "Não foi possível apagar uma mensagem da etapa anterior."
    )
    data["stage_messages"] = {}
    data["prompt_messages"] = []
    data["input_messages"] = []
    data["details_message"] = None
    data["summary_message"] = None
    data["workflow_message"] = None
    data["input_confirmation"] = None
    data["amount_warning"] = None


async def cleanup_pre_confirmation_messages(channel, data):
    """Remove prompts e entradas iniciais somente após a confirmação final."""
    messages = []
    messages.extend(data.get("prompt_messages", []))
    messages.extend(data.get("input_messages", []))
    details = data.get("details_message")
    if details:
        messages.append(details)

    await delete_messages_slowly(
        messages,
        "Não foi possível limpar uma mensagem anterior à confirmação final."
    )
    data["prompt_messages"] = []
    data["input_messages"] = []
    data["details_message"] = None


async def replace_workflow_message(interaction, new_view):
    """Publica a próxima etapa e só então remove a anterior."""
    channel = interaction.channel
    data = negotiations[channel.id]
    await interaction.response.defer()
    await clear_stage_messages(channel, data)
    new_message = await channel.send(view=new_view)
    data["workflow_message"] = new_message
    await track_stage_message(data, new_message)


async def update_workflow_message(interaction, new_view):
    """Atualiza a mesma mensagem do fluxo, sem criar outra mensagem no canal."""
    channel_id = interaction.channel.id
    await interaction.response.edit_message(view=new_view)
    negotiations[channel_id]["workflow_message"] = await interaction.channel.fetch_message(
        interaction.message.id
    )
    await track_stage_message(negotiations[channel_id], negotiations[channel_id]["workflow_message"])

async def grant_ticket_access(interaction, member):
    if not interaction.guild or not isinstance(interaction.channel, discord.TextChannel):
        raise ValueError("A ação precisa ocorrer dentro de um ticket.")
    record = get_ticket(interaction.channel.id)
    cfg = get_config(interaction.guild.id)
    if not record or not (
        interaction.user.id == record["user_id"] or is_staff_member(interaction.user, cfg)
    ):
        raise PermissionError("Somente o autor do ticket ou a equipe pode adicionar participantes.")
    await interaction.channel.set_permissions(
        member,
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        attach_files=True,
        embed_links=True
    )


def participant_added_layout(member):
    return layout(
        md(f"## {em('pp_participante')}Participante Adicionado\n{member.mention}"),
        timeout=30
    )


async def finish_add_participant_transition(interaction, member, previous_message):
    """Executa uma única vez a transição de inclusão do participante para a etapa 1/2."""
    channel = interaction.channel
    channel_id = channel.id
    data = negotiations[channel_id]
    lock = data.setdefault("participant_transition_lock", asyncio.Lock())
    async with lock:
        if data.get("stage") != "add_participant":
            return
        # Marca imediatamente a transição; um segundo clique/modal não poderá repetir os envios.
        data["stage"] = "transition_participant_added"
        added_message = await send_stage_message_once(
            channel, data, "participant_added",
            view=participant_added_layout(member)
        )
        await asyncio.sleep(5)
        await clear_stage_messages(channel, data)
        next_message = await send_stage_message_once(
            channel, data, "roles_panel", view=role_layout(channel_id)
        )
        if next_message is None:
            # A mensagem já foi criada por esta transição; recupera a referência rastreada.
            next_message = next((m for m in data.get("stage_messages", {}).values() if m.id != getattr(added_message, "id", None)), None)
        data["stage"] = "roles"
        data["workflow_message"] = next_message
        await track_stage_message(data, next_message)

async def participant_selected(interaction):
    selected = interaction.data.get("values", [])
    if not selected:
        return await interaction.response.send_message("Selecione um participante.", ephemeral=True)
    user_id = int(selected[0])
    member = interaction.guild.get_member(user_id)
    if member is None:
        try:
            member = await interaction.guild.fetch_member(user_id)
        except discord.HTTPException:
            return await interaction.response.send_message("Não encontrei esse participante no servidor.", ephemeral=True)
    try:
        await grant_ticket_access(interaction, member)
    except (ValueError, PermissionError) as exc:
        return await interaction.response.send_message(str(exc), ephemeral=True)

    channel_id = interaction.channel.id
    data = negotiations[channel_id]
    mark_ticket_activity(data)
    previous_message = data.get("workflow_message") or interaction.message
    await interaction.response.defer()
    await finish_add_participant_transition(interaction, member, previous_message)

class AddByIdModal(discord.ui.Modal, title="Adicionar Participante Por ID"):
    user_id = discord.ui.TextInput(
        label="ID Do Usuário",
        placeholder="Digite o ID numérico do Discord",
        min_length=17,
        max_length=20
    )

    async def on_submit(self, interaction: discord.Interaction):
        try:
            member = await interaction.guild.fetch_member(int(str(self.user_id.value).strip()))
        except (ValueError, discord.NotFound, discord.HTTPException):
            return await interaction.response.send_message(
                "Não encontrei esse usuário neste servidor. Confira o ID.",
                ephemeral=True
            )
        try:
            await grant_ticket_access(interaction, member)
        except (ValueError, PermissionError) as exc:
            return await interaction.response.send_message(str(exc), ephemeral=True)
        channel_id = interaction.channel.id
        data = negotiations[channel_id]
        mark_ticket_activity(data)
        previous_message = data.get("workflow_message")
        await interaction.response.defer()
        await finish_add_participant_transition(interaction, member, previous_message)

class AddParticipantByIdButton(discord.ui.Button):
    """Botão exclusivo para adicionar um participante por ID dentro do ticket."""
    def __init__(self, label, custom_id, style=discord.ButtonStyle.secondary):
        super().__init__(label=label, custom_id=custom_id, style=discord.ButtonStyle.secondary,
                         emoji=emoji("pp_participante"))

    async def callback(self, interaction):
        data = negotiations.get(interaction.channel.id)
        if data and data.get("stage") in INACTIVITY_STAGES:
            mark_ticket_activity(data)
        await interaction.response.send_modal(AddByIdModal())

class MiddlemanRoleButton(discord.ui.Button):
    def __init__(self, channel_id, role, label):
        super().__init__(label=label, style=discord.ButtonStyle.secondary,
                         emoji=premium.button_emoji("comprador" if role == "payer" else "vendedor"))
        self.channel_id = channel_id
        self.role = role

    async def callback(self, interaction):
        data = negotiations.get(self.channel_id)
        if not data:
            return await interaction.response.send_message("Esta negociação não está mais ativa.", ephemeral=True)
        mark_ticket_activity(data)

        # Impede que os dois cliques simultâneos iniciem a mesma próxima etapa duas vezes.
        lock = data.setdefault("role_transition_lock", asyncio.Lock())
        async with lock:
            if data.get("stage") != "roles":
                return await interaction.response.send_message(
                    "Esta etapa já foi concluída. Aguarde a próxima etapa.", ephemeral=True
                )
            if not interaction.channel.permissions_for(interaction.user).view_channel:
                return await interaction.response.send_message(
                    "Você precisa ser adicionado ao ticket antes de escolher uma função.", ephemeral=True
                )

            other = "receiver" if self.role == "payer" else "payer"
            if data[other] == interaction.user.id:
                return await interaction.response.send_message(
                    "O comprador e o vendedor precisam ser pessoas diferentes.", ephemeral=True
                )
            if data.get(self.role) and data[self.role] != interaction.user.id:
                return await interaction.response.send_message(
                    "Esta função já foi selecionada por outro participante.", ephemeral=True
                )

            data[self.role] = interaction.user.id
            await interaction.response.edit_message(view=role_layout(self.channel_id))

            if data["payer"] and data["receiver"]:
                # Marca a transição ANTES de aguardar, para callbacks atrasados não duplicarem embeds.
                data["stage"] = "transition_item"
                await asyncio.sleep(4)
                await clear_stage_messages(interaction.channel, data)
                details_msg = await send_stage_message_once(
                    interaction.channel, data, "item_details",
                    view=transaction_details_layout(self.channel_id)
                )
                prompt_msg = await send_stage_message_once(
                    interaction.channel, data, "item_prompt",
                    view=item_prompt_layout(self.channel_id)
                )
                data["stage"] = "item"
                data["details_message"] = details_msg
                data["workflow_message"] = prompt_msg
                data["prompt_messages"] = [prompt_msg]
                await track_stage_message(data, details_msg)
                await track_stage_message(data, prompt_msg)

async def show_input_confirmation(channel, data, field):
    """Publica a confirmação do item ou do valor, ou atualiza a que já existe."""
    view = input_confirmation_layout(channel.id, field)
    message = data.get("input_confirmation")
    if message is not None:
        try:
            await message.edit(view=view)
            return
        except discord.NotFound:
            pass
    message = await channel.send(view=view)
    data["input_confirmation"] = message
    await track_stage_message(data, message)


async def open_amount_stage(channel, data):
    await clear_stage_messages(channel, data)
    details_msg = await send_stage_message_once(
        channel, data, "amount_details", view=transaction_details_layout(channel.id)
    )
    prompt = await send_stage_message_once(
        channel, data, "amount_prompt", view=amount_prompt_layout(channel.id)
    )
    data["stage"] = "amount"
    data["details_message"] = details_msg
    data["workflow_message"] = prompt
    data["prompt_messages"] = [prompt]
    await track_stage_message(data, details_msg)
    await track_stage_message(data, prompt)


async def open_review_stage(channel, data):
    await clear_stage_messages(channel, data)
    summary = await send_stage_message_once(
        channel, data, "review_summary", view=summary_layout(channel.id)
    )
    data["summary_message"] = summary
    confirmation = await send_stage_message_once(
        channel, data, "review_confirmation", view=confirmation_layout(channel.id)
    )
    data["stage"] = "review"
    data["workflow_message"] = confirmation
    await track_stage_message(data, summary)
    await track_stage_message(data, confirmation)


class InputButton(discord.ui.Button):
    """Confirmar ou Editar o item/valor digitado no chat."""
    def __init__(self, channel_id, field, action):
        confirm = action == "confirm"
        super().__init__(label="Confirmar" if confirm else "Editar", style=discord.ButtonStyle.secondary,
                         emoji=premium.button_emoji("confirmar_dado" if confirm else "editar_dado"))
        self.channel_id = channel_id
        self.field = field
        self.action = action

    async def callback(self, interaction):
        data = negotiations.get(self.channel_id)
        if not data:
            return await interaction.response.send_message("Esta negociação não está mais ativa.", ephemeral=True)
        mark_ticket_activity(data)
        role, name = ("receiver", "vendedor") if self.field == "item" else ("payer", "comprador")
        if interaction.user.id != data[role]:
            return await interaction.response.send_message(
                f"Somente o {name} pode confirmar ou editar esta informação.", ephemeral=True
            )
        if data.get("stage") != f"{self.field}_confirm":
            return await interaction.response.send_message("Esta confirmação não está mais ativa.", ephemeral=True)

        # A etapa muda antes de qualquer espera: um segundo clique não repete a transição.
        if self.action == "edit":
            data["stage"] = self.field
            return await interaction.response.edit_message(
                view=input_confirmation_layout(self.channel_id, self.field, editing=True))

        data[self.field] = data[f"pending_{self.field}"]
        data["stage"] = "transition_amount" if self.field == "item" else "transition_review"
        await interaction.response.defer()
        async with data.setdefault("stage_lock", asyncio.Lock()):
            if self.field == "item":
                await open_amount_stage(interaction.channel, data)
            else:
                await open_review_stage(interaction.channel, data)


class WorkflowActionButton(discord.ui.Button):
    def __init__(self, channel_id, action, label):
        cancel = action == "cancel_attendance"
        super().__init__(label=label, style=discord.ButtonStyle.danger if cancel else discord.ButtonStyle.secondary,
                         emoji=premium.button_emoji("cancelar_solicitacao" if cancel else "confirmar_solicitacao"))
        self.channel_id = channel_id
        self.action = action

    async def callback(self, interaction):
        data = negotiations.get(self.channel_id)
        if not data:
            return await interaction.response.send_message("Esta negociação não está mais ativa.", ephemeral=True)
        mark_ticket_activity(data)

        if interaction.user.id not in (data["payer"], data["receiver"]):
            return await interaction.response.send_message(
                "Somente o comprador e o vendedor podem confirmar ou cancelar.", ephemeral=True
            )

        if data.get("stage") != "review":
            return await interaction.response.send_message(
                "A negociação já foi confirmada." if data.get("stage") == "confirmed"
                else "Esta confirmação não está mais ativa.", ephemeral=True
            )

        confirmation_lock = data.setdefault("confirmation_lock", asyncio.Lock())
        async with confirmation_lock:
            if data.get("stage") != "review":
                return await interaction.response.send_message(
                    "Esta confirmação não está mais ativa.", ephemeral=True
                )
            # Uma resposta por participante, seja confirmação ou cancelamento.
            confirmed = data.setdefault("attendance_confirmed", set())
            if interaction.user.id in confirmed:
                return await interaction.response.send_message(
                    "Sua confirmação já foi registrada.", ephemeral=True
                )

            if self.action == "cancel_attendance":
                data["stage"] = "cancelled"
                keep_confirmation_message(data, interaction.message)
                await interaction.response.send_message(
                    view=confirmation_response_layout(interaction.user.id, cancelled=True))
                return

            if self.action == "confirm_attendance":
                confirmed.add(interaction.user.id)
                participants = {data["payer"], data["receiver"]}
                all_confirmed = participants.issubset(confirmed)
                if all_confirmed:
                    data["stage"] = "confirmed"
                    keep_confirmation_message(data, interaction.message)
                await interaction.response.send_message(
                    view=confirmation_response_layout(interaction.user.id, complete=all_confirmed))
                if all_confirmed:
                    cfg = get_config(interaction.guild.id)
                    await send_log(
                        interaction.guild, cfg,
                        f"• **Status:** Os dois participantes confirmaram a solicitação\n"
                        f"• **Canal:** {interaction.channel.mention}\n"
                        f"• **Comprador:** <@{data['payer']}> (`{data['payer']}`)\n"
                        f"• **Vendedor:** <@{data['receiver']}> (`{data['receiver']}`)\n"
                        f"• **Item:** {data['item']}\n• **Valor:** {format_brl_display(data['amount'])}",
                        ticket_code=data.get("ticket_code"), title="Confirmação Do Middleman Concluída", icon="pp_confirmar"
                    )
                    await finish_confirmation(interaction.channel, data)


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return
    data = negotiations.get(message.channel.id)
    if data and data.get("workflow_message"):
        if data.get("stage") in INACTIVITY_STAGES:
            mark_ticket_activity(data)
        # Serializa respostas rápidas para que uma mesma etapa não avance duas vezes.
        stage_lock = data.setdefault("stage_lock", asyncio.Lock())
        async with stage_lock:
            # Confere novamente o estado depois de obter o lock.
            if data.get("workflow_message"):
                await track_stage_message(data, message)
                if data["stage"] == "item" and message.author.id == data["receiver"]:
                    item = message.content.strip()
                    if item:
                        data["pending_item"] = item[:500]
                        data["stage"] = "item_confirm"
                        await show_input_confirmation(message.channel, data, "item")
                elif data["stage"] == "amount" and message.author.id == data["payer"]:
                    amount = message.content.strip()
                    cents = parse_cents(amount)
                    if amount and not cents:
                        # Texto que não é um valor travava o resumo e não pode virar cobrança.
                        if not data.get("amount_warning"):
                            data["amount_warning"] = await message.channel.send(
                                "**Valor não reconhecido.** Envie apenas o valor, por exemplo: **150,00**")
                            await track_stage_message(data, data["amount_warning"])
                    elif amount:
                        data["pending_amount"] = money_text(Decimal(cents) / 100)
                        data["stage"] = "amount_confirm"
                        await show_input_confirmation(message.channel, data, "amount")

    await bot.process_commands(message)

# ============================================================
# FLUXOS DE ATENDIMENTO
# ============================================================
async def publish_middleman_panel(interaction: discord.Interaction, panel):
    cfg = get_config(interaction.guild.id)
    channel_id = cfg["panel_channel_id"]
    if not channel_id:
        return await panel.show(interaction, notice="Escolha primeiro o canal do painel.")
    channel = interaction.guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await interaction.guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            channel = None
    if not isinstance(channel, discord.TextChannel):
        return await panel.show(interaction, notice="O canal do painel não está disponível. Escolha outro.")
    await interaction.response.defer()
    try:
        public_panel_message = await channel.send(view=PublicTicketPanel(interaction.guild.id))
        update_config(interaction.guild.id, "middleman_panel_message_id", public_panel_message.id)
        await channel.send(view=MiddlemanRequestPanel())
        notice = f"Painéis publicados em {channel.mention}."
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Falha ao publicar os painéis de Middleman.")
        notice = "Não consegui publicar. Verifique minhas permissões no canal."
    await interaction.edit_original_response(view=AdminPanel(interaction.guild, "publish", notice=notice))
    panel.stop()


async def publish_panel(interaction: discord.Interaction):
    cfg = get_config(interaction.guild.id)
    channel_id = cfg["panel_channel_id"]
    category_id = cfg["ticket_category_id"]
    if not channel_id or not category_id:
        return await interaction.response.send_message(
            "Antes de publicar, configure o canal do painel e a categoria dos atendimentos.", ephemeral=True
        )
    channel = interaction.guild.get_channel(channel_id)
    if channel is None:
        channel = await interaction.guild.fetch_channel(channel_id)
    category = interaction.guild.get_channel(category_id)
    if category is None:
        category = await interaction.guild.fetch_channel(category_id)
    if not isinstance(channel, discord.TextChannel) or not isinstance(category, discord.CategoryChannel):
        return await interaction.response.send_message("Uma das configurações aponta para um canal que não existe mais. Revise o painel.", ephemeral=True)
    try:
        await channel.send(view=PublicTicketPanel(interaction.guild.id))
        await channel.send(view=MiddlemanRequestPanel())
    except discord.Forbidden:
        return await interaction.response.send_message("Não tenho permissão para enviar mensagens nesse canal.", ephemeral=True)
    await interaction.response.send_message(f"Painel publicado em {channel.mention}.", ephemeral=True)


async def create_ticket(interaction: discord.Interaction):
    guild = interaction.guild
    user = interaction.user
    cfg = get_config(guild.id)
    category = guild.get_channel(cfg["ticket_category_id"]) if cfg["ticket_category_id"] else None
    if category is None and cfg["ticket_category_id"]:
        category = await guild.fetch_channel(cfg["ticket_category_id"])
    if not isinstance(category, discord.CategoryChannel):
        return await interaction.response.send_message("O sistema ainda não foi configurado. Peça a um administrador para definir a categoria.", ephemeral=True)
    current = count_user_tickets(guild.id, user.id)
    limit = int(cfg["ticket_limit"] or 1)
    if current >= limit:
        return await interaction.response.send_message(f"Você já atingiu seu limite de {limit} atendimento(s) aberto(s).", ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True, manage_messages=True)
    }
    for role_id in role_ids_to_list(cfg["staff_role_ids"]):
        role = guild.get_role(role_id)
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True)
    for role_id in role_ids_to_list(cfg["admin_role_ids"]):
        role = guild.get_role(role_id)
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_messages=True)

    ticket_code = generate_ticket_code()
    safe_name = "".join(ch.lower() if ch.isalnum() else "-" for ch in user.display_name).strip("-")[:18] or "usuario"
    channel_name = f"atendimento-{safe_name}"
    try:
        channel = await guild.create_text_channel(
            name=channel_name,
            category=category,
            overwrites=overwrites,
            topic=f"Atendimento de {user} | user_id={user.id}"
        )
    except discord.Forbidden:
        return await interaction.followup.send("Não tenho permissão para criar canais. Verifique minhas permissões e a posição do meu cargo.", ephemeral=True)
    except discord.HTTPException as exc:
        log.exception("Falha ao criar atendimento: %s", exc)
        return await interaction.followup.send("Não foi possível criar seu atendimento agora. Tente novamente.", ephemeral=True)

    save_ticket(channel.id, guild.id, user.id, ticket_code)
    try:
        negotiations[channel.id] = {
            "ticket_code": ticket_code,
            "payer": None,
            "receiver": None,
            "item": None,
            "amount": None,
            "stage": "add_participant",
            "workflow_message": None,
            "details_message": None,
            "summary_message": None,
            "prompt_messages": [],
            "input_messages": [],
            "data_confirmed": set(),
            "attendance_confirmed": set(),
            "confirmation_lock": asyncio.Lock(),
            "role_transition_lock": asyncio.Lock(),
            "participant_transition_lock": asyncio.Lock(),
            "stage_lock": asyncio.Lock(),
            "stage_send_lock": asyncio.Lock(),
            "stage_send_keys": set(),
            "stage_messages": {},
            "last_activity": asyncio.get_running_loop().time(),
            "inactivity_task": None
        }
        workflow_message = await channel.send(view=add_participant_view(ticket_code))
        negotiations[channel.id]["workflow_message"] = workflow_message
        negotiations[channel.id]["stage_messages"] = {workflow_message.id: workflow_message}
        negotiations[channel.id]["inactivity_task"] = asyncio.create_task(
            watch_ticket_inactivity(channel, negotiations[channel.id])
        )
    except discord.HTTPException:
        log.exception("Canal criado, mas não foi possível enviar o painel de controle.")
    await interaction.followup.send(f"Seu atendimento foi criado: {channel.mention}", ephemeral=True)
    # Aberturas simples não geram log; o registro privado começa quando o Middleman entra em andamento.


async def create_ticket_transcript(channel: discord.TextChannel, ticket_code: str, closed_by, data=None):
    """
    Gera o HTML do histórico completo do ticket.
    Este arquivo é anexado somente à log privada em close_ticket().
    Mensagens, anexos, imagens, embeds e textos dos Components V2 são preservados.
    """
    rows = []

    def safe_url(value):
        """Aceita somente URLs HTTP(S) para evitar inserir esquemas inseguros no HTML."""
        if not value:
            return ""
        value = str(value).strip()
        if value.startswith(("https://", "http://")):
            return html.escape(value, quote=True)
        return ""

    def is_image_attachment(attachment):
        content_type = (getattr(attachment, "content_type", None) or "").lower()
        filename = (getattr(attachment, "filename", "") or "").lower()
        return content_type.startswith("image/") or filename.endswith(
            (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif")
        )

    def image_card(url, label, css_class="image-card"):
        escaped_url = safe_url(url)
        if not escaped_url:
            return ""
        escaped_label = html.escape(label or "Imagem anexada")
        return (
            f'<a class="{css_class}" href="{escaped_url}" target="_blank" rel="noopener noreferrer">'
            f'<img src="{escaped_url}" alt="{escaped_label}" loading="lazy">'
            f'<span>{escaped_label} (abrir imagem)</span></a>'
        )

    async for message in channel.history(limit=None, oldest_first=True):
        timestamp = message.created_at.strftime("%d/%m/%Y %H:%M:%S UTC")
        author_name = html.escape(f"{message.author} ({message.author.id})")
        avatar_url = safe_url(getattr(getattr(message.author, "display_avatar", None), "url", None))
        content = html.escape(message.content or "")
        parts = []

        if content:
            parts.append(f'<div class="content">{content}</div>')

        # Preserva embeds tradicionais, incluindo imagens, thumbnails e campos.
        for embed in message.embeds:
            embed_parts = []
            embed_title = html.escape(embed.title or "")
            embed_desc = html.escape(embed.description or "")
            if embed_title:
                embed_parts.append(f'<strong class="embed-title">{embed_title}</strong>')
            if embed_desc:
                embed_parts.append(f'<div>{embed_desc}</div>')

            for field in embed.fields:
                embed_parts.append(
                    '<div class="embed-field"><strong>'
                    + html.escape(field.name)
                    + '</strong><div>'
                    + html.escape(field.value)
                    + '</div></div>'
                )

            if embed.url and safe_url(embed.url):
                embed_parts.append(
                    f'<div class="embed-link"><a href="{safe_url(embed.url)}" '
                    'target="_blank" rel="noopener noreferrer">Abrir link do embed</a></div>'
                )

            embed_images = []
            if embed.image and embed.image.url:
                embed_images.append(image_card(embed.image.url, "Imagem do embed"))
            if embed.thumbnail and embed.thumbnail.url:
                embed_images.append(image_card(embed.thumbnail.url, "Miniatura do embed", "image-card thumbnail-card"))
            if embed_images:
                embed_parts.append('<div class="image-gallery">' + ''.join(embed_images) + '</div>')

            if embed_parts:
                parts.append('<div class="embed">' + ''.join(embed_parts) + '</div>')

        # Componentes V2 (TextDisplay, botões, seletores e containers).
        def collect_component_text(value):
            found = []
            if isinstance(value, dict):
                for key in ("content", "label", "placeholder", "description"):
                    item = value.get(key)
                    if isinstance(item, str) and item.strip():
                        found.append(item.strip())
                for child in value.values():
                    if isinstance(child, (dict, list)):
                        found.extend(collect_component_text(child))
            elif isinstance(value, list):
                for child in value:
                    found.extend(collect_component_text(child))
            return found

        component_lines = []
        for component in getattr(message, "components", []) or []:
            try:
                component_data = component.to_dict()
            except (AttributeError, TypeError, ValueError):
                component_data = {}
            component_lines.extend(collect_component_text(component_data))

        if component_lines:
            unique_lines = list(dict.fromkeys(component_lines))
            parts.append(
                '<div class="component-content">'
                + '<br>'.join(html.escape(line) for line in unique_lines)
                + '</div>'
            )

        # Imagens enviadas diretamente no ticket aparecem em uma galeria responsiva.
        image_items = []
        file_items = []
        for attachment in message.attachments:
            url = safe_url(attachment.url)
            if not url:
                continue
            filename = html.escape(attachment.filename or "arquivo")
            if is_image_attachment(attachment):
                image_items.append(image_card(attachment.url, attachment.filename or "Imagem anexada"))
            else:
                size = getattr(attachment, "size", 0) or 0
                size_label = f"{size / 1024:.1f} KB" if size else "arquivo"
                file_items.append(
                    f'<a class="file-card" href="{url}" target="_blank" rel="noopener noreferrer">'
                    f'<span><strong>{filename}</strong>'
                    f'<small>{size_label}, abrir arquivo</small></span></a>'
                )

        if image_items:
            parts.append('<div class="image-gallery">' + ''.join(image_items) + '</div>')
        if file_items:
            parts.append('<div class="file-list">' + ''.join(file_items) + '</div>')

        if not parts:
            parts.append('<div class="content muted">Mensagem sem texto ou mídia exibível.</div>')

        avatar = (
            f'<img class="avatar" src="{avatar_url}" alt="" loading="lazy">'
            if avatar_url else '<div class="avatar avatar-fallback">?</div>'
        )
        rows.append(
            '<article class="message">'
            '<div class="meta">'
            f'<div class="author">{avatar}<strong>{author_name}</strong></div>'
            f'<time>{timestamp}</time>'
            '</div>'
            f'{"".join(parts)}'
            '</article>'
        )

    negotiation_info = ""
    if data:
        negotiation_info = (
            f"<p><b>Comprador:</b> {html.escape(str(data.get('payer') or 'Não definido'))}</p>"
            f"<p><b>Vendedor:</b> {html.escape(str(data.get('receiver') or 'Não definido'))}</p>"
            f"<p><b>Item:</b> {html.escape(str(data.get('item') or 'Não informado'))}</p>"
            f"<p><b>Valor:</b> {html.escape(format_brl_display(data.get('amount') or 'Não informado'))}</p>"
            f"<p><b>Etapa final:</b> {html.escape(str(data.get('stage') or 'Não identificada'))}</p>"
        )

    document = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Transcript {html.escape(ticket_code)}</title>
<style>
:root{{--accent:#9D00FF;--bg:#111015;--panel:#1b1821;--panel-2:#24202c;--border:#383141;--text:#f2eef7;--muted:#aaa2b5;}}
*{{box-sizing:border-box}}
body{{font-family:Inter,Arial,sans-serif;background:var(--bg);color:var(--text);margin:0;padding:clamp(12px,3vw,30px);line-height:1.5}}
main{{max-width:1050px;margin:0 auto}}
header{{background:var(--panel);border:1px solid var(--border);border-left:5px solid var(--accent);padding:22px;border-radius:14px;margin-bottom:22px;box-shadow:0 8px 28px #0003}}
h1{{font-size:clamp(22px,4vw,30px);margin:0 0 8px}}
header p{{margin:5px 0;color:#ded5e8;overflow-wrap:anywhere}}
.messages{{display:flex;flex-direction:column;gap:12px}}
.message{{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:15px;min-width:0;box-shadow:0 3px 12px #0002}}
.meta{{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;color:var(--muted);font-size:12px;margin-bottom:12px}}
.author{{display:flex;align-items:center;gap:9px;min-width:0;color:var(--text)}}
.author strong{{overflow-wrap:anywhere}}
.avatar{{width:30px;height:30px;border-radius:50%;object-fit:cover;flex:0 0 30px;background:var(--panel-2)}}
.avatar-fallback{{display:grid;place-items:center;color:var(--muted)}}
.content{{white-space:pre-wrap;overflow-wrap:anywhere}}
.muted{{color:var(--muted);font-style:italic}}
.embed,.component-content{{background:var(--panel-2);border-left:3px solid var(--accent);padding:12px;margin:10px 0;border-radius:7px;overflow-wrap:anywhere}}
.embed-title{{display:block;margin-bottom:5px}}
.embed-field{{margin-top:9px}}
.embed-field strong{{color:var(--text)}}
.embed-link a,.attachment-link{{color:var(--text)}}
.image-gallery{{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,220px),1fr));gap:10px;margin-top:12px}}
.image-card{{display:flex;flex-direction:column;gap:7px;min-width:0;padding:8px;background:#17141c;border:1px solid var(--border);border-radius:10px;color:var(--text);text-decoration:none;font-size:12px;overflow:hidden}}
.image-card img{{display:block;width:100%;height:190px;object-fit:contain;background:#0d0c10;border-radius:6px}}
.image-card:hover{{border-color:var(--accent)}}
.thumbnail-card{{max-width:260px}}
.thumbnail-card img{{height:130px}}
.file-list{{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,240px),1fr));gap:8px;margin-top:12px}}
.file-card{{display:flex;align-items:center;gap:10px;min-width:0;padding:10px;background:var(--panel-2);border:1px solid var(--border);border-radius:9px;color:var(--text);text-decoration:none}}
.file-card:hover{{border-color:var(--accent)}}
.file-icon{{font-size:20px;color:var(--text)}}
.file-card strong,.file-card small{{display:block;overflow-wrap:anywhere}}
.file-card small{{color:var(--muted);font-size:11px;margin-top:2px}}
@media(max-width:560px){{.message{{padding:12px}}.meta{{align-items:flex-start}}.image-card img{{height:160px}}}}
</style>
</head>
<body><main>
<header>
<h1>Transcript do atendimento</h1>
<p><b>Código:</b> {html.escape(ticket_code)}</p>
<p><b>Canal:</b> {html.escape(channel.name)}, <b>ID:</b> {channel.id}</p>
<p><b>Encerrado por:</b> {html.escape(str(closed_by))}</p>
{negotiation_info}
</header>
<section class="messages">{''.join(rows) if rows else '<p>Nenhuma mensagem encontrada.</p>'}</section>
</main></body></html>"""

    safe_code = "".join(ch for ch in ticket_code if ch.isalnum() or ch in "-_")
    return io.BytesIO(document.encode("utf-8")), f"transcript_{safe_code}.html"


async def close_ticket(interaction: discord.Interaction):
    channel = interaction.channel
    record = get_ticket(channel.id)
    if not record:
        return await interaction.response.send_message("Este canal não está registrado como atendimento.", ephemeral=True)
    cfg = get_config(interaction.guild.id)
    is_owner = interaction.user.id == record["user_id"]
    is_staff = isinstance(interaction.user, discord.Member) and is_staff_member(interaction.user, cfg)
    if not (is_owner or is_staff):
        return await interaction.response.send_message("Somente quem abriu o atendimento ou a equipe autorizada pode finalizá-lo.", ephemeral=True)

    if payments.blocks_close(channel.id):
        return await interaction.response.send_message(
            "AMBIENTE DE SIMULAÇÃO: há um pagamento reservado neste ticket. Ele só pode ser finalizado depois que o comprador confirmar "
            "o recebimento ou a equipe resolver a disputa.", ephemeral=True)

    ticket_code = record["ticket_code"] or f"MM-LEGADO-{channel.id}"
    data = negotiations.get(channel.id) or {}
    log_channel = interaction.guild.get_channel(cfg["log_channel_id"]) if cfg["log_channel_id"] else None
    if not isinstance(log_channel, discord.TextChannel):
        return await interaction.response.send_message(
            "O canal de logs privadas não está configurado ou não está disponível. Configure-o antes de finalizar para não perder o transcript.",
            ephemeral=True
        )
    await interaction.response.defer(ephemeral=True)

    payer_id = data.get("payer")
    receiver_id = data.get("receiver")
    item = str(data.get("item") or "Não informado")
    amount = str(data.get("amount") or "Não informado")
    participants = []
    for uid in (record["user_id"], payer_id, receiver_id):
        if uid and uid not in participants:
            participants.append(uid)

    # Dados dinâmicos usados somente nas duas mensagens de log.
    finished_at = datetime.now(timezone.utc)
    finished_timestamp = int(finished_at.timestamp())
    finished_time_text = f"<t:{finished_timestamp}:F>"
    ticket_created_at = getattr(channel, "created_at", finished_at)
    elapsed = max(0, int((finished_at - ticket_created_at).total_seconds()))
    hours, remainder = divmod(elapsed, 3600)
    minutes, seconds = divmod(remainder, 60)
    duration_text = f"{hours}h {minutes}min {seconds}s" if hours else f"{minutes}min {seconds}s"
    participant_ids = [uid for uid in (payer_id, receiver_id) if uid]
    if not participant_ids:
        participant_ids = [record["user_id"]]
    participants_text = " e ".join(f"<@{uid}>" for uid in participant_ids)

    try:
        # Gera o transcript completo do ticket para anexar à log privada.
        transcript_buffer, transcript_name = await create_ticket_transcript(
            channel, ticket_code, interaction.user, data
        )
        private_log_view = log_components_view(
            "Informações Do Middleman",
            (
                "> Registro privado, Middleman PIX:\n\n"
                f"• **Item/Produto:** {item[:700]}\n"
                f"• **Duração Do Ticket:** {duration_text}\n"
                f"• **ID Do Ticket:** `{channel.id}`"
            ),
            [
                ("Pagamento",
                 f"• **Taxa Do MM:** {calculate_middleman_fee(interaction.guild.id, amount)[1]}\n"
                 f"• **Valor Após A Taxa:** {calculate_middleman_fee(interaction.guild.id, amount)[2]}\n"
                 "• **Vendedor:**"),
                ("Adicionais", "• **Disputa:**\n• **Atendente:**\n• **Status:**"),
            ],
            icon="an_documento"
        )
        # Publica primeiro o registro visual privado e, em uma mensagem própria,
        # anexa o HTML para que ele apareça claramente como arquivo na conversa.
        await log_channel.send(view=private_log_view)
        await log_channel.send(
            file=discord.File(transcript_buffer, filename=transcript_name)
        )
    except (discord.HTTPException, OSError, ValueError):
        log.exception("Não foi possível gerar ou enviar o transcript do atendimento %s.", ticket_code)
        return await interaction.followup.send(
            "Não consegui gerar ou enviar o transcript. O ticket foi mantido aberto para preservar o histórico. Verifique as permissões do bot no canal de logs privadas.",
            ephemeral=True
        )

    # Registro público: somente dados básicos da negociação concluída, sem código interno.
    public_channel = interaction.guild.get_channel(cfg["public_log_channel_id"]) if cfg["public_log_channel_id"] else None
    if isinstance(public_channel, discord.TextChannel):
        public_log_view = log_components_view(
            "Middleman PIX Finalizado",
            (
                "> Intermediação concluída:\n\n"
                f"• **Participantes:** {participants_text}\n"
                f"• **Valor:** {format_brl_display(amount)[:900]}\n"
                f"• **Horário:** {finished_time_text}"
            ),
            icon="pp_confirmar"
        )
        try:
            await public_channel.send(view=public_log_view)
        except discord.HTTPException:
            log.exception("Não foi possível publicar a log pública do atendimento %s.", ticket_code)

    # Envia o recibo privado ao criador do ticket e aos participantes (mesmo formato de DM da referência).
    receipt_lines = [
        f"{em('an_documento')}**Item:** {item[:900]}",
        f"{em('an_etiqueta')}**Valor:** {format_brl_display(amount)[:900]}",
        f"{em('an_ingresso')}**Código Do Atendimento:** `{ticket_code}`",
    ]
    for label, uid in (("Comprador", payer_id), ("Vendedor", receiver_id)):
        if uid:
            member = interaction.guild.get_member(uid)
            display = member.name if member else "Usuário Discord"
            receipt_lines.append(f"{em('an_usuario')}**{label}:** {discord.utils.escape_markdown(display)} (`{uid}`)")
    receipt_view = layout(
        md(f"## {em('an_ingresso')}Atendimento Concluído"),
        md("\n".join(receipt_lines))
    )
    for uid in participants:
        try:
            user = interaction.guild.get_member(uid) or await bot.fetch_user(uid)
            await user.send(view=receipt_view)
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            log.info("Não foi possível enviar recibo por DM ao usuário %s.", uid)

    await interaction.followup.send("Atendimento finalizado. Transcript arquivado na log privada e recibos enviados quando as DMs permitem.", ephemeral=True)
    # Um pagamento pode ter sido confirmado enquanto o transcript era gerado.
    if payments.blocks_close(channel.id):
        return await interaction.followup.send(
            "Um pagamento acabou de ser confirmado; o ticket continua aberto.", ephemeral=True)
    payments.on_ticket_closed(channel.id)
    # Segundo clique durante o fechamento não conta o ticket duas vezes.
    if get_ticket(channel.id):
        record_ticket_history(interaction.guild.id, record, data, interaction.user.id if is_staff else None)
    remove_ticket(channel.id)
    closed_data = negotiations.pop(channel.id, None)
    if closed_data and closed_data.get("inactivity_task"):
        closed_data["inactivity_task"].cancel()
    try:
        await channel.delete(reason=f"Atendimento {ticket_code} finalizado por {interaction.user}")
    except discord.Forbidden:
        log.warning("Sem permissão para excluir o canal %s", channel.id)
    except discord.HTTPException:
        log.exception("Erro ao excluir o canal %s", channel.id)


async def send_log(guild: discord.Guild, cfg, message: str, ticket_code=None, title="Registro Do Sistema", icon="an_documento"):
    log_id = cfg["log_channel_id"]
    if not log_id:
        return
    channel = guild.get_channel(log_id)
    if isinstance(channel, discord.TextChannel):
        try:
            sections = []
            if ticket_code:
                sections.append(("Código Do Atendimento", f"`{ticket_code}`"))
            view = log_components_view(
                title,
                message[:3500],
                sections,
                icon=icon)
            await channel.send(view=view)
        except discord.HTTPException:
            log.exception("Não foi possível enviar registro ao canal de logs.")

# ============================================================
# COMANDOS E EVENTOS
# ============================================================
@bot.tree.command(name="painel", description="Abre o painel de gerenciamento do Middleman.")
@app_commands.guild_only()
async def painel(interaction: discord.Interaction):
    cfg = get_config(interaction.guild.id)
    if not isinstance(interaction.user, discord.Member) or not is_admin_member(interaction.user, cfg):
        return await interaction.response.send_message("Somente administradores autorizados podem usar este comando.", ephemeral=True)
    await interaction.response.send_message(view=AdminPanel(interaction.guild), ephemeral=True)


@bot.tree.command(name="pular_etapa", description="Avança uma etapa do fluxo para testar as telas do ticket.")
@app_commands.guild_only()
async def pular_etapa(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message(
            "Este comando só pode ser usado dentro de um servidor.", ephemeral=True
        )

    cfg = get_config(interaction.guild.id)
    if not is_admin_member(interaction.user, cfg):
        return await interaction.response.send_message(
            "Somente administradores autorizados podem usar este comando de teste.",
            ephemeral=True
        )

    channel_id = interaction.channel.id
    data = negotiations.get(channel_id)
    if not data or not data.get("workflow_message"):
        return await interaction.response.send_message(
            "Este canal não possui um fluxo de intermediação ativo.", ephemeral=True
        )

    stage = data.get("stage")
    if stage == "add_participant":
        data["stage"] = "roles"
        return await update_workflow_message(interaction, role_layout(channel_id))
    elif stage == "roles":
        # Em modo de visualização, a mesma conta é usada como participante fictício.
        data["payer"] = interaction.user.id
        data["receiver"] = interaction.user.id
        data["stage"] = "item"
        new_view = item_prompt_layout(channel_id)
    elif stage in ("item", "item_confirm"):
        data["item"] = "Produto de demonstração"
        data["stage"] = "amount"
        return await update_workflow_message(interaction, amount_prompt_layout(channel_id))
    elif stage in ("amount", "amount_confirm"):
        data["amount"] = "R$ 100,00"
        await interaction.response.defer()
        await clear_stage_messages(interaction.channel, data)
        summary_message = await interaction.channel.send(view=summary_layout(channel_id))
        confirmation_message = await interaction.channel.send(view=confirmation_layout(channel_id))
        data["stage"] = "review"
        data["summary_message"] = summary_message
        data["workflow_message"] = confirmation_message
        await track_stage_message(data, summary_message)
        await track_stage_message(data, confirmation_message)
        return
    elif stage == "review":
        return await update_workflow_message(interaction, confirmation_layout(channel_id))
    elif stage == "finished":
        return await interaction.response.send_message(
            "Esta etapa antiga foi concluída. Abra uma nova negociação para testar o novo fluxo.", ephemeral=True
        )
    elif stage == "confirmed":
        return await interaction.response.send_message("A negociação já foi confirmada.", ephemeral=True)
    else:
        return await interaction.response.send_message(
            "Não foi possível identificar a etapa atual deste ticket.", ephemeral=True
        )

    await replace_workflow_message(interaction, new_view)


@bot.tree.command(name="fechar_ticket", description="Finaliza o atendimento atual.")
@app_commands.guild_only()
async def fechar_ticket(interaction: discord.Interaction):
    await close_ticket(interaction)

@bot.tree.command(name="status_tickets", description="Mostra o estado da configuração do sistema.")
@app_commands.guild_only()
async def status_tickets(interaction: discord.Interaction):
    cfg = get_config(interaction.guild.id)
    if not isinstance(interaction.user, discord.Member) or not is_admin_member(interaction.user, cfg):
        return await interaction.response.send_message("Você não tem permissão para consultar esta configuração.", ephemeral=True)
    view = layout(
        md(f"## {em('an_engrenagem')}Status Do Sistema"),
        md("> Confira a configuração atual do Middleman:"),
        discord.ui.Separator(),
        md(config_summary(interaction.guild, cfg)),
        timeout=120
    )
    await interaction.response.send_message(view=view, ephemeral=True)


_persistent_views_registered = False


@bot.event
async def on_ready():
    global _persistent_views_registered
    init_database()
    # Views persistentes: os custom_id permitem que os botões continuem funcionando após reiniciar.
    if not _persistent_views_registered:
        bot.add_view(PublicTicketPanel())
        bot.add_view(MiddlemanRequestPanel())
        bot.add_view(TicketControlView())
        _persistent_views_registered = True
    try:
        # Apaga comandos antigos registrados como específicos do servidor.
        # Os comandos atuais ficam registrados apenas globalmente, evitando duplicatas.
        for guild in bot.guilds:
            bot.tree.clear_commands(guild=guild)
            await bot.tree.sync(guild=guild)
        synced = await bot.tree.sync()
        log.info("Comandos globais sincronizados (registro único): %s", len(synced))
    except Exception:
        log.exception("Falha ao sincronizar comandos de aplicação.")
    log.info("Bot conectado como %s (ID: %s)", bot.user, bot.user.id)


@bot.event
async def on_guild_join(guild: discord.Guild):
    ensure_config(guild.id)


@bot.event
async def on_guild_channel_delete(channel):
    if isinstance(channel, discord.TextChannel):
        remove_ticket(channel.id)
        await payments.on_channel_deleted(channel.id)
        deleted_data = negotiations.pop(channel.id, None)
        if deleted_data and deleted_data.get("inactivity_task"):
            deleted_data["inactivity_task"].cancel()
    # Se um canal configurado for apagado, limpa a referência inválida.
    cfg = get_config(channel.guild.id)
    for field in ("panel_channel_id", "ticket_category_id", "log_channel_id", "public_log_channel_id"):
        if cfg[field] == channel.id:
            update_config(channel.guild.id, field, None)


# ============================================================
# INICIALIZAÇÃO
# ============================================================
def main():
    if not TOKEN:
        raise SystemExit(
            "Token não configurado. Na Discloud, crie a variável "
            "DISCORD_TOKEN com o token do bot (ou use BOT_TOKEN/TOKEN)."
        )

    init_database()
    log.info("Iniciando o Middleman...")
    log.info("Banco SQLite: %s", DATABASE)
    try:
        bot.run(TOKEN, log_handler=None)
    except discord.LoginFailure:
        raise SystemExit(
            "Token inválido. Confira o valor da variável DISCORD_TOKEN na Discloud."
        )
    except KeyboardInterrupt:
        log.info("Bot encerrado manualmente.")


if __name__ == "__main__":
    main()
