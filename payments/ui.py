"""Telas e comandos do Discord para pagamentos, carteira, saques, disputas e painel financeiro.

AMBIENTE DE SIMULAÇÃO: nada aqui fala com banco ou gateway. O estado vem sempre do banco, então
os botões das mensagens do ticket continuam funcionando após reiniciar.
"""
import asyncio
import io
import logging
import os
import time
from datetime import datetime
from pathlib import Path

import discord
import segno
from discord import app_commands

import emojis_config
import premium

from collapsible import Collapsible

from .db import Database
from .money import brl, parse_cents
from .service import PIX_KEY_TYPES, PaymentError, PaymentService
from .simulado import SimulatedGateway

log = logging.getLogger("pagamentos")

SIM = "AMBIENTE DE SIMULAÇÃO"
PURPLE, RED = 0x9D00FF, 0xE74C3C
STATUS = {
    "pending": ("Aguardando pagamento", PURPLE),
    "paid": ("Aprovado", PURPLE),
    "delivered": ("Entregue, aguardando o comprador", PURPLE),
    "released": ("Concluída", PURPLE),
    "disputed": ("Em disputa", RED),
    "refunded": ("Reembolsado", RED),
    "cancelled": ("Cancelada", RED),
}
WITHDRAWAL_STATUS = {"pending": "Aguardando processamento", "paid": "Concluído"}
KEY_LABELS = {"cpf": "CPF", "cnpj": "CNPJ", "email": "E-mail", "phone": "Telefone", "evp": "Chave aleatória"}
NO_PING = discord.AllowedMentions.none()
COMMANDS = []

service: PaymentService | None = None
guild_id_enabled = 0  # 0 = todos os servidores
bot = None
core = None  # funções do main.py: get_config, is_admin_member, role_ids_to_list, get_ticket, calculate_middleman_fee
_sync_locks: dict[int, asyncio.Lock] = {}
SUPPORT_COOLDOWN = 300  # segundos entre chamados de suporte por negociação
_support_calls: dict[int, float] = {}


# ============================================================
# INTEGRAÇÃO COM O BOT
# ============================================================
def enabled(guild_id):
    return service is not None and guild_id is not None and guild_id_enabled in (0, guild_id)


def simulation_path(database_path):
    """Banco separado: saldo fictício nunca se mistura com o banco principal do bot."""
    path = Path(database_path)
    return os.getenv("SIMULATION_DATABASE_PATH", "").strip() or str(path.with_name(f"{path.stem}-simulacao.db"))


async def setup(discord_bot, helpers, database_path):
    """Liga o ambiente de simulação. PAYMENTS_GUILD_ID (opcional) restringe a um servidor."""
    global service, guild_id_enabled, bot, core
    bot, core = discord_bot, helpers
    guild = os.getenv("PAYMENTS_GUILD_ID", "").strip()
    if guild and not guild.isdigit():
        log.error("PAYMENTS_GUILD_ID inválido; pagamentos desligados.")
        return
    service = PaymentService(Database(simulation_path(database_path)), SimulatedGateway())
    guild_id_enabled = int(guild or 0)
    bot.add_dynamic_items(PayButton)
    for command in COMMANDS:
        bot.tree.add_command(command)
    bot._payments_task = asyncio.create_task(resend_loop())
    log.warning("Pagamentos em %s. Nenhum dinheiro real é movimentado.", SIM)


async def resend_loop():
    """Reenvia o que não saiu (Discord fora do ar, reinício) e disputas ainda não avisadas."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            for row in service.db.all(
                    "SELECT id FROM transactions WHERE (status IN ('paid','released','refunded','disputed')"
                    " AND COALESCE(announced,'') != status) OR id IN (SELECT transaction_id FROM disputes WHERE notified=0)"
                    " LIMIT 20"):
                await sync(row["id"])
        except Exception:
            log.exception("Falha ao reenviar avisos.")
        await asyncio.sleep(60)


def blocks_close(channel_id):
    return service is not None and service.holds_money(channel_id)


def on_ticket_closed(channel_id):
    if service:
        service.cancel_unpaid(channel_id)


async def on_channel_deleted(channel_id):
    if service:
        service.freeze_orphan(channel_id)
        for row in service.db.all("SELECT DISTINCT transaction_id FROM disputes WHERE notified=0"):
            await sync(row["transaction_id"])


async def on_confirmed(channel, data):
    """Chamado quando comprador e vendedor confirmam a negociação. True se o painel de pagamento saiu."""
    if not channel.guild or not enabled(channel.guild.id):
        return
    price = parse_cents(data["amount"])
    if price is None:
        return
    fee = core["calculate_middleman_fee"](channel.guild.id, data["amount"])[0]
    try:
        tx_id = service.open_negotiation(
            guild_id=channel.guild.id, channel_id=channel.id, ticket_code=data["ticket_code"],
            buyer_id=data["payer"], seller_id=data["receiver"], product=str(data["item"])[:500],
            price_cents=price, mm_fee_cents=int(fee * 100))
    except PaymentError as exc:
        return await channel.send(view=notice("Cobrança Não Disponível", str(exc), RED))
    await sync(tx_id)
    return bool(service.tx(tx_id)["message_id"])


# ============================================================
# TELAS DO TICKET
# ============================================================
def text(value):
    return discord.ui.TextDisplay(value)


def icon(name):
    return premium.EMOJIS.get(name)


def box(*items, colour=PURPLE, timeout=None, ref=None, mark=False):
    """mark=True (carteira, saques e equipe) mostra o aviso de simulação e o código."""
    view = discord.ui.LayoutView(timeout=timeout)
    if mark:
        items = (text(f"-# {SIM}" + (f" · {ref}" if ref else "")), *items)
    view.add_item(discord.ui.Container(*items, accent_colour=discord.Colour(colour)))
    return view


def quote(body):
    """Descrição como citação ("> "); campos em lista ficam como estão."""
    return "\n".join(line if not line or line.startswith("* ") else f"> {line}" for line in body.split("\n"))


def notice(title, body=None, colour=PURPLE, ref=None, buttons=(), timeout=None, mark=False):
    """Mensagem padrão: título curto, no máximo uma linha de descrição e os botões."""
    items = [text(f"# {title}" + (f"\n{quote(body[:3800])}" if body else ""))]
    if buttons:
        items.append(discord.ui.ActionRow(*buttons))
    return box(*items, colour=colour, ref=ref, timeout=timeout, mark=mark)


def safe(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))


def stamp(iso):
    return f"<t:{int(datetime.fromisoformat(iso).timestamp())}:R>"


def charge_view(row):
    """Mensagem original do pagamento; é editada conforme o estado muda."""
    ref = row["ticket_code"]
    paid = row["status"] in ("paid", "delivered", "released")
    label, colour = ("Pago", PURPLE) if paid else STATUS[row["status"]]
    if row["status"] == "pending":
        label = "Pendente"
    items = [text(
        f"# {premium.title_text('pagamento')}Pagamento do Middleman\n"
        f"> <@{row['buyer_id']}>, confira abaixo as informações referentes à intermediação e realize o pagamento "
        "para dar continuidade ao atendimento.\n\n"
        f"* **Valor Total:** {brl(row['total_cents'])}\n* **Status:** {label}")]
    if row["status"] == "pending":
        items += [discord.ui.ActionRow(PayButton("qr", row["id"]), PayButton("copy", row["id"])),
                  discord.ui.ActionRow(PayButton("check", row["id"]))]
    return box(*items, colour=colour, ref=ref)


# 10, 11 e 12: uma única mensagem com três caixas, enviada quando o pagamento é confirmado.
def delivery_view(row):
    view = box(text(
        f"# {premium.title_text('sucesso')}Pagamento Efetuado com Sucesso\n"
        f"> <@{row['seller_id']}>, o pagamento foi confirmado e o valor já está retido pela intermediação. "
        "Você já pode prosseguir com a entrega do item negociado."), ref=row["ticket_code"])
    view.add_item(discord.ui.Container(text(
        f"# {premium.title_text('protocolos')}Protocolos de Segurança\n"
        "> Para garantir a segurança da negociação e facilitar a resolução de possíveis conflitos, siga "
        "atentamente as orientações abaixo:"),
        Collapsible("Ver orientações de segurança",
        "* **Negociação:** Todas as etapas devem ocorrer exclusivamente dentro do Ticket de Middleman, garantindo o "
        "registro das informações e evitando possíveis divergências entre as partes.\n"
        "* **Comprovação da Entrega:** Registre a entrega do produto ou o fornecimento das informações de acesso. "
        "Essas evidências poderão ser utilizadas pela equipe para analisar e solucionar eventuais problemas.\n"
        "* **Compartilhamento de Informações Pessoais:** Não compartilhe CPF, dados bancários, números de telefone, "
        "nomes completos ou outras informações sensíveis com a outra parte, evitando possíveis conflitos, ameaças "
        "ou tentativas de coação. Todas as transações são realizadas diretamente pelo bot, dispensando a "
        "exposição de dados pessoais ou bancários entre os participantes e reduzindo o risco de vazamento de "
        "informações sigilosas."), accent_colour=discord.Colour(PURPLE)))
    view.add_item(discord.ui.Container(
        text(f"# {premium.title_text('andamento')}Atendimento em Andamento\n"
             "> Após a conclusão da entrega do item, selecione a opção correspondente para dar continuidade ao "
             "atendimento:"),
        Collapsible("Ver o que cada opção faz",
             "* **Liberar Dinheiro:** Confirme a conclusão da negociação para liberar o pagamento ao vendedor.\n"
             "* **Abrir Disputa:** Utilize esta opção caso ocorra alguma divergência ou problema durante a "
             "negociação.\n"
             "* **Solicitar Suporte:** Contate a equipe de suporte para obter assistência durante o atendimento."),
        discord.ui.ActionRow(PayButton("confirm", row["id"]), PayButton("dispute", row["id"]),
                             PayButton("support", row["id"])),
        accent_colour=discord.Colour(PURPLE)))
    return view


def flow_view(row, phase):
    """Segunda mensagem do ticket: pede a entrega e depois vira o resultado, sem botões antigos."""
    if phase == "paid":
        return delivery_view(row)
    if phase == "released":
        return notice("Negociação Concluída", f"{release_reason(row)} O saldo está disponível para o vendedor.",
                      PURPLE, row["ticket_code"])
    if phase == "disputed":
        return notice("Em Disputa", "O saldo fica bloqueado até a decisão da equipe.", RED, row["ticket_code"])
    return notice("Negociação Reembolsada", "O valor não será repassado ao vendedor.", RED, row["ticket_code"])


BUTTONS = {  # ação -> (rótulo, estilo, emoji)
    "qr": ("QR Code", discord.ButtonStyle.secondary, "qr"),
    "copy": ("Copiar PIX", discord.ButtonStyle.primary, "copiar_pix"),
    "check": ("Verificar Pagamento", discord.ButtonStyle.secondary, "verificar_pagamento"),
    "deliver": ("Entreguei", discord.ButtonStyle.secondary, "pp_ticket"),
    "confirm": ("Liberar Dinheiro", discord.ButtonStyle.success, "liberar"),
    "confirm_yes": ("Sim, recebi", discord.ButtonStyle.danger, "pp_confirmar"),
    "dispute": ("Abrir Disputa", discord.ButtonStyle.danger, "disputa"),
    "support": ("Solicitar Suporte", discord.ButtonStyle.secondary, "suporte"),
}


class PayButton(discord.ui.DynamicItem[discord.ui.Button], template=r"mmpay:(?P<action>[a-z_]+):(?P<tx>[0-9]+)"):
    def __init__(self, action, tx_id):
        label, style, emoji = BUTTONS[action]
        super().__init__(discord.ui.Button(label=label, style=style, emoji=(premium.button_emoji(emoji) if emoji in emojis_config.BOTOES else icon(emoji)),
                                           custom_id=f"mmpay:{action}:{tx_id}"))
        self.action, self.tx_id = action, tx_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], int(match["tx"]))

    async def callback(self, interaction):
        try:
            await handle_button(interaction, self.action, self.tx_id)
        except PaymentError as exc:
            await reply(interaction, str(exc))


async def reply(interaction, content, **kwargs):
    if getattr(interaction, "command", None):  # comandos de carteira e equipe; botões do ticket ficam sem aviso
        content = f"-# {SIM}\n{content}"
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(content, ephemeral=True, **kwargs)


async def handle_button(interaction, action, tx_id):
    row = service.tx(tx_id) if service else None
    # O id vem do botão: confere que a transação é deste servidor e deste ticket.
    if not row or row["guild_id"] != interaction.guild_id or row["channel_id"] != interaction.channel_id:
        raise PaymentError("Esta cobrança não pertence a este ticket.")
    user = interaction.user.id
    is_party = user in (row["buyer_id"], row["seller_id"])
    cfg = core["get_config"](interaction.guild_id)
    if not is_party and not core["is_admin_member"](interaction.user, cfg):
        raise PaymentError("Somente os participantes desta negociação podem usar este botão.")

    if action == "qr":
        if row["status"] != "pending":
            raise PaymentError("Esta cobrança não está mais aberta.")
        image = io.BytesIO()
        segno.make(row["pix_code"]).save(image, kind="png", scale=8, border=4)
        image.seek(0)
        return await reply(interaction, f"QR Code · {brl(row['total_cents'])}",
                           file=discord.File(image, filename="qrcode-pix.png"))
    if action == "copy":
        if row["status"] != "pending":
            raise PaymentError("Esta cobrança não está mais aberta.")
        return await reply(interaction, f"```\n{row['pix_code']}\n```")
    if action == "check":
        label = {"pending": "Pendente", "paid": "Pago", "delivered": "Pago", "released": "Pago"}.get(
            row["status"], STATUS[row["status"]][0])
        await reply(interaction, f"Status: {label}.")
        return await sync(tx_id)  # só relê o estado salvo; o clique nunca confirma pagamento
    if action == "support":
        if not is_party:
            raise PaymentError("Somente o comprador ou o vendedor podem solicitar suporte.")
        return await request_support(interaction, cfg, row)
    if action == "deliver":
        service.mark_delivered(tx_id, user)
        await interaction.response.send_message(view=notice(
            "Produto Entregue", f"<@{row['buyer_id']}>, confirme o recebimento."))
        return await sync(tx_id)
    if action == "confirm":
        if user != row["buyer_id"]:
            raise PaymentError("Somente o comprador desta negociação pode confirmar o recebimento.")
        if row["status"] not in ("paid", "delivered"):
            raise PaymentError("Esta negociação não está aguardando a sua confirmação.")
        view = discord.ui.View(timeout=120)
        view.add_item(PayButton("confirm_yes", tx_id))
        return await reply(interaction, f"Liberar {brl(row['seller_cents'])} ao vendedor? Não dá para desfazer.",
                           view=view)
    if action == "confirm_yes":
        service.confirm_receipt(tx_id, user)
        await interaction.response.edit_message(content="Recebimento confirmado.", view=None)
        return await sync(tx_id)
    if action == "dispute":
        if not is_party:
            raise PaymentError("Somente o comprador ou o vendedor podem pedir análise.")
        return await interaction.response.send_modal(DisputeModal(tx_id))


async def request_support(interaction, cfg, row):
    """Chama no ticket os cargos de atendimento e administração configurados no painel."""
    roles = set(core["role_ids_to_list"](cfg["admin_role_ids"]) + core["role_ids_to_list"](cfg["staff_role_ids"]))
    if not roles:
        raise PaymentError("Nenhum cargo de atendimento está configurado. Avise um administrador do servidor.")
    wait = SUPPORT_COOLDOWN - (time.monotonic() - _support_calls.get(row["id"], -SUPPORT_COOLDOWN))
    if wait > 0:
        raise PaymentError("O suporte já foi chamado. Aguarde alguns minutos antes de chamar novamente.")
    _support_calls[row["id"]] = time.monotonic()
    await interaction.response.send_message(
        view=notice("Suporte Solicitado", f"{' '.join(f'<@&{r}>' for r in sorted(roles))}\n"
                    f"<@{interaction.user.id}> solicitou suporte neste atendimento.", ref=row["ticket_code"]),
        allowed_mentions=discord.AllowedMentions(
            everyone=False, users=False, roles=[discord.Object(r) for r in roles]))


class DisputeModal(discord.ui.Modal, title="Disputa"):
    reason = discord.ui.TextInput(label="O que aconteceu?", style=discord.TextStyle.paragraph,
                                  min_length=10, max_length=1000)

    def __init__(self, tx_id):
        super().__init__()
        self.tx_id = tx_id

    async def on_submit(self, interaction):
        try:
            service.open_dispute(self.tx_id, interaction.user.id, str(self.reason))
        except PaymentError as exc:
            return await reply(interaction, str(exc))
        await reply(interaction, "Análise aberta.")
        await sync(self.tx_id)


# ============================================================
# ATUALIZAÇÃO DAS MENSAGENS
# ============================================================
async def get_channel(channel_id):
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.HTTPException:
            return None
    return channel


async def sync(tx_id):
    """Deixa o Discord igual ao banco. Cada aviso é enviado uma única vez."""
    async with _sync_locks.setdefault(tx_id, asyncio.Lock()):
        row = service.tx(tx_id)
        if not row:
            return
        try:
            await notify_staff(row)
            channel = await get_channel(row["channel_id"])
            if channel is None:  # ticket apagado: nada a atualizar
                service.db.run("UPDATE transactions SET announced=status WHERE id=?", tx_id)
                return
            await show_charge(channel, row)
            phase = "paid" if row["status"] == "delivered" else row["status"]
            announced = row["announced"] or ""
            if phase in ("paid", "released", "disputed", "refunded") and phase != announced:
                await show_flow(channel, row, phase)
            service.db.run("UPDATE transactions SET announced=? WHERE id=?", phase, tx_id)
            if phase == "released" and announced != "released":
                await send_dm(row["seller_id"], notice(
                    "Negociação Concluída", f"{brl(row['seller_cents'])} disponível na sua carteira.", PURPLE,
                    row["ticket_code"]))
        except discord.HTTPException:
            log.exception("Não foi possível atualizar o ticket da transação %s.", tx_id)


def release_reason(row):
    move = service.db.one("SELECT actor_id FROM wallet_transactions WHERE ref_type='transaction' AND ref_id=?"
                          " AND kind='released'", str(row["id"]))
    if service.db.one("SELECT 1 FROM disputes WHERE transaction_id=? AND resolution='release'", row["id"]):
        return "Análise concluída."
    if move and move["actor_id"] != row["buyer_id"]:
        return "A entrega foi confirmada pela equipe."
    return "O recebimento foi confirmado."


async def show_charge(channel, row):
    if row["message_id"]:
        try:
            await channel.get_partial_message(row["message_id"]).edit(view=charge_view(row), allowed_mentions=NO_PING)
            return
        except discord.NotFound:
            pass
    message = await channel.send(view=charge_view(row), allowed_mentions=NO_PING)
    service.db.run("UPDATE transactions SET message_id=? WHERE id=?", message.id, row["id"])


async def show_flow(channel, row, phase):
    view = flow_view(row, phase)
    if row["flow_message_id"]:
        try:
            await channel.get_partial_message(row["flow_message_id"]).edit(view=view, allowed_mentions=NO_PING)
            return
        except discord.NotFound:
            pass
    message = await channel.send(view=view, allowed_mentions=NO_PING)
    service.db.run("UPDATE transactions SET flow_message_id=? WHERE id=?", message.id, row["id"])


async def send_dm(user_id, view):
    try:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
        await user.send(view=view)
        return True
    except discord.HTTPException:
        log.info("Não foi possível enviar mensagem privada ao usuário %s.", user_id)
        return False


async def notify_staff(row):
    """Avisa a equipe, no canal de logs privadas, sobre disputas novas."""
    pending = service.db.all("SELECT * FROM disputes WHERE transaction_id=? AND notified=0", row["id"])
    if not pending:
        return
    cfg = core["get_config"](row["guild_id"])
    channel = await get_channel(cfg["log_channel_id"]) if cfg["log_channel_id"] else None
    if channel is None:
        log.warning("Disputa da transação %s sem canal de logs privadas configurado.", row["id"])
        return
    roles = set(core["role_ids_to_list"](cfg["admin_role_ids"]) + core["role_ids_to_list"](cfg["staff_role_ids"]))
    for dispute in pending:
        title = "Ticket Apagado Com Valor Reservado" if dispute["origin"] == "system" else "Nova Disputa"
        view = notice(title, f"{' '.join(f'<@&{r}>' for r in roles)}\n"
                      f"<#{row['channel_id']}> · #{row['id']} · {brl(row['seller_cents'])}\n"
                      f"<@{row['buyer_id']}> → <@{row['seller_id']}>\n**Motivo:** {safe(dispute['reason'])}",
                      RED, row["ticket_code"], mark=True)
        await channel.send(view=view, allowed_mentions=discord.AllowedMentions(
            everyone=False, users=False, roles=[discord.Object(r) for r in roles]))
        service.db.run("UPDATE disputes SET notified=1 WHERE id=?", dispute["id"])


# ============================================================
# CARTEIRA E SAQUES
# ============================================================
def mask(key):
    return key[:3] + "•••" + key[-3:] if len(key) > 8 else "•••"


def wallet_view(user_id):
    wallet = service.wallet(user_id)
    kinds = {
        "payment_reserved": "Pagamento reservado", "released": "Saldo liberado", "refunded": "Reembolso",
        "withdraw_reserved": "Saque solicitado", "withdraw_paid": "Saque concluído",
    }
    lines = []
    for entry in service.statement(user_id, limit=5):
        deltas = [entry[k] for k in ("available_delta", "pending_delta", "withdrawing_delta")]
        value = next((d for d in deltas if d), 0)
        lines.append(f"* {stamp(entry['created_at'])} {kinds.get(entry['kind'], entry['kind'])}: {brl(value)}")
    withdrawals = [f"* #{w['id']} {brl(w['amount_cents'])}: {WITHDRAWAL_STATUS[w['status']]}" for w in service.db.all(
        "SELECT * FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 5", user_id)]
    body = (f"**Disponível:** {brl(wallet['available_cents'])}\n**Pendente:** {brl(wallet['pending_cents'])}\n"
            f"**Em saque:** {brl(wallet['withdrawing_cents'])}\n**Recebido:** {brl(wallet['received_cents'])}\n"
            f"**Sacado:** {brl(wallet['withdrawn_cents'])}")
    history = []
    if withdrawals:
        history.append("**Saques**\n" + "\n".join(withdrawals))
    if lines:
        history.append("**Histórico**\n" + "\n".join(lines))
    items = [text(f"## Carteira\n{body}")]
    if history:
        items += [discord.ui.Separator(), text("\n".join(history))]
    return box(*items, mark=True)


@app_commands.command(name="carteira", description="[SIMULAÇÃO] Consulta seu saldo e histórico de vendas.")
@app_commands.guild_only()
async def carteira(interaction: discord.Interaction):
    if not enabled(interaction.guild_id):
        return await reply(interaction, "Os pagamentos não estão ativos neste servidor.")
    await interaction.response.send_message(view=wallet_view(interaction.user.id), ephemeral=True)


@app_commands.command(name="sacar", description="[SIMULAÇÃO] Solicita um saque fictício do saldo disponível.")
@app_commands.guild_only()
@app_commands.describe(valor="Valor do saque, ex.: 35,00", tipo="Tipo da chave", chave="Chave PIX fictícia (não use a real)")
@app_commands.choices(tipo=[app_commands.Choice(name=KEY_LABELS[t], value=t) for t in PIX_KEY_TYPES])
async def sacar(interaction: discord.Interaction, valor: str, tipo: app_commands.Choice[str], chave: str):
    if not enabled(interaction.guild_id):
        return await reply(interaction, "Os pagamentos não estão ativos neste servidor.")
    cents = parse_cents(valor)
    if cents is None:
        return await reply(interaction, "Valor inválido. Exemplo: 50,00")
    try:
        quote = service.quote_withdrawal(interaction.guild_id, interaction.user.id, cents, chave, tipo.value)
    except PaymentError as exc:
        return await reply(interaction, str(exc))

    confirm = discord.ui.Button(label="Confirmar", style=discord.ButtonStyle.success, emoji=icon("pp_confirmar"))
    cancel = discord.ui.Button(label="Cancelar", style=discord.ButtonStyle.secondary)
    view = withdrawal_request(quote["amount_cents"], "Aguardando confirmação", buttons=[confirm, cancel])

    async def on_confirm(click):
        view.stop()
        try:
            row = service.request_withdrawal(quote)
        except PaymentError as exc:
            return await click.response.edit_message(view=notice("Saque Não Registrado", str(exc), RED, mark=True))
        await click.response.edit_message(view=withdrawal_request(
            row["amount_cents"], WITHDRAWAL_STATUS[row["status"]], ref=f"Saque #{row['id']}", mark=True))

    async def on_cancel(click):
        view.stop()
        await click.response.edit_message(view=notice("Saque Cancelado", mark=True))

    confirm.callback, cancel.callback = on_confirm, on_cancel
    await interaction.response.send_message(view=view, ephemeral=True)


def withdrawal_request(amount_cents, status, **kwargs):
    return notice("Solicitar Saque", f"* **Valor:** {brl(amount_cents)}\n* **Status:** {status}", **{"timeout": 120, "mark": True, **kwargs})


def withdrawal_notice(row):
    return notice("Saque Concluído", "Seu saque foi processado com sucesso.", PURPLE, f"Saque #{row['id']}", mark=True)


# ============================================================
# PAINEL FINANCEIRO (somente administradores)
# ============================================================
SECTIONS = {
    "resumo": "Resumo E Saldos", "negociacoes": "Negociações", "pagamentos": "Pagamentos", "saques": "Saques",
    "carteiras": "Carteiras", "historico": "Histórico Financeiro", "disputas": "Disputas",
    "problemas": "Pendências", "taxas": "Taxas Do Middleman",
}
PAGE = 10


def section_text(guild_id, section, page):
    db, offset = service.db, page * PAGE
    if section == "resumo":
        totals = db.one("SELECT COALESCE(SUM(available_cents),0) a, COALESCE(SUM(pending_cents),0) p,"
                        " COALESCE(SUM(withdrawing_cents),0) w FROM wallets")
        sales = db.one("SELECT COUNT(*) n, COALESCE(SUM(total_cents),0) t, COALESCE(SUM(mm_fee_cents),0) m"
                       " FROM transactions WHERE guild_id=? AND status='released'", guild_id)
        return (f"* **Pendente (aguardando compradores):** {brl(totals['p'])}\n* **Liberado e não sacado:** {brl(totals['a'])}\n"
                f"* **Em processamento de saque:** {brl(totals['w'])}\n"
                f"* **Negociações concluídas:** {sales['n']}, {brl(sales['t'])}\n* **Taxas do Middleman:** {brl(sales['m'])}")
    if section == "taxas":
        applied = [f"* #{r['id']} {r['ticket_code']}: {brl(r['mm_fee_cents'])} sobre {brl(r['price_cents'])}"
                   for r in db.all("SELECT * FROM transactions WHERE guild_id=? AND paid_at IS NOT NULL"
                                   " ORDER BY id DESC LIMIT ? OFFSET ?", guild_id, PAGE, offset)]
        return ("Para alterar, use Configurações > Valores E Taxas no /painel. Não há outras taxas.\n\n**Aplicadas**\n"
                + ("\n".join(applied) or "Nenhuma ainda."))
    if section in ("negociacoes", "pagamentos", "problemas"):
        where = {"negociacoes": "1", "pagamentos": "paid_at IS NOT NULL",
                 "problemas": "status IN ('pending','disputed')"}[section]
        lines = [f"* #{r['id']} {r['ticket_code']} <@{r['buyer_id']}> → <@{r['seller_id']}> {brl(r['total_cents'])}: "
                 f"{STATUS[r['status']][0]}"
                 for r in db.all(f"SELECT * FROM transactions WHERE guild_id=? AND {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                                 guild_id, PAGE, offset)]
        if section == "problemas" and page == 0:
            lines += [f"* Saque #{w['id']} <@{w['user_id']}> {brl(w['amount_cents'])}: aguardando" for w in db.all(
                "SELECT * FROM withdrawals WHERE guild_id=? AND status='pending'", guild_id)]
    elif section == "saques":
        lines = [f"* #{w['id']} <@{w['user_id']}> {brl(w['amount_cents'])} ({KEY_LABELS[w['pix_key_type']]} "
                 f"{safe(mask(w['pix_key']))}): {WITHDRAWAL_STATUS[w['status']]}" for w in db.all(
                     "SELECT * FROM withdrawals WHERE guild_id=? ORDER BY id DESC LIMIT ? OFFSET ?", guild_id, PAGE, offset)]
    elif section == "carteiras":
        lines = [f"* <@{w['user_id']}>: disponível {brl(w['available_cents'])}, pendente {brl(w['pending_cents'])}, "
                 f"sacado {brl(w['withdrawn_cents'])}" for w in db.all(
                     "SELECT * FROM wallets ORDER BY updated_at DESC LIMIT ? OFFSET ?", PAGE, offset)]
    elif section == "historico":
        lines = [f"* {stamp(e['created_at'])} <@{e['user_id']}> {e['kind']} ({e['ref_type']} #{e['ref_id']}): "
                 f"disp. {brl(e['available_delta'])}, pend. {brl(e['pending_delta'])}"
                 for e in db.all("SELECT * FROM wallet_transactions ORDER BY id DESC LIMIT ? OFFSET ?", PAGE, offset)]
    else:
        lines = [f"* Transação #{d['transaction_id']} ({d['origin']}, {stamp(d['created_at'])}): "
                 f"{'aberta' if d['status'] == 'open' else 'encerrada: ' + str(d['resolution'])}. {safe(d['reason'])[:150]}"
                 for d in db.all("SELECT d.* FROM disputes d JOIN transactions t ON t.id=d.transaction_id"
                                 " WHERE t.guild_id=? ORDER BY d.status, d.id DESC LIMIT ? OFFSET ?", guild_id, PAGE, offset)]
    return "\n".join(lines) or "Nada para mostrar."


class FinanceView(discord.ui.LayoutView):
    def __init__(self, guild_id, section="resumo", page=0):
        super().__init__(timeout=600)
        self.guild_id, self.section, self.page = guild_id, section, page
        select = discord.ui.Select(placeholder="Escolha a consulta", options=[
            discord.SelectOption(label=label, value=key, default=key == section) for key, label in SECTIONS.items()])

        async def chosen(interaction):
            await self.show(interaction, select.values[0])

        select.callback = chosen
        body = section_text(guild_id, section, page)[:3500]
        self.add_item(discord.ui.Container(
            text(f"-# {SIM}\n## {SECTIONS[section]}"), text(body), discord.ui.Separator(),
            discord.ui.ActionRow(select),
            discord.ui.ActionRow(
                self.button("Anterior", lambda i: self.show(i, page=max(0, page - 1))),
                self.button("Próxima", lambda i: self.show(i, page=page + 1)),
                self.button("Resolver Disputa", lambda i: i.response.send_modal(ResolveModal(self.guild_id)))),
            accent_colour=discord.Colour(PURPLE)))

    def button(self, label, callback):
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
        button.callback = callback
        return button

    async def interaction_check(self, interaction):
        return await is_finance_admin(interaction)

    async def show(self, interaction, section=None, page=None):
        section = section or self.section
        page = 0 if section != self.section else self.page if page is None else page
        await interaction.response.edit_message(view=FinanceView(self.guild_id, section, page))
        self.stop()


async def is_finance_admin(interaction):
    cfg = core["get_config"](interaction.guild_id) if interaction.guild_id else None
    if not cfg or not enabled(interaction.guild_id) or not isinstance(interaction.user, discord.Member) \
            or not core["is_admin_member"](interaction.user, cfg):
        await reply(interaction, "Você não tem permissão para acessar o financeiro.")
        return False
    return True


async def open_finance(interaction):
    if await is_finance_admin(interaction):
        await interaction.response.send_message(view=FinanceView(interaction.guild_id), ephemeral=True)


class AdminModal(discord.ui.Modal):
    def __init__(self, guild_id, **kwargs):
        super().__init__(**kwargs)
        self.guild_id = guild_id

    async def interaction_check(self, interaction):
        return await is_finance_admin(interaction)


class ResolveModal(AdminModal, title="Resolver Disputa Ou Análise"):
    tx = discord.ui.TextInput(label="Número da transação (#)", max_length=12)
    decision = discord.ui.TextInput(label="Decisão: LIBERAR ou REEMBOLSAR", max_length=12)
    note = discord.ui.TextInput(label="Justificativa", style=discord.TextStyle.paragraph,
                                min_length=10, max_length=500)

    async def on_submit(self, interaction):
        decision = {"LIBERAR": "release", "REEMBOLSAR": "refund"}.get(str(self.decision).strip().upper())
        number = str(self.tx).strip().lstrip("#")
        if not decision or not number.isdigit():
            return await reply(interaction, "Informe o número e LIBERAR ou REEMBOLSAR.")
        try:
            row = service.resolve(int(number), decision, interaction.user.id, str(self.note), self.guild_id)
        except PaymentError as exc:
            return await reply(interaction, str(exc))
        log.info("Transação %s resolvida (%s) por %s.", row["id"], decision, interaction.user.id)
        await reply(interaction, "Decisão registrada.")
        await sync(row["id"])


# ============================================================
# COMANDOS DE SIMULAÇÃO (somente administradores)
# ============================================================
def admin_command(name, description):
    """Comando que só executa para administradores e responde erros de regra de forma privada."""
    def wrap(function):
        async def callback(interaction: discord.Interaction, id: str):
            if not await is_finance_admin(interaction):
                return
            try:
                await function(interaction, id.strip())
            except PaymentError as exc:
                await reply(interaction, str(exc))

        command = app_commands.command(name=name, description=f"[SIMULAÇÃO] {description}")(callback)
        command.guild_only = True
        COMMANDS.append(command)
        return command
    return wrap


async def apply_to_transaction(interaction, reference, operation, done):
    row = service.find(interaction.guild_id, reference)
    row = operation(row["id"], interaction.user.id, interaction.guild_id)
    log.info("Simulação por %s na transação %s: %s.", interaction.user.id, row["id"], row["status"])
    await interaction.response.defer(ephemeral=True)
    await sync(row["id"])
    await reply(interaction, f"{row['ticket_code']}, transação #{row['id']}: {done}")


@admin_command("simular_pagamento", "Aprova o pagamento fictício de uma negociação.")
async def simular_pagamento(interaction, reference):
    await apply_to_transaction(interaction, reference, service.simulate_payment, "pagamento aprovado.")


@admin_command("simular_entrega", "Confirma o recebimento no lugar do comprador.")
async def simular_entrega(interaction, reference):
    await apply_to_transaction(interaction, reference, service.simulate_delivery, "saldo liberado ao vendedor.")


@admin_command("simular_reembolso", "Reembolsa um pagamento ainda não liberado.")
async def simular_reembolso(interaction, reference):
    await apply_to_transaction(interaction, reference, service.simulate_refund, "reembolso registrado.")


@admin_command("simular_saque", "Conclui uma solicitação de saque (ID da solicitação).")
async def simular_saque(interaction, reference):
    number = reference.lstrip("#")
    if not number.isdigit() or len(number) > 12:
        raise PaymentError("Informe o número da solicitação de saque.")
    row = service.simulate_withdrawal(int(number), interaction.user.id, interaction.guild_id)
    log.info("Saque %s simulado por %s.", row["id"], interaction.user.id)
    await interaction.response.defer(ephemeral=True)
    notified = await send_dm(row["user_id"], withdrawal_notice(row))
    await reply(interaction, f"Saque #{row['id']} concluído." + (
        " O usuário foi avisado." if notified else " Não consegui avisar o usuário: mensagens privadas fechadas."))


@admin_command("consultar_transacao", "Mostra os dados e o estado de uma negociação.")
async def consultar_transacao(interaction, reference):
    row = service.find(interaction.guild_id, reference)
    moves = service.db.all("SELECT * FROM wallet_transactions WHERE ref_type='transaction' AND ref_id=? ORDER BY id",
                           str(row["id"]))
    disputes = service.db.all("SELECT * FROM disputes WHERE transaction_id=? ORDER BY id", row["id"])
    lines = [f"**{row['ticket_code']}, transação #{row['id']}**", f"* Status: {STATUS[row['status']][0]}",
             f"* Produto: {safe(row['product'])[:300]}", f"* Comprador: <@{row['buyer_id']}>",
             f"* Vendedor: <@{row['seller_id']}>", f"* Valor: {brl(row['price_cents'])}",
             f"* Taxa do Middleman: {brl(row['mm_fee_cents'])}", f"* Total: {brl(row['total_cents'])}",
             f"* Ticket: <#{row['channel_id']}>", f"* Criada: {stamp(row['created_at'])}"]
    if row["paid_at"]:
        lines.append(f"* Paga: {stamp(row['paid_at'])}")
    if row["released_at"]:
        lines.append(f"* Liberada: {stamp(row['released_at'])}")
    lines += [f"* Movimentação {m['kind']}: {stamp(m['created_at'])}" for m in moves]
    lines += [f"* Disputa ({d['status']}): {safe(d['reason'])[:200]}" for d in disputes]
    await reply(interaction, "\n".join(lines)[:1900], allowed_mentions=NO_PING)


COMMANDS += [carteira, sacar]
