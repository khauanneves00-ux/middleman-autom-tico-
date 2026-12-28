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
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from urllib.parse import urlparse
from typing import Optional
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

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
ACCENT_COLOR = 0x9D00FF  # Roxo solicitado.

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
        columns = [row[1] for row in conn.execute("PRAGMA table_info(open_tickets)").fetchall()]
        if "ticket_code" not in columns:
            conn.execute("ALTER TABLE open_tickets ADD COLUMN ticket_code TEXT")


def ensure_config(guild_id: int):
    with db_connect() as conn:
        conn.execute("INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)", (guild_id,))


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

# ============================================================
# BOT E PERMISSÕES
# ============================================================
intents = discord.Intents.default()
intents.guilds = True
intents.message_content = True  # Ative também Message Content Intent no Developer Portal.

bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)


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
        "## Configuração atual\n"
        f"**Canal do painel:** {panel.mention if panel else '`Não configurado`'}\n"
        f"**Categoria dos atendimentos:** {category.name if isinstance(category, discord.CategoryChannel) else '`Não configurada`'}\n"
        f"**Logs privadas (suporte):** {logs.mention if logs else '`Não configurado`'}\n"
        f"**Logs públicas (concluídas):** {public_logs.mention if public_logs else '`Não configurado`'}\n"
        f"**Equipe de atendimento:** {', '.join(staff) if staff else '`Nenhum cargo definido`'}\n"
        f"**Administradores do sistema:** {', '.join(admins) if admins else '`Somente administradores do servidor`'}\n"
        f"**Limite por usuário:** `{config['ticket_limit']}` atendimento(s) aberto(s)"
    )

# ============================================================
# VIEWS COMPONENTS V2
# ============================================================
class CloseTicketButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Finalizar atendimento", style=discord.ButtonStyle.secondary, custom_id="intermediacao:close_ticket")

    async def callback(self, interaction: discord.Interaction):
        await close_ticket(interaction)


class ConfigButton(discord.ui.Button):
    def __init__(self, label, custom_id, style=discord.ButtonStyle.secondary):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, custom_id=custom_id)

    async def callback(self, interaction: discord.Interaction):
        await self.view.handle_config_action(interaction, self.custom_id)


class PublicTicketPanel(discord.ui.LayoutView):
    """Primeira mensagem pública: informações do serviço e consulta de taxas."""
    def __init__(self, guild_id=None):
        super().__init__(timeout=None)
        cfg = get_config(guild_id) if guild_id else None
        title = cfg["middleman_panel_title"] if cfg else "Central de Middleman"
        description = cfg["middleman_panel_description"] if cfg else "Negocie com mais segurança usando nosso serviço de Middleman. Nossa equipe acompanha a intermediação do início ao fim."
        banner_url = (cfg["middleman_panel_banner_url"] or "").strip() if cfg else ""
        thumbnail_url = (cfg["middleman_panel_thumbnail_url"] or "").strip() if cfg else ""
        panel_items = []
        if banner_url:
            panel_items.append(discord.ui.MediaGallery(
                discord.MediaGalleryItem(media=banner_url, description="Banner do painel Middleman")
            ))
        panel_items.append(discord.ui.TextDisplay(f"# {discord.utils.escape_markdown(title)}"))
        panel_items.append(discord.ui.Separator())
        if thumbnail_url:
            panel_items.append(discord.ui.Section(
                discord.ui.TextDisplay(description),
                accessory=discord.ui.Thumbnail(thumbnail_url, description="Imagem de perfil do Middleman")
            ))
        else:
            panel_items.append(discord.ui.TextDisplay(description))
        panel_items.extend([
            discord.ui.Separator(),
            discord.ui.TextDisplay("Consulte os termos, as regras e as taxas antes de iniciar sua solicitação."),
            discord.ui.ActionRow(
                PublicInfoButton("Termos", "middleman:terms"),
                PublicInfoButton("Regras", "middleman:rules"),
                PublicInfoButton("Taxas", "middleman:fees")
            )
        ])
        container = discord.ui.Container(*panel_items, accent_color=ACCENT_COLOR)
        self.add_item(container)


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
            discord.SelectOption(label="Middleman Pix", value="pix", description="Abrir uma solicitação de Middleman Pix"),
            discord.SelectOption(label="Middleman Trade (indisponível)", value="trade", description="Essa modalidade será lançada futuramente")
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
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("# Solicitar Middleman"),
            discord.ui.Separator(),
            discord.ui.TextDisplay("Escolha abaixo a modalidade desejada para iniciar seu atendimento."),
            discord.ui.ActionRow(MiddlemanRequestSelect()),
            accent_color=ACCENT_COLOR
        ))


def middleman_info_view(title: str, content: str, banner_url: str = "", thumbnail_url: str = ""):
    """Cria a visualização V2 de termos, regras ou taxas com imagens próprias."""
    items = []
    if banner_url:
        items.append(discord.ui.MediaGallery(
            discord.MediaGalleryItem(media=banner_url, description=f"Banner - {title}")
        ))
    items.append(discord.ui.TextDisplay(f"# {discord.utils.escape_markdown(title)}"))
    items.append(discord.ui.Separator())
    if thumbnail_url:
        items.append(discord.ui.Section(
            discord.ui.TextDisplay(content or " "),
            accessory=discord.ui.Thumbnail(thumbnail_url, description=f"Imagem - {title}")
        ))
    else:
        items.append(discord.ui.TextDisplay(content or " "))
    view = discord.ui.LayoutView(timeout=180)
    view.add_item(discord.ui.Container(*items, accent_color=ACCENT_COLOR))
    return view


class PublicInfoButton(discord.ui.Button):
    def __init__(self, label, custom_id):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, custom_id=custom_id)

    async def callback(self, interaction: discord.Interaction):
        cfg = get_config(interaction.guild.id)
        if self.custom_id.endswith(":terms"):
            title = cfg["middleman_terms_title"] or "Termos do Middleman"
            content = cfg["middleman_terms"]
            banner = cfg["middleman_terms_banner_url"]
            thumbnail = cfg["middleman_terms_thumbnail_url"]
        elif self.custom_id.endswith(":rules"):
            title = cfg["middleman_rules_title"] or "Regras do Middleman"
            content = cfg["middleman_rules"]
            banner = cfg["middleman_rules_banner_url"]
            thumbnail = cfg["middleman_rules_thumbnail_url"]
        else:
            title = cfg["middleman_fees_title"] or "Taxas do Middleman"
            content = cfg["middleman_fees_description"] or "As informações sobre as taxas ainda não foram configuradas."
            banner = cfg["middleman_fees_banner_url"]
            thumbnail = cfg["middleman_fees_thumbnail_url"]
        await interaction.response.send_message(
            view=middleman_info_view(title, content, banner, thumbnail), ephemeral=True
        )

class TicketControlView(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=None)
        container = discord.ui.Container(
            discord.ui.TextDisplay("# Atendimento aberto"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "Descreva sua solicitação abaixo. Um membro da equipe será avisado e poderá assumir seu atendimento.\n\n"
                "Quando tudo estiver resolvido, utilize o botão **Finalizar atendimento**."
            ),
            discord.ui.ActionRow(CloseTicketButton()),
            accent_color=ACCENT_COLOR
        )
        self.add_item(container)


class MiddlemanInactivityModal(discord.ui.Modal, title="Inatividade dos tickets Middleman"):
    minutes = discord.ui.TextInput(
        label="Minutos sem atividade para fechar",
        placeholder="Ex.: 5",
        min_length=1,
        max_length=4,
        required=True
    )

    def __init__(self, guild_id, dashboard_message=None):
        super().__init__()
        self.guild_id = guild_id
        self.dashboard_message = dashboard_message
        cfg = get_config(guild_id)
        self.minutes.default = str(int(cfg["middleman_inactivity_minutes"] or 5))

    async def on_submit(self, interaction: discord.Interaction):
        try:
            value = int(str(self.minutes.value).strip())
            if not 1 <= value <= 1440:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message(
                "Informe um número inteiro entre 1 e 1440 minutos.", ephemeral=True
            )
        update_config(self.guild_id, "middleman_inactivity_minutes", value)
        await interaction.response.send_message(
            f"Tempo de inatividade atualizado para **{value} minuto(s)**.", ephemeral=True
        )
        if self.dashboard_message:
            try:
                await self.dashboard_message.edit(view=ConfigDashboard(interaction.guild))
            except discord.HTTPException:
                pass


class ConfigDashboard(discord.ui.LayoutView):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=600)
        config = get_config(guild.id)
        container = discord.ui.Container(
            discord.ui.TextDisplay("# Painel administrativo — Tickets Middleman"),
            discord.ui.TextDisplay("Configure os canais, cargos, limites e o tempo de inatividade dos tickets Middleman. As alterações são salvas automaticamente."),
            discord.ui.Separator(),
            discord.ui.TextDisplay(config_summary(guild, config)),
            discord.ui.Separator(),
            discord.ui.TextDisplay("### Canais e publicação"),
            discord.ui.ActionRow(
                ConfigButton("Canal do painel", "cfg:panel_channel"),
                ConfigButton("Categoria", "cfg:category"),
                ConfigButton("Logs privadas", "cfg:logs"),
                ConfigButton("Logs públicas", "cfg:public_logs")
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay("### Equipe e segurança"),
            discord.ui.ActionRow(
                ConfigButton("Cargos atendentes", "cfg:staff"),
                ConfigButton("Cargos administradores", "cfg:admins"),
                ConfigButton("Limite por usuário", "cfg:limit")
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay("### Inatividade dos tickets Middleman"),
            discord.ui.TextDisplay(f"Tempo atual sem atividade: **{int(config['middleman_inactivity_minutes'] or 5)} minuto(s)**. O fechamento automático só funciona até a confirmação dos dois participantes."),
            discord.ui.ActionRow(
                ConfigButton("Configurar inatividade", "cfg:inactivity")
            ),
            accent_color=ACCENT_COLOR
        )
        self.add_item(container)

    async def handle_config_action(self, interaction: discord.Interaction, custom_id: str):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("Este painel só funciona dentro de um servidor.", ephemeral=True)
        cfg = get_config(interaction.guild.id)
        if not is_admin_member(interaction.user, cfg):
            return await interaction.response.send_message("Você não tem permissão para administrar este sistema.", ephemeral=True)
        if custom_id == "cfg:panel_channel":
            return await interaction.response.send_message(view=PanelChannelSelectView(interaction.message), ephemeral=True)
        if custom_id == "cfg:category":
            return await interaction.response.send_message(view=CategorySelectView(interaction.message), ephemeral=True)
        if custom_id == "cfg:logs":
            return await interaction.response.send_message(view=LogChannelSelectView(interaction.message), ephemeral=True)
        if custom_id == "cfg:public_logs":
            return await interaction.response.send_message(view=PublicLogChannelSelectView(), ephemeral=True)
        if custom_id == "cfg:staff":
            return await interaction.response.send_message(view=StaffRoleSelectView(interaction.message), ephemeral=True)
        if custom_id == "cfg:admins":
            return await interaction.response.send_message(view=AdminRoleSelectView(interaction.message), ephemeral=True)
        if custom_id == "cfg:limit":
            return await interaction.response.send_modal(TicketLimitModal(interaction.message))
        if custom_id == "cfg:inactivity":
            return await interaction.response.send_modal(MiddlemanInactivityModal(interaction.guild.id, interaction.message))


class MiddlemanConfigButton(discord.ui.Button):
    def __init__(self, label, custom_id):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, custom_id=custom_id)

    async def callback(self, interaction: discord.Interaction):
        await self.view.handle_action(interaction, self.custom_id)


class MiddlemanConfigDashboard(discord.ui.LayoutView):
    def __init__(self, guild: discord.Guild):
        super().__init__(timeout=600)
        cfg = get_config(guild.id)
        rules = get_middleman_fee_rules(guild.id)
        if rules:
            fee_lines = []
            for rule in rules[:8]:
                fee = f"R$ {money_text(rule['value'])}" if rule["type"] == "fixed" else f"{rule['value']}%"
                fee_lines.append(f"• R$ {money_text(rule['min'])} a R$ {money_text(rule['max'])}: {fee}")
            fee_summary = "\n".join(fee_lines)
        else:
            fee_summary = "Nenhuma faixa configurada."
        container = discord.ui.Container(
            discord.ui.TextDisplay("# Painel administrativo | Middleman"),
            discord.ui.TextDisplay("Configure o conteúdo e a aparência de cada painel. Cada seção possui título, descrição, banner e imagem de perfil."),
            discord.ui.Separator(),
            discord.ui.TextDisplay("### Faixas de taxas configuradas\n" + fee_summary),
            discord.ui.ActionRow(
                MiddlemanConfigButton("Adicionar taxa fixa", "mmfee:add:fixed"),
                MiddlemanConfigButton("Adicionar taxa percentual", "mmfee:add:percent"),
                MiddlemanConfigButton("Limpar faixas", "mmfee:clear")
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay("### Configurações dos painéis"),
            discord.ui.ActionRow(
                MiddlemanConfigButton("Painel principal", "mmpanel:edit:main"),
                MiddlemanConfigButton("Editar termos", "mmpanel:edit:terms")
            ),
            discord.ui.ActionRow(
                MiddlemanConfigButton("Editar regras", "mmpanel:edit:rules"),
                MiddlemanConfigButton("Editar taxas", "mmpanel:edit:fees")
            ),
            discord.ui.Separator(),
            discord.ui.ActionRow(
                MiddlemanConfigButton("Publicar painéis", "mmpanel:publish")
            ),
            accent_color=ACCENT_COLOR
        )
        self.add_item(container)

    async def handle_action(self, interaction, custom_id):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("Este painel só funciona dentro de um servidor.", ephemeral=True)
        cfg = get_config(interaction.guild.id)
        if not is_admin_member(interaction.user, cfg):
            return await interaction.response.send_message("Somente administradores autorizados podem alterar estas configurações.", ephemeral=True)
        if custom_id.startswith("mmfee:"):
            if custom_id == "mmfee:clear":
                update_config(interaction.guild.id, "middleman_fee_rules", "[]")
                update_config(interaction.guild.id, "middleman_fee_value", 0)
                await interaction.response.edit_message(view=MiddlemanConfigDashboard(interaction.guild))
                return
            kind = custom_id.rsplit(":", 1)[1]
            return await interaction.response.send_modal(MiddlemanFeeRangeModal(kind, dashboard_message=interaction.message))
        if custom_id == "mmpanel:publish":
            return await publish_middleman_panel(interaction)
        section = custom_id.rsplit(":", 1)[-1]
        if custom_id.startswith("mmpanel:edit:") and section in {"main", "terms", "rules", "fees"}:
            return await interaction.response.send_modal(MiddlemanSectionModal(section, cfg, interaction.message))
        return await interaction.response.send_message("Ação de configuração não reconhecida. Tente novamente.", ephemeral=True)


class MiddlemanSectionModal(discord.ui.Modal):
    """Editor completo e independente de cada painel: título, texto, banner e miniatura."""
    SECTION_FIELDS = {
        "main": ("middleman_panel_title", "middleman_panel_description", "middleman_panel_banner_url", "middleman_panel_thumbnail_url", "Painel principal"),
        "terms": ("middleman_terms_title", "middleman_terms", "middleman_terms_banner_url", "middleman_terms_thumbnail_url", "Termos"),
        "rules": ("middleman_rules_title", "middleman_rules", "middleman_rules_banner_url", "middleman_rules_thumbnail_url", "Regras"),
        "fees": ("middleman_fees_title", "middleman_fees_description", "middleman_fees_banner_url", "middleman_fees_thumbnail_url", "Taxas")
    }

    def __init__(self, section: str, cfg, dashboard_message=None):
        title_field, description_field, banner_field, thumbnail_field, label = self.SECTION_FIELDS[section]
        super().__init__(title=f"Configurar {label}"[:45], timeout=300)
        self.section = section
        self.dashboard_message = dashboard_message
        self.title_input = discord.ui.TextInput(
            label="Título", default=(cfg[title_field] or "")[:100] or None,
            placeholder="Título exibido nessa mensagem", required=True, max_length=100
        )
        self.description_input = discord.ui.TextInput(
            label="Descrição / conteúdo", style=discord.TextStyle.paragraph,
            default=(cfg[description_field] or "")[:4000] or None,
            placeholder="Texto exibido nessa mensagem", required=False, max_length=4000
        )
        self.banner_input = discord.ui.TextInput(
            label="URL do banner (opcional)", default=(cfg[banner_field] or "")[:500] or None,
            placeholder="Link HTTPS direto da imagem; vazio remove", required=False, max_length=500
        )
        self.thumbnail_input = discord.ui.TextInput(
            label="URL da imagem de perfil (opcional)", default=(cfg[thumbnail_field] or "")[:500] or None,
            placeholder="Link HTTPS direto da imagem; vazio remove", required=False, max_length=500
        )
        for item in (self.title_input, self.description_input, self.banner_input, self.thumbnail_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        if not interaction.guild:
            return await interaction.response.send_message("Este formulário só pode ser utilizado dentro de um servidor.", ephemeral=True)
        title_field, description_field, banner_field, thumbnail_field, label = self.SECTION_FIELDS[self.section]
        title = str(self.title_input.value).strip()
        description = str(self.description_input.value).strip()
        banner = str(self.banner_input.value).strip()
        thumbnail = str(self.thumbnail_input.value).strip()
        if not title:
            return await interaction.response.send_message("O título não pode ficar vazio.", ephemeral=True)
        for image_url in (banner, thumbnail):
            if image_url:
                parsed = urlparse(image_url)
                if parsed.scheme != "https" or not parsed.netloc:
                    return await interaction.response.send_message("As imagens precisam usar links HTTPS válidos.", ephemeral=True)
        try:
            update_config(interaction.guild.id, title_field, title)
            update_config(interaction.guild.id, description_field, description)
            update_config(interaction.guild.id, banner_field, banner)
            update_config(interaction.guild.id, thumbnail_field, thumbnail)
        except Exception:
            log.exception("Falha ao salvar a configuração da seção Middleman.")
            return await interaction.response.send_message("Ocorreu um erro ao salvar. Tente novamente.", ephemeral=True)

        await interaction.response.send_message(f"Configuração de {label.lower()} salva com sucesso.", ephemeral=True)
        if self.dashboard_message is not None:
            try:
                await self.dashboard_message.edit(view=MiddlemanConfigDashboard(interaction.guild))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.exception("Não foi possível atualizar visualmente o painel administrativo.")
        await refresh_middleman_public_panel(interaction.guild)


class MiddlemanFeeRangeModal(discord.ui.Modal):
    def __init__(self, fee_type, dashboard_message=None):
        super().__init__(title="Nova faixa de taxa fixa" if fee_type == "fixed" else "Nova faixa percentual")
        self.fee_type = fee_type
        self.dashboard_message = dashboard_message
        self.minimum = discord.ui.TextInput(label="Valor mínimo (R$)", placeholder="Ex.: 0,00", max_length=16)
        self.maximum = discord.ui.TextInput(label="Valor máximo (R$)", placeholder="Ex.: 100,00", max_length=16)
        self.fee = discord.ui.TextInput(label="Taxa em reais" if fee_type == "fixed" else "Porcentagem (%)", placeholder="Ex.: 2,50" if fee_type == "fixed" else "Ex.: 5", max_length=16)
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
            await interaction.response.send_message(
                "Taxa adicionada com sucesso.",
                ephemeral=True
            )
        except (ValueError, InvalidOperation):
            await interaction.response.send_message("Valores inválidos. Informe números válidos e um valor máximo maior que o mínimo.", ephemeral=True)


class PanelChannelSelectView(discord.ui.LayoutView):
    def __init__(self, dashboard_message=None):
        super().__init__(timeout=180)
        self.dashboard_message = dashboard_message
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Escolha o canal do painel",
            channel_types=[discord.ChannelType.text],
            min_values=1, max_values=1
        )
        self.channel_select.callback = self.selected
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("## **Canal do painel público**\nSelecione um canal de texto abaixo:"),
            discord.ui.ActionRow(self.channel_select), accent_color=ACCENT_COLOR
        ))

    async def selected(self, interaction: discord.Interaction):
        if not interaction.guild or not self.channel_select.values:
            return await interaction.response.send_message(
                "Não foi possível identificar o canal selecionado. Tente novamente.",
                ephemeral=True
            )

        selected = self.channel_select.values[0]
        channel_id = getattr(selected, "id", None)
        channel = interaction.guild.get_channel(channel_id) if channel_id else None

        if channel is None and channel_id:
            try:
                channel = await interaction.guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None

        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message(
                "Selecione um canal de texto válido deste servidor.",
                ephemeral=True
            )

        update_config(interaction.guild.id, "panel_channel_id", channel.id)
        await interaction.response.send_message(
            f"Canal do painel definido para {channel.mention}.",
            ephemeral=True
        )
        # O painel administrativo é ephemeral; reabra /configurar_tickets para ver a configuração atualizada.


class CategorySelectView(discord.ui.LayoutView):
    def __init__(self, dashboard_message=None):
        super().__init__(timeout=180)
        self.dashboard_message = dashboard_message
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Escolha a categoria",
            channel_types=[discord.ChannelType.category],
            min_values=1, max_values=1
        )
        self.channel_select.callback = self.selected
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("## **Categoria dos atendimentos**\nSelecione a categoria abaixo:"),
            discord.ui.ActionRow(self.channel_select), accent_color=ACCENT_COLOR
        ))

    async def selected(self, interaction: discord.Interaction):
        if not interaction.guild or not self.channel_select.values:
            return await interaction.response.send_message(
                "Não foi possível identificar a categoria selecionada. Tente novamente.",
                ephemeral=True
            )

        selected = self.channel_select.values[0]
        category_id = getattr(selected, "id", None)
        category = interaction.guild.get_channel(category_id) if category_id else None

        if category is None and category_id:
            try:
                category = await interaction.guild.fetch_channel(category_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                category = None

        if not isinstance(category, discord.CategoryChannel):
            return await interaction.response.send_message(
                "Selecione uma categoria válida deste servidor.",
                ephemeral=True
            )

        update_config(interaction.guild.id, "ticket_category_id", category.id)
        await interaction.response.send_message(
            f"Categoria definida para **{category.name}**.",
            ephemeral=True
        )
        # O painel administrativo é ephemeral; reabra /configurar_tickets para ver a configuração atualizada.


class LogChannelSelectView(discord.ui.LayoutView):
    def __init__(self, dashboard_message=None):
        super().__init__(timeout=180)
        self.dashboard_message = dashboard_message
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Escolha o canal de logs",
            channel_types=[discord.ChannelType.text],
            min_values=1, max_values=1
        )
        self.channel_select.callback = self.selected
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("## **Canal de registros**\nSelecione um canal de texto abaixo:"),
            discord.ui.ActionRow(self.channel_select), accent_color=ACCENT_COLOR
        ))

    async def selected(self, interaction: discord.Interaction):
        if not interaction.guild or not self.channel_select.values:
            return await interaction.response.send_message(
                "Não foi possível identificar o canal selecionado. Tente novamente.",
                ephemeral=True
            )

        selected = self.channel_select.values[0]
        channel_id = getattr(selected, "id", None)
        channel = interaction.guild.get_channel(channel_id) if channel_id else None

        if channel is None and channel_id:
            try:
                channel = await interaction.guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None

        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message(
                "Selecione um canal de texto válido deste servidor.",
                ephemeral=True
            )

        update_config(interaction.guild.id, "log_channel_id", channel.id)
        await interaction.response.send_message(
            f"Canal de logs definido para {channel.mention}.",
            ephemeral=True
        )
        # O painel administrativo é ephemeral; reabra /configurar_tickets para ver a configuração atualizada.


class PublicLogChannelSelectView(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=180)
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Escolha o canal das logs públicas",
            channel_types=[discord.ChannelType.text], min_values=1, max_values=1
        )
        self.channel_select.callback = self.selected
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("## **Canal de logs públicas**\nAs conclusões das negociações serão publicadas aqui, sem o código privado do ticket."),
            discord.ui.ActionRow(self.channel_select), accent_color=ACCENT_COLOR
        ))

    async def selected(self, interaction: discord.Interaction):
        if not interaction.guild or not self.channel_select.values:
            return await interaction.response.send_message("Selecione um canal de texto válido.", ephemeral=True)
        selected = self.channel_select.values[0]
        channel = interaction.guild.get_channel(getattr(selected, "id", 0))
        if channel is None:
            try:
                channel = await interaction.guild.fetch_channel(selected.id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message("Selecione um canal de texto válido deste servidor.", ephemeral=True)
        update_config(interaction.guild.id, "public_log_channel_id", channel.id)
        await interaction.response.send_message(f"Canal de logs públicas definido para {channel.mention}.", ephemeral=True)


class StaffRoleSelectView(discord.ui.LayoutView):
    def __init__(self, dashboard_message=None):
        super().__init__(timeout=180)
        self.dashboard_message = dashboard_message
        self.role_select = discord.ui.RoleSelect(placeholder="Selecione os cargos atendentes", min_values=0, max_values=10)
        self.role_select.callback = self.selected
        self.add_item(discord.ui.Container(discord.ui.TextDisplay("## **Cargos autorizados a atender**\nSelecione um ou mais cargos:"), discord.ui.ActionRow(self.role_select), accent_color=ACCENT_COLOR))

    async def selected(self, interaction: discord.Interaction):
        value = ",".join(str(role.id) for role in self.role_select.values)
        update_config(interaction.guild.id, "staff_role_ids", value)
        await interaction.response.send_message("Cargos de atendimento atualizados.", ephemeral=True)
        # O painel administrativo é ephemeral; reabra /configurar_tickets para ver a configuração atualizada.


class AdminRoleSelectView(discord.ui.LayoutView):
    def __init__(self, dashboard_message=None):
        super().__init__(timeout=180)
        self.dashboard_message = dashboard_message
        self.role_select = discord.ui.RoleSelect(placeholder="Selecione os cargos administradores", min_values=0, max_values=10)
        self.role_select.callback = self.selected
        self.add_item(discord.ui.Container(discord.ui.TextDisplay("## **Cargos autorizados a administrar**\nSelecione um ou mais cargos:"), discord.ui.ActionRow(self.role_select), accent_color=ACCENT_COLOR))

    async def selected(self, interaction: discord.Interaction):
        value = ",".join(str(role.id) for role in self.role_select.values)
        update_config(interaction.guild.id, "admin_role_ids", value)
        await interaction.response.send_message("Cargos administradores atualizados. Administradores do servidor continuam autorizados.", ephemeral=True)
        # O painel administrativo é ephemeral; reabra /configurar_tickets para ver a configuração atualizada.


class TicketLimitModal(discord.ui.Modal, title="Limite de atendimentos por usuário"):
    def __init__(self, dashboard_message=None):
        super().__init__()
        self.dashboard_message = dashboard_message

    limit = discord.ui.TextInput(
        label="Quantidade máxima de atendimentos abertos",
        placeholder="Exemplo: 1",
        default="1",
        min_length=1,
        max_length=2
    )

    async def on_submit(self, interaction: discord.Interaction):
        try:
            value = int(str(self.limit.value).strip())
            if value < 1 or value > 10:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message("Informe um número inteiro entre 1 e 10.", ephemeral=True)
        update_config(interaction.guild.id, "ticket_limit", value)
        await interaction.response.send_message(f"Limite atualizado: **{value}** atendimento(s) aberto(s) por usuário.", ephemeral=True)
        # O painel administrativo é ephemeral; reabra /configurar_tickets para ver a configuração atualizada.



# ============================================================
# FLUXO DE INTERMEDIAÇÃO - DISCORD COMPONENTS V2
# ============================================================
negotiations = {}

INACTIVITY_STAGES = {
    "add_participant", "transition_participant_added", "roles", "transition_item",
    "item", "transition_amount", "amount", "transition_review", "review"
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
                    "Ticket Middleman fechado por inatividade",
                    f"O ticket foi fechado automaticamente após {int(cfg['middleman_inactivity_minutes'] or 5)} minuto(s) sem atividade, antes da confirmação dos dois participantes.\n**Canal:** {channel.name}\n**Código:** `{ticket_code}`"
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
                "Ticket fechado por inatividade",
                "Este ticket foi fechado automaticamente porque não houve atividade dentro do prazo configurado, antes da confirmação dos dois participantes."
            )
        )
    except discord.HTTPException:
        pass
    remove_ticket(channel.id)
    negotiations.pop(channel.id, None)
    try:
        await channel.delete(reason=f"Ticket Middleman {ticket_code} fechado por inatividade")
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Não foi possível excluir o ticket inativo %s.", ticket_code)


def v2_title(text):
    return discord.ui.TextDisplay(f"## **{text}**")

def v2_footer(text):
    return discord.ui.TextDisplay(f"-# > {text}")


def log_components_view(title, description=None, sections=None, footer=None):
    """Monta registros e recibos usando exclusivamente Discord Components V2."""
    view = discord.ui.LayoutView(timeout=None)
    components = [v2_title(title)]
    if description:
        components.extend([discord.ui.Separator(), discord.ui.TextDisplay(description)])
    section_text = "\n\n".join(
        f"**{heading}**\n{value}" for heading, value in (sections or [])
    )
    if section_text:
        components.extend([discord.ui.Separator(), discord.ui.TextDisplay(section_text[:3900])])
    if footer:
        components.extend([discord.ui.Separator(), v2_footer(footer)])
    view.add_item(discord.ui.Container(*components, accent_color=ACCENT_COLOR))
    return view

def add_participant_view(ticket_code=None):
    view = discord.ui.LayoutView(timeout=3600)
    select = discord.ui.UserSelect(
        placeholder="Selecione a outra pessoa da negociação",
        min_values=1,
        max_values=1
    )
    select.callback = participant_selected
    add_id_button = AddParticipantByIdButton("Adicionar por ID", "middleman:add_id")
    view.add_item(discord.ui.Container(
        v2_title("Adicionar participante"),
        discord.ui.Separator(),
        discord.ui.TextDisplay(
            "Adicione a outra pessoa que participará da negociação. "
            "Você pode selecioná-la pelo menu abaixo ou informar o ID do usuário."
        ),
        discord.ui.ActionRow(select),
        discord.ui.ActionRow(add_id_button),
        accent_color=ACCENT_COLOR
    ))
    return view

def role_layout(channel_id):
    data = negotiations[channel_id]
    payer = f"<@{data['payer']}>" if data["payer"] else "Aguardando seleção"
    receiver = f"<@{data['receiver']}>" if data["receiver"] else "Aguardando seleção"
    view = discord.ui.LayoutView(timeout=3600)
    view.add_item(discord.ui.Container(
        v2_title(" Solicitação de Middleman 1/2"),
        discord.ui.TextDisplay(
            "Selecione as respectivas funções dos participantes na negociação:\n\n"
            f"* **Pagador:** {payer}\n"
            f"* **Recebedor:** {receiver}"
        ),
        discord.ui.TextDisplay(
            "> Certifique-se de selecionar corretamente as funções para evitar erros durante a intermediação."
        ),
        discord.ui.ActionRow(
            MiddlemanRoleButton(channel_id, "payer", "Sou o pagador"),
            MiddlemanRoleButton(channel_id, "receiver", "Sou o recebedor")
        ),
        accent_color=ACCENT_COLOR
    ))
    return view

def transaction_details_layout(channel_id):
    data = negotiations[channel_id]
    item = data["item"] or "Aguardando o recebedor informar o item"
    amount = data["amount"] or "Aguardando o pagador informar o valor"
    view = discord.ui.LayoutView(timeout=3600)
    view.add_item(discord.ui.Container(
        v2_title(" Solicitação de Middleman 2/2"),
        discord.ui.TextDisplay(
            "Informe o item envolvido e o valor total da transação:\n\n"
            f"* **Item:** {discord.utils.escape_markdown(item)}\n"
            f"* **Valor:** {discord.utils.escape_markdown(format_brl_display(amount))}"
        ),
        discord.ui.TextDisplay(
            "> Certifique-se de selecionar corretamente as funções para evitar erros durante a intermediação."
        ),
        accent_color=ACCENT_COLOR
    ))
    return view


def item_prompt_layout(channel_id):
    data = negotiations[channel_id]
    view = discord.ui.LayoutView(timeout=3600)
    view.add_item(discord.ui.Container(
        v2_title("Informar item da negociação"),
        discord.ui.TextDisplay(
            f"<@{data['receiver']}> Informe abaixo qual é o item/produto que será vendido na negociação."
        ),
        accent_color=ACCENT_COLOR
    ))
    return view


def amount_prompt_layout(channel_id):
    data = negotiations[channel_id]
    view = discord.ui.LayoutView(timeout=3600)
    view.add_item(discord.ui.Container(
        v2_title("Informar valor da negociação"),
        discord.ui.TextDisplay(
            f"<@{data['payer']}> Informe abaixo o valor total da transação."
        ),
        accent_color=ACCENT_COLOR
    ))
    return view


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


def summary_layout(channel_id, include_actions=False):
    """Resumo somente informativo; a confirmação fica em uma mensagem separada."""
    d = negotiations[channel_id]
    guild_id = get_ticket(channel_id)["guild_id"]
    fee_decimal, fee_label, _net_label = calculate_middleman_fee(guild_id, d["amount"])
    base = parse_money_decimal(d["amount"])
    total_due = (base + fee_decimal).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(
        v2_title("Resumo do serviço"),
        discord.ui.Separator(),
        discord.ui.TextDisplay(
            "### Dados da negociação\n"
            f"**Pagador:** <@{d['payer']}>\n"
            f"**Recebedor:** <@{d['receiver']}>\n"
            f"**Item/Produto:** {discord.utils.escape_markdown(str(d['item']))}\n"
            f"**Valor informado:** {discord.utils.escape_markdown(format_brl_display(d['amount']))}"
        ),
        discord.ui.Separator(),
        discord.ui.TextDisplay(
            "### Resumo do serviço\n"
            f"**Taxa do Middleman:** {fee_label}\n"
            f"**Total da cobrança (valor + taxa):** R$ {money_text(total_due)}"
        ),
        accent_color=ACCENT_COLOR
    ))
    return view


def confirmation_layout(channel_id, mention_text=None, include_actions=True):
    """Mensagem independente para confirmação individual do pagador e recebedor."""
    d = negotiations[channel_id]
    confirmed = d.setdefault("attendance_confirmed", set())
    payer_ok = d["payer"] in confirmed
    receiver_ok = d["receiver"] in confirmed
    components = [
        v2_title("Confirme para prosseguir com o pagamento"),
        discord.ui.Separator(),
        discord.ui.TextDisplay(
            "Os dois participantes precisam confirmar os dados da negociação para prosseguir.\n\n"
            f"{'✅' if payer_ok else '❌'} **Pagador:** <@{d['payer']}>\n"
            f"{'✅' if receiver_ok else '❌'} **Recebedor:** <@{d['receiver']}>\n\n"
            f"**Confirmações:** {int(payer_ok) + int(receiver_ok)}/2"
        ),
    ]
    if include_actions:
        components.extend([
            discord.ui.Separator(),
            v2_footer("A próxima etapa será iniciada somente depois das duas confirmações."),
            discord.ui.ActionRow(
                WorkflowActionButton(channel_id, "confirm_attendance", "Confirmar"),
                WorkflowActionButton(channel_id, "cancel_attendance", "Cancelar")
            )
        ])
    else:
        components.extend([
            discord.ui.Separator(),
            v2_footer("Os dois participantes confirmaram. Aguardando a implementação da próxima etapa.")
        ])
    view = discord.ui.LayoutView(timeout=3600 if include_actions else None)
    view.add_item(discord.ui.Container(*components, accent_color=ACCENT_COLOR))
    return view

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
    view = discord.ui.LayoutView(timeout=30)
    view.add_item(discord.ui.Container(
        v2_title("Participante adicionado"),
        discord.ui.Separator(),
        discord.ui.TextDisplay(f"{member.mention} foi adicionado ao ticket de Middleman."),
        accent_color=ACCENT_COLOR
    ))
    return view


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

class AddByIdModal(discord.ui.Modal, title="Adicionar participante por ID"):
    user_id = discord.ui.TextInput(
        label="ID do usuário",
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
        super().__init__(label=label, custom_id=custom_id, style=discord.ButtonStyle.secondary)

    async def callback(self, interaction):
        data = negotiations.get(interaction.channel.id)
        if data and data.get("stage") in INACTIVITY_STAGES:
            mark_ticket_activity(data)
        await interaction.response.send_modal(AddByIdModal())

class MiddlemanRoleButton(discord.ui.Button):
    def __init__(self, channel_id, role, label):
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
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
                    "O pagador e o recebedor precisam ser pessoas diferentes.", ephemeral=True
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

class WorkflowActionButton(discord.ui.Button):
    def __init__(self, channel_id, action, label):
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.channel_id = channel_id
        self.action = action

    async def callback(self, interaction):
        data = negotiations.get(self.channel_id)
        if not data:
            return await interaction.response.send_message("Esta negociação não está mais ativa.", ephemeral=True)
        mark_ticket_activity(data)

        if interaction.user.id not in (data["payer"], data["receiver"]):
            return await interaction.response.send_message(
                "Somente o pagador e o recebedor podem confirmar ou cancelar.", ephemeral=True
            )

        if data.get("stage") != "review":
            return await interaction.response.send_message(
                "Esta confirmação não está mais ativa.", ephemeral=True
            )

        if self.action == "cancel_attendance":
            data["stage"] = "cancelled"
            view = discord.ui.LayoutView(timeout=None)
            view.add_item(discord.ui.Container(
                v2_title("Solicitação cancelada"),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    f"A solicitação foi cancelada por <@{interaction.user.id}>."
                ),
                accent_color=ACCENT_COLOR
            ))
            await update_workflow_message(interaction, view)
            return

        if self.action == "confirm_attendance":
            confirmation_lock = data.setdefault("confirmation_lock", asyncio.Lock())
            async with confirmation_lock:
                if data.get("stage") != "review":
                    return await interaction.response.send_message(
                        "Esta etapa já foi concluída. Aguarde a próxima etapa.", ephemeral=True
                    )
                confirmed = data.setdefault("attendance_confirmed", set())
                if interaction.user.id in confirmed:
                    return await interaction.response.send_message(
                        "Sua confirmação já foi registrada.", ephemeral=True
                    )
                confirmed.add(interaction.user.id)
                participants = {data["payer"], data["receiver"]}
                all_confirmed = participants.issubset(confirmed)
                if all_confirmed:
                    data["stage"] = "confirmed"
                await interaction.response.edit_message(
                    view=confirmation_layout(self.channel_id, include_actions=not all_confirmed)
                )
                if all_confirmed:
                    cfg = get_config(interaction.guild.id)
                    await send_log(
                        interaction.guild, cfg,
                        f"**Status:** Os dois participantes confirmaram a solicitação\n"
                        f"**Canal:** {interaction.channel.mention}\n"
                        f"**Pagador:** <@{data['payer']}> (`{data['payer']}`)\n"
                        f"**Recebedor:** <@{data['receiver']}> (`{data['receiver']}`)\n"
                        f"**Item:** {data['item']}\n**Valor:** {format_brl_display(data['amount'])}",
                        ticket_code=data.get("ticket_code"), title="Confirmação do Middleman concluída"
                    )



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
                        data["item"] = item[:500]
                        data["stage"] = "transition_amount"
                        await clear_stage_messages(message.channel, data)
                        details_msg = await send_stage_message_once(
                            message.channel, data, "amount_details",
                            view=transaction_details_layout(message.channel.id)
                        )
                        new_prompt = await send_stage_message_once(
                            message.channel, data, "amount_prompt",
                            view=amount_prompt_layout(message.channel.id)
                        )
                        data["stage"] = "amount"
                        data["details_message"] = details_msg
                        data["workflow_message"] = new_prompt
                        data["prompt_messages"] = [new_prompt]
                        await track_stage_message(data, details_msg)
                        await track_stage_message(data, new_prompt)
                elif data["stage"] == "amount" and message.author.id == data["payer"]:
                    amount = message.content.strip()
                    if amount:
                        data["amount"] = amount[:100]
                        data["stage"] = "transition_review"
                        await clear_stage_messages(message.channel, data)
                        new_summary = await send_stage_message_once(
                            message.channel, data, "review_summary",
                            view=summary_layout(message.channel.id)
                        )
                        data["summary_message"] = new_summary
                        confirmation_message = await send_stage_message_once(
                            message.channel, data, "review_confirmation",
                            view=confirmation_layout(message.channel.id)
                        )
                        data["stage"] = "review"
                        data["workflow_message"] = confirmation_message
                        await track_stage_message(data, new_summary)
                        await track_stage_message(data, confirmation_message)

    await bot.process_commands(message)

# ============================================================
# FLUXOS DE ATENDIMENTO
# ============================================================
async def publish_middleman_panel(interaction: discord.Interaction):
    cfg = get_config(interaction.guild.id)
    channel_id = cfg["panel_channel_id"]
    if not channel_id:
        return await interaction.response.send_message("Configure primeiro o canal do painel em /configurar_tickets.", ephemeral=True)
    channel = interaction.guild.get_channel(channel_id)
    if channel is None:
        try:
            channel = await interaction.guild.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            channel = None
    if not isinstance(channel, discord.TextChannel):
        return await interaction.response.send_message("O canal do painel não está disponível. Revise /configurar_tickets.", ephemeral=True)
    public_panel_message = await channel.send(view=PublicTicketPanel(interaction.guild.id))
    update_config(interaction.guild.id, "middleman_panel_message_id", public_panel_message.id)
    await channel.send(view=MiddlemanRequestPanel())
    await interaction.response.send_message(f"Os dois painéis de Middleman foram publicados em {channel.mention}.", ephemeral=True)


async def publish_panel(interaction: discord.Interaction):
    cfg = get_config(interaction.guild.id)
    channel_id = cfg["panel_channel_id"]
    category_id = cfg["ticket_category_id"]
    if not channel_id or not category_id:
        return await interaction.response.send_message(
            "Antes de publicar, configure o **canal do painel** e a **categoria dos atendimentos**.", ephemeral=True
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
        return await interaction.response.send_message(f"Você já atingiu seu limite de **{limit}** atendimento(s) aberto(s).", ephemeral=True)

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
            f'<span>{escaped_label} · abrir imagem</span></a>'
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
                    f'<span class="file-icon">↗</span><span><strong>{filename}</strong>'
                    f'<small>{size_label} · abrir arquivo</small></span></a>'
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
            f"<p><b>Pagador:</b> {html.escape(str(data.get('payer') or 'Não definido'))}</p>"
            f"<p><b>Recebedor:</b> {html.escape(str(data.get('receiver') or 'Não definido'))}</p>"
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
:root{{--accent:#{ACCENT_COLOR:06X};--bg:#111015;--panel:#1b1821;--panel-2:#24202c;--border:#383141;--text:#f2eef7;--muted:#aaa2b5;}}
*{{box-sizing:border-box}}
body{{font-family:Inter,Arial,sans-serif;background:var(--bg);color:var(--text);margin:0;padding:clamp(12px,3vw,30px);line-height:1.5}}
main{{max-width:1050px;margin:0 auto}}
header{{background:linear-gradient(135deg,#292033,#1d1925);border:1px solid var(--border);border-left:5px solid var(--accent);padding:22px;border-radius:14px;margin-bottom:22px;box-shadow:0 8px 28px #0003}}
h1{{font-size:clamp(22px,4vw,30px);margin:0 0 8px}}
header p{{margin:5px 0;color:#ded5e8;overflow-wrap:anywhere}}
.messages{{display:flex;flex-direction:column;gap:12px}}
.message{{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:15px;min-width:0;box-shadow:0 3px 12px #0002}}
.meta{{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;color:var(--muted);font-size:12px;margin-bottom:12px}}
.author{{display:flex;align-items:center;gap:9px;min-width:0;color:#d9b9ff}}
.author strong{{overflow-wrap:anywhere}}
.avatar{{width:30px;height:30px;border-radius:50%;object-fit:cover;flex:0 0 30px;background:var(--panel-2)}}
.avatar-fallback{{display:grid;place-items:center;color:var(--muted)}}
.content{{white-space:pre-wrap;overflow-wrap:anywhere}}
.muted{{color:var(--muted);font-style:italic}}
.embed,.component-content{{background:var(--panel-2);border-left:3px solid var(--accent);padding:12px;margin:10px 0;border-radius:7px;overflow-wrap:anywhere}}
.embed-title{{display:block;margin-bottom:5px}}
.embed-field{{margin-top:9px}}
.embed-field strong{{color:#d9b9ff}}
.embed-link a,.attachment-link{{color:#c9a1ff}}
.image-gallery{{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,220px),1fr));gap:10px;margin-top:12px}}
.image-card{{display:flex;flex-direction:column;gap:7px;min-width:0;padding:8px;background:#17141c;border:1px solid var(--border);border-radius:10px;color:#cdb4e8;text-decoration:none;font-size:12px;overflow:hidden}}
.image-card img{{display:block;width:100%;height:190px;object-fit:contain;background:#0d0c10;border-radius:6px}}
.image-card:hover{{border-color:var(--accent)}}
.thumbnail-card{{max-width:260px}}
.thumbnail-card img{{height:130px}}
.file-list{{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,240px),1fr));gap:8px;margin-top:12px}}
.file-card{{display:flex;align-items:center;gap:10px;min-width:0;padding:10px;background:var(--panel-2);border:1px solid var(--border);border-radius:9px;color:var(--text);text-decoration:none}}
.file-card:hover{{border-color:var(--accent)}}
.file-icon{{font-size:20px;color:#d9b9ff}}
.file-card strong,.file-card small{{display:block;overflow-wrap:anywhere}}
.file-card small{{color:var(--muted);font-size:11px;margin-top:2px}}
@media(max-width:560px){{.message{{padding:12px}}.meta{{align-items:flex-start}}.image-card img{{height:160px}}}}
</style>
</head>
<body><main>
<header>
<h1>Transcript do atendimento</h1>
<p><b>Código:</b> {html.escape(ticket_code)}</p>
<p><b>Canal:</b> {html.escape(channel.name)} · <b>ID:</b> {channel.id}</p>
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
    participants_text = " **e** ".join(f"<@{uid}>" for uid in participant_ids)

    try:
        # Gera o transcript completo do ticket para anexar à log privada.
        transcript_buffer, transcript_name = await create_ticket_transcript(
            channel, ticket_code, interaction.user, data
        )
        private_log_view = log_components_view(
            " Informações do Middleman.",
            (
                "**(Privada)**\n"
                "Confira as informações privadas do atendimento de Middleman via PIX.\n"
                f"- **Item/Produto:** {item[:700]}\n"
                f"- **Duração do ticket:** {duration_text}\n"
                f"- **ID do Ticket:** `{channel.id}`\n\n"
                "**Informações de pagamento.\n"
                "(Pagamentos)**\n"
                f"- **Taxa do MM:** {calculate_middleman_fee(interaction.guild.id, amount)[1]}\n"
                f"- **Valor após a taxa:** {calculate_middleman_fee(interaction.guild.id, amount)[2]}\n"
                "- **Recebedor:**\n\n"
                "**Informações adicionais.**\n"
                "**(Conflitos)**\n"
                "- **Disputa:**\n"
                "- **Atendente:**\n"
                "- **Status:**"
            ),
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
            " Middleman de PIX finalizado!",
            (
                "> Uma intermediação de PIX foi concluída com sucesso, confira as informações abaixo:\n"
                f"- **Participantes:** {participants_text}\n"
                f"- **Valor: {format_brl_display(amount)[:900]}**\n"
                f"- **Horário:** {finished_time_text}"
            ),
        )
        try:
            await public_channel.send(view=public_log_view)
        except discord.HTTPException:
            log.exception("Não foi possível publicar a log pública do atendimento %s.", ticket_code)

    # Envia o recibo privado ao criador do ticket e aos participantes.
    receipt_sections = [
        ("Item", item[:900]),
        ("Valor", format_brl_display(amount)[:900]),
        ("Código do atendimento", f"`{ticket_code}`"),
    ]
    for label, uid in (("Pagador", payer_id), ("Recebedor", receiver_id)):
        if uid:
            member = interaction.guild.get_member(uid)
            display = member.name if member else "Usuário Discord"
            receipt_sections.append((label, f"{display}\nID: `{uid}`"))
    receipt_view = log_components_view(
        "Atendimento concluído com sucesso",
        "O registro da sua negociação foi finalizado. Guarde o código abaixo caso precise entrar em contato com o suporte.",
        receipt_sections,)
    for uid in participants:
        try:
            user = interaction.guild.get_member(uid) or await bot.fetch_user(uid)
            await user.send(view=receipt_view)
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            log.info("Não foi possível enviar recibo por DM ao usuário %s.", uid)

    await interaction.followup.send("Atendimento finalizado. Transcript arquivado na log privada e recibos enviados quando as DMs permitem.", ephemeral=True)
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


async def send_log(guild: discord.Guild, cfg, message: str, ticket_code=None, title="Registro do sistema"):
    log_id = cfg["log_channel_id"]
    if not log_id:
        return
    channel = guild.get_channel(log_id)
    if isinstance(channel, discord.TextChannel):
        try:
            sections = []
            if ticket_code:
                sections.append(("Código do atendimento", f"`{ticket_code}`"))
            view = log_components_view(
                title,
                message[:3500],
                sections,)
            await channel.send(view=view)
        except discord.HTTPException:
            log.exception("Não foi possível enviar registro ao canal de logs.")

# ============================================================
# COMANDOS E EVENTOS
# ============================================================
@bot.tree.command(name="configurar_tickets", description="Abre o painel de configuração do sistema de atendimentos.")
@app_commands.guild_only()
async def configurar_tickets(interaction: discord.Interaction):
    cfg = get_config(interaction.guild.id)
    if not isinstance(interaction.user, discord.Member) or not is_admin_member(interaction.user, cfg):
        return await interaction.response.send_message("Somente administradores autorizados podem usar este comando.", ephemeral=True)
    await interaction.response.send_message(view=ConfigDashboard(interaction.guild), ephemeral=True)




@bot.tree.command(name="configurar_middleman", description="Abre o painel de taxas e publicação do Middleman.")
@app_commands.guild_only()
async def configurar_middleman(interaction: discord.Interaction):
    cfg = get_config(interaction.guild.id)
    if not isinstance(interaction.user, discord.Member) or not is_admin_member(interaction.user, cfg):
        return await interaction.response.send_message("Somente administradores autorizados podem usar este comando.", ephemeral=True)
    await interaction.response.send_message(view=MiddlemanConfigDashboard(interaction.guild), ephemeral=True)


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
    elif stage == "item":
        data["item"] = "Produto de demonstração"
        data["stage"] = "amount"
        return await update_workflow_message(interaction, amount_prompt_layout(channel_id))
    elif stage == "amount":
        data["amount"] = "R$ 100,00 (valor de demonstração)"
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
        return await update_workflow_message(interaction, confirmation_layout(channel_id, include_actions=False))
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
    view = discord.ui.LayoutView(timeout=120)
    view.add_item(discord.ui.Container(
        discord.ui.TextDisplay("# Status do sistema"),
        discord.ui.Separator(),
        discord.ui.TextDisplay(config_summary(interaction.guild, cfg)),
        accent_color=ACCENT_COLOR
    ))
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
