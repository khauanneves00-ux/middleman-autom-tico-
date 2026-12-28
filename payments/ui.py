"""Telas e comandos do Discord para pagamentos, carteira, saques, disputas e painel financeiro.

O estado vem sempre do banco: os botões das mensagens do ticket continuam funcionando após reiniciar.
"""
import asyncio
import io
import logging
import os
from datetime import datetime

import discord
import qrcode
from discord import app_commands

import premium

from . import webhook
from .db import Database, now
from .money import brl, parse_cents
from .rzmpay import APIError, BASE_URL, RZMPayClient, UncertainError
from .service import PIX_KEY_TYPES, PaymentError, PaymentService

log = logging.getLogger("pagamentos")

PURPLE, GREEN, RED, AMBER = 0x9D00FF, 0x2ECC71, 0xE74C3C, 0xF1C40F
STATUS = {
    "awaiting": ("Aguardando geração da cobrança", PURPLE),
    "creating": ("Gerando cobrança", PURPLE),
    "pending": ("Aguardando pagamento", AMBER),
    "paid": ("PAGAMENTO APROVADO — AGUARDANDO ENTREGA", GREEN),
    "delivered": ("AGUARDANDO CONFIRMAÇÃO DO COMPRADOR", GREEN),
    "released": ("Saldo liberado", GREEN),
    "disputed": ("Negociação em disputa", RED),
    "review": ("Pagamento em análise pela equipe", RED),
    "refunded": ("Reembolsado", RED),
    "expired": ("Cobrança vencida", RED),
    "cancelled": ("Cobrança cancelada", RED),
    "failed": ("Cobrança não gerada", RED),
}
WITHDRAWAL_STATUS = {
    "created": "Aguardando processamento", "pending": "Aguardando processamento", "processing": "Em processamento",
    "paid": "Concluído", "failed": "Falhou", "cancelled": "Cancelado", "unknown": "Em verificação pela equipe",
}
KEY_LABELS = {"cpf": "CPF", "cnpj": "CNPJ", "email": "E-mail", "phone": "Telefone", "evp": "Chave aleatória"}
NO_PING = discord.AllowedMentions.none()

service: PaymentService | None = None
guild_id_enabled = 0
bot = None
core = None  # funções do main.py: get_config, is_admin_member, role_ids_to_list, get_ticket, calculate_middleman_fee
_sync_locks: dict[int, asyncio.Lock] = {}
_checked: dict[int, float] = {}


# ============================================================
# INTEGRAÇÃO COM O BOT
# ============================================================
def enabled(guild_id):
    return service is not None and guild_id == guild_id_enabled


async def setup(discord_bot, helpers, database_path):
    """Liga o sistema se RZMPAY_TOKEN e PAYMENTS_GUILD_ID existirem; sem eles o bot funciona como antes."""
    global service, guild_id_enabled, bot, core
    bot, core = discord_bot, helpers
    token = os.getenv("RZMPAY_TOKEN", "").strip()
    guild = os.getenv("PAYMENTS_GUILD_ID", "").strip()
    database = Database(database_path)  # migração: só cria as tabelas que faltam
    if not token or not guild.isdigit():
        log.warning("Pagamentos desligados: defina RZMPAY_TOKEN, RZMPAY_CLIENT_ID e PAYMENTS_GUILD_ID.")
        return
    client = RZMPayClient(token, os.getenv("RZMPAY_CLIENT_ID", "").strip(),
                          os.getenv("RZMPAY_BASE_URL", "").strip() or BASE_URL)
    service, guild_id_enabled = PaymentService(database, client), int(guild)
    bot.add_dynamic_items(PayButton)
    bot.tree.add_command(carteira)
    bot.tree.add_command(sacar)
    port = int(os.getenv("WEBHOOK_PORT") or os.getenv("PORT") or 8080)
    try:
        await webhook.start(webhook.build_app(service, token, handle_event), port)
    except OSError:
        log.exception("Não foi possível abrir a porta %s; a confirmação dependerá da reconciliação.", port)
    bot._payments_task = asyncio.create_task(reconcile_loop())


def ticket_is_open(channel_id):
    return core["get_ticket"](channel_id) is not None


async def handle_event(event_id):
    try:
        tx_id = await service.process_event(event_id, ticket_is_open)
        if tx_id:
            await sync(tx_id)
    except Exception:
        log.exception("Falha ao processar o webhook %s.", event_id)


async def reconcile_loop():
    await bot.wait_until_ready()
    last_med = 0.0
    while not bot.is_closed():
        try:
            changed, withdrawals = await service.reconcile(ticket_is_open)
            loop_time = asyncio.get_running_loop().time()
            if loop_time - last_med > 1800:  # cobre webhooks de MED perdidos (exige a permissão "Consultar MED")
                last_med = loop_time
                try:
                    changed.update(t for med in await service.client.list_med() if (t := service.apply_med(med)))
                except (APIError, UncertainError) as exc:
                    log.info("MED não consultado: %s", exc)
            # Mensagens que não saíram (Discord fora do ar, reinício) e disputas ainda não avisadas.
            changed.update(r["id"] for r in service.db.all(
                "SELECT id FROM transactions WHERE (status IN ('paid','released','refunded','review','expired')"
                " AND COALESCE(announced,'') != status) OR id IN (SELECT transaction_id FROM disputes WHERE notified=0)"
                " LIMIT 20"))
            for tx_id in changed:
                await sync(tx_id)
            for row in withdrawals:
                await notify_withdrawal(row)
        except Exception:
            log.exception("Falha na reconciliação.")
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


def summary_lines(guild_id, price_cents, mm_fee_cents):
    """Linhas de cobrança do resumo do ticket quando os pagamentos estão ligados."""
    gateway = service.settings(guild_id)["gateway_fee_cents"]
    if gateway is None:
        return (f"* **Taxa De Intermediação:** {brl(mm_fee_cents)}\n"
                "* **Taxa Da Gateway:** ainda não configurada")
    return (f"* **Taxa Da Gateway:** {brl(gateway)}\n"
            f"* **Taxa De Intermediação:** {brl(mm_fee_cents)}\n"
            f"* **Total Da Cobrança:** {brl(price_cents + gateway + mm_fee_cents)}")


async def on_confirmed(channel, data):
    """Chamado quando pagador e recebedor confirmam a negociação."""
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


# ============================================================
# TELAS DO TICKET
# ============================================================
def text(value):
    return discord.ui.TextDisplay(value)


def icon(name):
    return premium.EMOJIS.get(name)


def box(*items, colour=PURPLE, timeout=None):
    view = discord.ui.LayoutView(timeout=timeout)
    view.add_item(discord.ui.Container(*items, accent_colour=discord.Colour(colour)))
    return view


def notice(title, body, colour=PURPLE):
    return box(text(f"## {title}"), discord.ui.Separator(), text(body[:3800]), colour=colour)


def safe(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))


def qr_file(pix_code):
    buffer = io.BytesIO()
    qrcode.make(pix_code, box_size=8, border=4).save(buffer)
    buffer.seek(0)
    return discord.File(buffer, filename="pix.png")


def stamp(iso):
    return f"<t:{int(datetime.fromisoformat(iso).timestamp())}:R>"


def charge_view(row):
    label, colour = STATUS[row["status"]]
    title = f"{icon('pp_valor') or ''} Pagamento Da Negociação".strip()
    items = [
        text(f"## {title}\n**Status:** {label}"),
        discord.ui.Separator(),
        text(f"* **Produto:** {safe(row['product'])[:900]}\n"
             f"* **Comprador:** <@{row['buyer_id']}>\n"
             f"* **Vendedor:** <@{row['seller_id']}>\n"
             f"* **Valor Original:** {brl(row['price_cents'])}\n"
             f"* **Taxa Da Gateway:** {brl(row['gateway_fee_cents'])}\n"
             f"* **Taxa De Intermediação:** {brl(row['mm_fee_cents'])}\n"
             f"* **Total:** **{brl(row['total_cents'])}**"),
        text(f"-# {row['ticket_code']}, transação #{row['id']}"),
    ]
    buttons = []
    if row["status"] == "pending":
        items += [
            discord.ui.Separator(),
            discord.ui.MediaGallery(discord.MediaGalleryItem("attachment://pix.png", description="QR Code PIX")),
            text(f"**PIX Copia E Cola** (vence {stamp(row['expires_at'])})\n```\n{row['pix_code']}\n```"),
        ]
        buttons = [PayButton("copy", row["id"]), PayButton("qr", row["id"]), PayButton("check", row["id"])]
    elif row["status"] in ("awaiting", "expired", "failed"):
        items.append(text("-# O comprador gera o PIX pelo botão abaixo."))
        buttons = [PayButton("generate", row["id"])]
    if buttons:
        items.append(discord.ui.ActionRow(*buttons))
    return box(*items, colour=colour)


def paid_view(row):
    return box(
        text("## PAGAMENTO RECEBIDO COM SUCESSO!"),
        discord.ui.Separator(),
        text(f"O valor foi confirmado pela gateway.\n<@{row['seller_id']}>, você já pode entregar o produto a "
             f"<@{row['buyer_id']}>.\n\n**PAGAMENTO APROVADO — AGUARDANDO ENTREGA.**"),
        text("-# O comprador só deve confirmar depois de receber e conferir o produto. "
             "O saldo reservado é um controle interno do bot, não um bloqueio bancário."),
        discord.ui.ActionRow(PayButton("deliver", row["id"]), PayButton("confirm", row["id"]),
                             PayButton("dispute", row["id"])),
        colour=GREEN)


BUTTONS = {  # ação -> (rótulo, estilo, emoji)
    "generate": ("Gerar Cobrança PIX", discord.ButtonStyle.success, "pp_valor"),
    "copy": ("Copiar PIX", discord.ButtonStyle.primary, "pp_confirmar"),
    "qr": ("Visualizar QR Code", discord.ButtonStyle.secondary, "ic_imagem"),
    "check": ("Já Paguei", discord.ButtonStyle.secondary, "pp_conferir"),
    "deliver": ("Marcar Como Entregue", discord.ButtonStyle.secondary, "pp_ticket"),
    "confirm": ("Confirmar Recebimento", discord.ButtonStyle.success, "pp_confirmar"),
    "confirm_yes": ("Sim, Recebi O Produto", discord.ButtonStyle.danger, "pp_confirmar"),
    "dispute": ("Pedir Análise", discord.ButtonStyle.danger, "pp_cancelar"),
}


class PayButton(discord.ui.DynamicItem[discord.ui.Button], template=r"mmpay:(?P<action>[a-z_]+):(?P<tx>[0-9]+)"):
    def __init__(self, action, tx_id):
        label, style, emoji = BUTTONS[action]
        super().__init__(discord.ui.Button(label=label, style=style, emoji=icon(emoji),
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

    if action == "generate":
        if user != row["buyer_id"]:
            raise PaymentError("Somente o comprador pode gerar a cobrança.")
        return await interaction.response.send_modal(PayerModal(tx_id))
    if action in ("copy", "qr"):
        if row["status"] != "pending":
            raise PaymentError("Esta cobrança não está mais aberta.")
        if action == "copy":
            return await reply(interaction, f"```\n{row['pix_code']}\n```Use o botão de copiar do bloco acima.")
        return await reply(interaction, "QR Code desta cobrança:", file=qr_file(row["pix_code"]))
    if action == "check":
        await interaction.response.defer(ephemeral=True)
        current = asyncio.get_running_loop().time()
        if current - _checked.get(tx_id, -60) < 30:
            raise PaymentError("Consultei há pouco. Aguarde alguns segundos.")
        _checked[tx_id] = current
        try:
            row = await service.verify_payment(tx_id, ticket_is_open(row["channel_id"]))
        except (APIError, UncertainError):
            raise PaymentError("Não consegui consultar a gateway agora. Tente em instantes.") from None
        await sync(tx_id)
        return await reply(interaction, f"Status: {STATUS[row['status']][0]}.")
    if action == "deliver":
        service.mark_delivered(tx_id, user)
        await interaction.response.send_message(view=notice(
            "Produto Entregue", f"<@{row['seller_id']}> marcou a entrega.\n<@{row['buyer_id']}>, confira o produto "
            "e clique em **Confirmar Recebimento**, ou em **Pedir Análise** se houver problema."))
        return await sync(tx_id)
    if action == "confirm":
        if user != row["buyer_id"]:
            raise PaymentError("Somente o comprador desta negociação pode confirmar o recebimento.")
        if row["status"] not in ("paid", "delivered"):
            raise PaymentError("Esta negociação não está aguardando a sua confirmação.")
        view = discord.ui.View(timeout=120)
        view.add_item(PayButton("confirm_yes", tx_id))
        return await reply(interaction, f"Você recebeu o produto? Confirmar libera {brl(row['seller_cents'])} "
                           "ao vendedor e não pode ser desfeito.", view=view)
    if action == "confirm_yes":
        service.confirm_receipt(tx_id, user)
        await interaction.response.edit_message(content="Recebimento confirmado.", view=None)
        return await sync(tx_id)
    if action == "dispute":
        if not is_party:
            raise PaymentError("Somente o comprador ou o vendedor podem pedir análise.")
        return await interaction.response.send_modal(DisputeModal(tx_id))


class PayerModal(discord.ui.Modal, title="Dados Do Pagador"):
    name = discord.ui.TextInput(label="Nome completo", max_length=255, min_length=3)
    email = discord.ui.TextInput(label="E-mail", max_length=255, min_length=5)
    document = discord.ui.TextInput(label="CPF ou CNPJ (exigido pela gateway)", max_length=18, min_length=11)

    def __init__(self, tx_id):
        super().__init__()
        self.tx_id = tx_id

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            row = await service.create_charge(self.tx_id, interaction.user.id, str(self.name), str(self.email),
                                              str(self.document))
        except PaymentError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            latest = service.tx(self.tx_id)
            if latest and (current := service.current(latest["channel_id"])):
                await sync(current["id"])
            return
        await sync(row["id"])
        await interaction.followup.send("Cobrança gerada. O QR Code e o código estão no ticket.", ephemeral=True)


class DisputeModal(discord.ui.Modal, title="Pedir Análise"):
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
        await interaction.response.send_message(view=notice(
            "Negociação Em Disputa", f"<@{interaction.user.id}> pediu análise. O saldo fica bloqueado até a equipe decidir.",
            RED))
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
            latest = service.current(row["channel_id"])
            if channel is None:  # ticket apagado: nada a atualizar
                service.db.run("UPDATE transactions SET announced=status WHERE id=?", tx_id)
                return
            # Uma mensagem de cobrança por ticket; uma cobrança antiga não sobrescreve a atual.
            if latest["id"] == row["id"] or row["paid_at"]:
                await show_charge(channel, row)
            phase = "paid" if row["status"] == "delivered" else row["status"]
            announced = row["announced"] or ""
            view = None
            if phase == "paid" and announced not in ("paid", "disputed"):
                view = paid_view(row)
            elif phase == "released" and announced != "released":
                by_buyer = not service.db.one("SELECT 1 FROM disputes WHERE transaction_id=? AND resolution='release'", tx_id)
                view = notice(
                    "PRODUTO RECEBIDO COM SUCESSO!" if by_buyer else "Saldo Liberado Pela Equipe",
                    ("O comprador confirmou o recebimento.\n" if by_buyer else "A análise terminou a favor do vendedor.\n")
                    + f"O valor de {brl(row['seller_cents'])} foi liberado para a carteira de <@{row['seller_id']}>. "
                    "Consulte com `/carteira`.", GREEN)
            elif phase == "refunded" and announced != "refunded":
                view = notice("Negociação Reembolsada", "O valor não será repassado ao vendedor.", RED)
            elif phase == "review" and announced != "review":
                view = notice("Pagamento Em Análise",
                              "Um pagamento precisa ser conferido pela equipe. Não entregue o produto ainda.", RED)
            if view:
                await channel.send(view=view)
            service.db.run("UPDATE transactions SET announced=? WHERE id=?", phase, tx_id)
        except discord.HTTPException:
            log.exception("Não foi possível atualizar o ticket da transação %s.", tx_id)


async def show_charge(channel, row):
    files = [qr_file(row["pix_code"])] if row["status"] == "pending" else []
    message_id = row["message_id"] or (service.db.one(
        "SELECT message_id FROM transactions WHERE channel_id=? AND message_id IS NOT NULL ORDER BY id DESC LIMIT 1",
        row["channel_id"]) or {"message_id": None})["message_id"]
    if message_id:
        try:
            await channel.get_partial_message(message_id).edit(view=charge_view(row), attachments=files,
                                                               allowed_mentions=NO_PING)
            return
        except discord.NotFound:
            files = [qr_file(row["pix_code"])] if files else []
    message = await channel.send(view=charge_view(row), files=files, allowed_mentions=NO_PING)
    service.db.run("UPDATE transactions SET message_id=? WHERE id=?", message.id, row["id"])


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
        title = {"med": "MED Aberto Na RZMPay", "system": "Ticket Apagado Com Valor Reservado"}.get(
            dispute["origin"], "Nova Disputa")
        view = notice(title, f"{' '.join(f'<@&{r}>' for r in roles)}\n"
                      f"* **Transação:** #{row['id']} ({row['ticket_code']})\n* **Ticket:** <#{row['channel_id']}>\n"
                      f"* **Comprador:** <@{row['buyer_id']}>\n* **Vendedor:** <@{row['seller_id']}>\n"
                      f"* **Valor:** {brl(row['seller_cents'])}\n* **Motivo:** {safe(dispute['reason'])}\n"
                      f"* **Data:** {stamp(dispute['created_at'])}", RED)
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
        "withdraw_reserved": "Saque solicitado", "withdraw_paid": "Saque concluído", "withdraw_returned": "Saque devolvido",
        "withdraw_reversed": "Saque estornado pelo banco", "med_blocked": "Bloqueio por MED",
        "med_returned": "MED liberado", "med_refunded": "MED devolvido",
    }
    lines = []
    for entry in service.statement(user_id):
        deltas = [entry[k] for k in ("available_delta", "pending_delta", "withdrawing_delta", "blocked_delta")]
        value = next((d for d in (deltas[0], deltas[1], deltas[3], deltas[2]) if d), 0)
        lines.append(f"* {stamp(entry['created_at'])} {kinds.get(entry['kind'], entry['kind'])}: {brl(value)}")
    withdrawals = [f"* #{w['id']} {brl(w['amount_cents'])}: {WITHDRAWAL_STATUS[w['status']]}" for w in service.db.all(
        "SELECT * FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 5", user_id)]
    body = (f"* **Disponível:** {brl(wallet['available_cents'])}\n"
            f"* **Pendente (aguardando o comprador):** {brl(wallet['pending_cents'])}\n"
            f"* **Em Saque:** {brl(wallet['withdrawing_cents'])}\n"
            + (f"* **Bloqueado Por MED:** {brl(wallet['blocked_cents'])}\n" if wallet["blocked_cents"] else "")
            + f"* **Total Recebido:** {brl(wallet['received_cents'])}\n"
              f"* **Total Sacado (com taxas):** {brl(wallet['withdrawn_cents'])}")
    return box(
        text(f"## {icon('pp_valor') or ''} Minha Carteira"), discord.ui.Separator(), text(body),
        discord.ui.Separator(), text("**Saques**\n" + ("\n".join(withdrawals) or "Nenhum saque.")),
        discord.ui.Separator(), text("**Movimentações**\n" + ("\n".join(lines) or "Nenhuma movimentação.")),
        text("-# Use /sacar para retirar o saldo disponível. A carteira é um controle interno do bot."))


@app_commands.command(name="carteira", description="Consulta seu saldo e histórico de vendas.")
@app_commands.guild_only()
async def carteira(interaction: discord.Interaction):
    if not enabled(interaction.guild_id):
        return await reply(interaction, "Os pagamentos não estão ativos neste servidor.")
    await interaction.response.send_message(view=wallet_view(interaction.user.id), ephemeral=True)


@app_commands.command(name="sacar", description="Solicita um saque PIX do seu saldo disponível.")
@app_commands.guild_only()
@app_commands.describe(valor="Valor que deve chegar na chave, ex.: 50,00", tipo="Tipo da chave PIX", chave="Sua chave PIX")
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

    view = discord.ui.View(timeout=120)
    confirm = discord.ui.Button(label="Confirmar Saque", style=discord.ButtonStyle.success, emoji=icon("pp_confirmar"))
    cancel = discord.ui.Button(label="Cancelar", style=discord.ButtonStyle.secondary)

    async def on_confirm(click):
        view.stop()
        await click.response.edit_message(content="Enviando a solicitação...", view=None)
        try:
            row = await service.request_withdrawal(quote)
            message = f"Saque #{row['id']}: **{WITHDRAWAL_STATUS[row['status']]}**."
            if row["status"] == "failed":
                message += f" O valor voltou ao saldo disponível. {safe(row['problem'] or '')}"
            elif row["status"] != "paid":
                message += " O dinheiro só é considerado enviado quando aparecer como Concluído."
        except PaymentError as exc:
            message = str(exc)
        await click.edit_original_response(content=message)

    async def on_cancel(click):
        view.stop()
        await click.response.edit_message(content="Saque cancelado.", view=None)

    confirm.callback, cancel.callback = on_confirm, on_cancel
    view.add_item(confirm)
    view.add_item(cancel)
    await reply(interaction, (
        f"**Resumo do saque**\n* Chega na chave: {brl(quote['amount_cents'])}\n* Taxa de saque: {brl(quote['fee_cents'])}\n"
        f"* Sai do seu saldo: {brl(quote['amount_cents'] + quote['fee_cents'])}\n"
        f"* Chave ({KEY_LABELS[quote['pix_key_type']]}): {safe(quote['pix_key'])}\n\nConfira a chave antes de confirmar."),
        view=view)


async def notify_withdrawal(row):
    try:
        user = bot.get_user(row["user_id"]) or await bot.fetch_user(row["user_id"])
        await user.send(view=notice(
            "Atualização Do Seu Saque",
            f"Saque #{row['id']} de {brl(row['amount_cents'])}: **{WITHDRAWAL_STATUS[row['status']]}**.",
            GREEN if row["status"] == "paid" else AMBER))
    except discord.HTTPException:
        log.info("Não foi possível avisar o usuário %s sobre o saque %s.", row["user_id"], row["id"])


# ============================================================
# PAINEL FINANCEIRO (somente administradores)
# ============================================================
SECTIONS = {
    "resumo": "Resumo E Saldos", "negociacoes": "Negociações", "pagamentos": "Pagamentos", "saques": "Saques",
    "carteiras": "Carteiras", "historico": "Histórico Financeiro", "disputas": "Disputas E MED",
    "problemas": "Transações Com Problemas", "taxas": "Taxas",
}
PAGE = 10


def section_text(guild_id, section, page):
    db, offset = service.db, page * PAGE
    if section == "resumo":
        totals = db.one("SELECT COALESCE(SUM(available_cents),0) a, COALESCE(SUM(pending_cents),0) p,"
                        " COALESCE(SUM(withdrawing_cents),0) w, COALESCE(SUM(blocked_cents),0) b FROM wallets")
        sales = db.one("SELECT COUNT(*) n, COALESCE(SUM(total_cents),0) t, COALESCE(SUM(mm_fee_cents),0) m"
                       " FROM transactions WHERE guild_id=? AND status='released'", guild_id)
        return (f"* **Pendente (aguardando compradores):** {brl(totals['p'])}\n* **Liberado e não sacado:** {brl(totals['a'])}\n"
                f"* **Em saque:** {brl(totals['w'])}\n* **Bloqueado por MED:** {brl(totals['b'])}\n"
                f"* **Negociações concluídas:** {sales['n']}, {brl(sales['t'])}\n* **Taxas de intermediação:** {brl(sales['m'])}")
    if section == "taxas":
        cfg = service.settings(guild_id)
        show = lambda v: brl(v) if v is not None else "não configurada"
        applied = [f"* #{r['id']} {r['ticket_code']}: gateway {brl(r['gateway_fee_cents'])}, intermediação "
                   f"{brl(r['mm_fee_cents'])}" for r in db.all(
                       "SELECT * FROM transactions WHERE guild_id=? AND paid_at IS NOT NULL ORDER BY id DESC LIMIT ? OFFSET ?",
                       guild_id, PAGE, offset)]
        return (f"* **Taxa da gateway por PIX:** {show(cfg['gateway_fee_cents'])}\n"
                f"* **Taxa de saque (paga pelo vendedor):** {show(cfg['withdrawal_fee_cents'])}\n"
                "* **Taxa de intermediação:** em Configurações > Valores E Taxas\n\n**Aplicadas**\n"
                + ("\n".join(applied) or "Nenhuma ainda."))
    if section in ("negociacoes", "pagamentos", "problemas"):
        where = {"negociacoes": "1", "pagamentos": "paid_at IS NOT NULL",
                 "problemas": "(status IN ('review','disputed','failed') OR problem IS NOT NULL)"}[section]
        lines = [f"* #{r['id']} {r['ticket_code']} <@{r['buyer_id']}> → <@{r['seller_id']}> {brl(r['total_cents'])}: "
                 f"{STATUS[r['status']][0]}" + (f" ({safe(r['problem'])[:80]})" if r["problem"] else "")
                 for r in db.all(f"SELECT * FROM transactions WHERE guild_id=? AND {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                                 guild_id, PAGE, offset)]
        if section == "problemas" and page == 0:
            lines += [f"* Saque #{w['id']} <@{w['user_id']}> {brl(w['amount_cents'])}: em verificação" for w in db.all(
                "SELECT * FROM withdrawals WHERE guild_id=? AND status='unknown'", guild_id)]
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
    def __init__(self, guild_id, section="resumo", page=0, extra=""):
        super().__init__(timeout=600)
        self.guild_id, self.section, self.page = guild_id, section, page
        select = discord.ui.Select(placeholder="Escolha a consulta", options=[
            discord.SelectOption(label=label, value=key, default=key == section) for key, label in SECTIONS.items()])

        async def chosen(interaction):
            await self.show(interaction, select.values[0])

        select.callback = chosen
        body = (section_text(guild_id, section, page) + extra)[:3500]
        self.add_item(discord.ui.Container(
            text(f"## {SECTIONS[section]}"), discord.ui.Separator(), text(body), discord.ui.Separator(),
            discord.ui.ActionRow(select),
            discord.ui.ActionRow(
                self.button("Anterior", lambda i: self.show(i, page=max(0, page - 1))),
                self.button("Próxima", lambda i: self.show(i, page=page + 1)),
                self.button("Saldo Na RZMPay", self.gateway_balance)),
            discord.ui.ActionRow(
                self.button("Configurar Taxas", lambda i: i.response.send_modal(FeesModal(self.guild_id))),
                self.button("Resolver Disputa", lambda i: i.response.send_modal(ResolveModal(self.guild_id))),
                self.button("Conferir Saque", lambda i: i.response.send_modal(CheckWithdrawalModal(self.guild_id)))),
            accent_colour=discord.Colour(PURPLE)))

    def button(self, label, callback):
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
        button.callback = callback
        return button

    async def interaction_check(self, interaction):
        return await is_finance_admin(interaction)

    async def show(self, interaction, section=None, page=None, extra=""):
        section = section or self.section
        page = 0 if section != self.section else self.page if page is None else page
        await interaction.response.edit_message(view=FinanceView(self.guild_id, section, page, extra))
        self.stop()

    async def gateway_balance(self, interaction):
        try:
            data = await service.client.balance()
            extra = (f"\n\n**Conta RZMPay agora:** disponível R$ {data['available']}, congelado R$ {data['frozen']}. "
                     "Precisa cobrir o pendente, o liberado e o que está em saque.")
        except (APIError, UncertainError) as exc:
            extra = f"\n\nNão consegui consultar o saldo na gateway: {exc}"
        await self.show(interaction, "resumo", 0, extra)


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


class FeesModal(AdminModal, title="Taxas Da Gateway"):
    def __init__(self, guild_id):
        super().__init__(guild_id)
        current = service.settings(guild_id)
        fmt = lambda v: brl(v)[3:] if v is not None else None
        self.gateway = discord.ui.TextInput(label="Tarifa por PIX recebido (R$)", placeholder="Padrão RZMPay: 0,30",
                                            default=fmt(current["gateway_fee_cents"]), max_length=10)
        self.withdrawal = discord.ui.TextInput(label="Taxa por saque (R$)", placeholder="Veja a sua no painel RZMPay",
                                               default=fmt(current["withdrawal_fee_cents"]), max_length=10)
        self.add_item(self.gateway)
        self.add_item(self.withdrawal)

    async def on_submit(self, interaction):
        gateway, withdrawal = parse_cents(str(self.gateway)), parse_cents(str(self.withdrawal))
        if gateway is None or withdrawal is None:
            return await reply(interaction, "Valores inválidos. Exemplo: 0,30")
        service.save_settings(self.guild_id, gateway, withdrawal, interaction.user.id)
        log.info("Taxas alteradas por %s: gateway %s, saque %s.", interaction.user.id, gateway, withdrawal)
        await reply(interaction, "Taxas salvas.")


class ResolveModal(AdminModal, title="Resolver Disputa Ou Análise"):
    tx = discord.ui.TextInput(label="Número da transação (#)", max_length=12)
    decision = discord.ui.TextInput(label="Decisão: LIBERAR ou REEMBOLSAR", max_length=12)
    note = discord.ui.TextInput(label="Justificativa (e comprovante do PIX)", style=discord.TextStyle.paragraph,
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
        await reply(interaction, "Decisão registrada." + (
            " A RZMPay não tem estorno pela API: envie o PIX ao comprador por fora, se ainda não enviou."
            if decision == "refund" else ""))
        await sync(row["id"])


class CheckWithdrawalModal(AdminModal, title="Conferir Saque Sem Resposta"):
    withdrawal = discord.ui.TextInput(label="Número do saque no bot (#)", max_length=12)
    gateway = discord.ui.TextInput(label="Número no painel RZMPay (0 se não existe)", max_length=12)

    async def on_submit(self, interaction):
        a, b = str(self.withdrawal).strip().lstrip("#"), str(self.gateway).strip().lstrip("#")
        if not a.isdigit() or not b.isdigit():
            return await reply(interaction, "Informe apenas números.")
        await interaction.response.defer(ephemeral=True)
        try:
            row = await service.resolve_unknown_withdrawal(int(a), int(b), self.guild_id)
        except PaymentError as exc:
            return await reply(interaction, str(exc))
        except (APIError, UncertainError) as exc:
            return await reply(interaction, f"A gateway não confirmou: {exc}")
        log.info("Saque %s conferido por %s: %s.", row["id"], interaction.user.id, row["status"])
        await reply(interaction, f"Saque #{row['id']}: {WITHDRAWAL_STATUS[row['status']]}.")
        await notify_withdrawal(row)
