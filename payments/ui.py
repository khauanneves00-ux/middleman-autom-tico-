"""Telas e comandos do Discord para pagamentos, carteira, saques, disputas e painel financeiro.

Sem gateway: pagamentos e saques são confirmados pela equipe. O estado vem sempre do banco, então
os botões das mensagens do ticket continuam funcionando após reiniciar.
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands

import emojis_config
import premium

from collapsible import Collapsible

from .db import Database, now
from .money import brl, parse_cents
from .service import PIX_KEY_TYPES, PaymentError, PaymentService
from .manual import ManualGateway

log = logging.getLogger("pagamentos")

PIX_UNAVAILABLE = "O PIX ainda não está disponível neste atendimento. Aguarde a equipe do Middleman."
PURPLE, RED = 0x9D00FF, 0xE74C3C
STATUS = {
    "pending": ("Aguardando pagamento", PURPLE),
    "paid": ("Aprovado", PURPLE),
    "delivered": ("Entregue, aguardando o comprador", PURPLE),
    "released": ("Concluída", PURPLE),
    "split": ("Valor dividido", PURPLE),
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
STEP_DELAY = 3      # segundos entre as mensagens depois do pagamento
DELETE_MINUTES = 5  # o ticket é excluído depois que o dinheiro é resolvido
REFUND_DELETE_MINUTES = 1
DISPUTE_DELETE_MINUTES = 1  # conta a partir da decisão da equipe

PROTOCOLS_INTRO = ("Para garantir a segurança da negociação e facilitar a resolução de possíveis conflitos, siga "
                   "atentamente as orientações abaixo:")
PROTOCOLS_TEXT = (
    "* **Negociação:** Todas as etapas devem ocorrer exclusivamente dentro do Ticket de Middleman, garantindo o "
    "registro das informações e evitando possíveis divergências entre as partes.\n"
    "* **Comprovação da Entrega:** Registre a entrega do produto ou o fornecimento das informações de acesso. "
    "Essas evidências poderão ser utilizadas pela equipe para analisar e solucionar eventuais problemas.\n"
    "* **Compartilhamento de Informações Pessoais:** Não compartilhe CPF, dados bancários, números de telefone, "
    "nomes completos ou outras informações sensíveis com a outra parte, evitando possíveis conflitos, ameaças "
    "ou tentativas de coação. Todas as transações são realizadas diretamente pelo bot, dispensando a "
    "exposição de dados pessoais ou bancários entre os participantes e reduzindo o risco de vazamento de "
    "informações sigilosas.")


# ============================================================
# INTEGRAÇÃO COM O BOT
# ============================================================
def enabled(guild_id):
    return service is not None and guild_id is not None and guild_id_enabled in (0, guild_id)


def payments_path(database_path):
    """Banco financeiro, separado do banco principal do bot."""
    path = Path(database_path)
    return os.getenv("PAYMENTS_DATABASE_PATH", "").strip() or str(path.with_name(f"{path.stem}-pagamentos.db"))


async def setup(discord_bot, helpers, database_path):
    """Liga os pagamentos. PAYMENTS_GUILD_ID (opcional) restringe a um servidor."""
    global service, guild_id_enabled, bot, core
    bot, core = discord_bot, helpers
    guild = os.getenv("PAYMENTS_GUILD_ID", "").strip()
    if guild and not guild.isdigit():
        log.error("PAYMENTS_GUILD_ID inválido; pagamentos desligados.")
        return
    service = PaymentService(Database(payments_path(database_path)), ManualGateway())
    guild_id_enabled = int(guild or 0)
    bot.add_dynamic_items(PayButton, StaffButton, WalletButton, StatementButton)
    for command in COMMANDS:
        bot.tree.add_command(command)
    bot._payments_task = asyncio.create_task(resend_loop())
    bot._payments_delete_task = asyncio.create_task(delete_loop())
    log.info("Pagamentos ativos, com confirmação manual pela equipe.")


async def resend_loop():
    """Reenvia o que não saiu (Discord fora do ar, reinício) e disputas ainda não avisadas."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            for row in service.db.all(
                    "SELECT id FROM transactions WHERE (status IN ('paid','released','refunded','split','disputed')"
                    " AND COALESCE(announced,'') != status) OR (status='pending' AND message_id IS NULL AND created_at < ?) OR id IN (SELECT transaction_id FROM disputes WHERE notified=0)"
                    " LIMIT 20", later(-1)):
                await sync(row["id"])
        except Exception:
            log.exception("Falha ao reenviar avisos.")
        await asyncio.sleep(60)


async def delete_loop():
    """Exclui os tickets resolvidos quando o prazo vence. O prazo fica no banco e sobrevive a reinícios."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            await delete_due()
        except Exception:
            log.exception("Falha ao excluir tickets resolvidos.")
        await asyncio.sleep(10)


async def delete_due():
    for row in service.db.all("SELECT * FROM transactions WHERE delete_at <= ? AND status IN ('released','refunded','split')",
                              now()):
        done = not core["get_ticket"](row["channel_id"])
        if not done:
            channel = await get_channel(row["channel_id"])
            done = channel is not None and await core["finalize_ticket"](channel, None)
        # Sem canal de logs privadas o transcript se perderia: o ticket fica e tentamos de novo depois.
        service.db.run("UPDATE transactions SET delete_at=? WHERE id=?",
                       None if done else later(DELETE_MINUTES), row["id"])


def later(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def blocks_close(channel_id):
    return service is not None and service.holds_money(channel_id)


async def on_ticket_closed(channel_id):
    if service:
        row = service.current(channel_id)
        service.cancel_unpaid(channel_id)
        if row:
            for support_id in service.close_support(row["id"]):
                await update_card("support", support_id)


async def on_channel_deleted(channel_id):
    if service:
        service.freeze_orphan(channel_id)
        for row in service.db.all("SELECT DISTINCT transaction_id FROM disputes WHERE notified=0"):
            await sync(row["transaction_id"])


async def on_confirmed(channel, data):
    """Comprador e vendedor confirmaram: grava a negociação. Devolve o id para publicar com sync()."""
    if not channel.guild or not enabled(channel.guild.id):
        return None
    price = parse_cents(data["amount"])
    if price is None:
        return None
    fee = core["calculate_middleman_fee"](channel.guild.id, data["amount"])[0]
    try:
        return service.open_negotiation(
            guild_id=channel.guild.id, channel_id=channel.id, ticket_code=data["ticket_code"],
            buyer_id=data["payer"], seller_id=data["receiver"], product=str(data["item"])[:500],
            price_cents=price, mm_fee_cents=int(fee * 100))
    except PaymentError as exc:
        await channel.send(view=notice("Cobrança Não Disponível", str(exc), RED))
        return None


# ============================================================
# TELAS DO TICKET
# ============================================================
def text(value):
    return discord.ui.TextDisplay(value)


def icon(name):
    return premium.EMOJIS.get(name)


def box(*items, colour=PURPLE, timeout=None, ref=None):
    view = discord.ui.LayoutView(timeout=timeout)
    if ref:
        items = (text(f"-# {ref}"), *items)
    view.add_item(discord.ui.Container(*items, accent_colour=discord.Colour(colour)))
    return view


def quote(body):
    """Descrição como citação ("> "); campos em lista ficam como estão."""
    return "\n".join(line if not line or line.startswith("* ") else f"> {line}" for line in body.split("\n"))


def notice(title, body=None, colour=PURPLE, ref=None, buttons=(), timeout=None):
    """Mensagem padrão: título curto, no máximo uma linha de descrição e os botões."""
    items = [text(f"# {title}" + (f"\n{quote(body[:3800])}" if body else ""))]
    if buttons:
        items.append(discord.ui.ActionRow(*buttons))
    return box(*items, colour=colour, ref=ref, timeout=timeout)


def safe(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))


def stamp(iso):
    return f"<t:{int(datetime.fromisoformat(iso).timestamp())}:R>"


def charge_view(row):
    """Mensagem original do pagamento; é editada conforme o estado muda."""
    paid = row["status"] in ("paid", "delivered", "released", "split")
    label, colour = ("Pago", PURPLE) if paid else STATUS[row["status"]]
    if row["status"] == "pending":
        label = "Pendente"
    items = [text(
        f"# {premium.title_text('pagamento')}Pagamento do Middleman\n"
        "> Confira abaixo as informações referentes à intermediação e realize o pagamento "
        "para dar continuidade ao atendimento.\n\n"
        f"* **Valor Total:** {brl(row['total_cents'])}\n* **Status:** {label}")]
    if row["status"] == "pending":
        items += [discord.ui.ActionRow(PayButton("qr", row["id"]), PayButton("copy", row["id"])),
                  discord.ui.ActionRow(PayButton("check", row["id"]))]
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(text(f"<@{row['buyer_id']}>"))
    view.add_item(discord.ui.Container(*items, accent_colour=discord.Colour(colour)))
    return view


def info_view(row):
    """Resumo enviado depois das duas confirmações, montado a partir do banco."""
    return box(
        text(f"# {premium.title_text('informacoes')}Informações do Middleman"),
        discord.ui.Separator(),
        text(f"### Participantes\n* **Vendedor:** <@{row['seller_id']}>\n* **Comprador:** <@{row['buyer_id']}>"),
        text(f"### Informações\n* **Item:** {safe(row['product'])}\n* **Valor Oferecido:** {brl(row['price_cents'])}"),
        text(f"### Middleman\n* **Taxa do MM:** {brl(row['mm_fee_cents'])}\n"
             f"* **Valor Total:** {brl(row['total_cents'])}"))


def success_view(row):
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(text(f"<@{row['buyer_id']}> <@{row['seller_id']}>"))
    view.add_item(discord.ui.Container(
        text(f"# {premium.title_text('sucesso')}Pagamento Confirmado com Sucesso!\n"
             "> O pagamento foi confirmado e o valor está retido pelo sistema de Middleman. Vocês já podem "
             "prosseguir com a entrega do item negociado."),
        accent_colour=discord.Colour(PURPLE)))
    return view


def protocols(guild_id):
    """Texto salvo no painel; vazio usa a mensagem original."""
    cfg = core["get_config"](guild_id) if core else {}
    keys = cfg.keys()
    intro = (cfg["middleman_protocols_intro"] if "middleman_protocols_intro" in keys else "") or PROTOCOLS_INTRO
    body = (cfg["middleman_protocols"] if "middleman_protocols" in keys else "") or PROTOCOLS_TEXT
    return intro, body


def protocols_view(row):
    intro, body = protocols(row["guild_id"])
    return box(text(f"# {premium.title_text('protocolos')}Protocolos de Segurança\n{quote(intro)}"),
               Collapsible("Ver orientações de segurança", body))


def andamento_view(row, actions=("confirm", "dispute", "support")):
    items = [
        text(f"# {premium.title_text('andamento')}Atendimento em Andamento\n"
             "> Após a conclusão da entrega do item, selecione a opção correspondente para dar continuidade ao "
             "atendimento:"),
        Collapsible("Ver o que cada opção faz",
             "* **Liberar Dinheiro:** Confirme a conclusão da negociação para liberar o pagamento ao vendedor.\n"
             "* **Abrir Disputa:** Utilize esta opção caso ocorra alguma divergência ou problema durante a "
             "negociação.\n"
             "* **Solicitar Suporte:** Contate a equipe de suporte para obter assistência durante o atendimento.")]
    if actions:
        items.append(discord.ui.ActionRow(*[PayButton(action, row["id"]) for action in actions]))
    return box(*items)


def released_view(row):
    deadline = f"-# Este ticket será excluído em {DELETE_MINUTES} minutos."
    reason = release_reason(row)
    body = (f"<@{row['seller_id']}>, {reason} O valor da negociação ({brl(row['seller_cents'])}) foi transferido com "
            "sucesso para a sua carteira.\n\nVocê já pode acessar sua Wallet ({wallet_hint(row['guild_id'])}) e solicitar o saque "
            "do saldo disponível.")
    return box(text(f"# Pagamento liberado com sucesso!\n{quote(body)}\n{deadline}"))


def concluded_view():
    return notice("Middleman Concluído",
                  "O atendimento do Middleman foi concluído com sucesso. O saldo já foi depositado na carteira do "
                  f"vendedor e o ticket de Middleman será encerrado automaticamente em {DELETE_MINUTES} minutos.")


def dispute_registered_view():
    return notice(premium.title_text("disputa_solicitada") + "Disputa Solicitada com Sucesso!",
                  "Sua solicitação foi registrada. Em breve, um membro da equipe assumirá o atendimento e dará "
                  "continuidade ao processo.")


def in_dispute_view():
    return notice("Negociação em Disputa!",
                  "Esta negociação está sob análise da equipe de suporte devido à abertura de uma disputa. As demais "
                  "ações permanecerão temporariamente suspensas até a conclusão do atendimento.")


def assumed_dm_view(row):
    link = discord.ui.Button(label="Acessar Ticket",
                             url=f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}")
    return notice("Disputa assumida pela equipe!",
                  "Sua solicitação de disputa foi assumida por um membro da equipe do Middleman. O atendimento está "
                  "em andamento e a equipe analisará a negociação para dar continuidade à resolução do problema.",
                  buttons=(link,))


BUTTONS = {  # ação -> (rótulo, estilo, emoji)
    "qr": ("QR Code", discord.ButtonStyle.secondary, "qr"),
    "copy": ("Copiar PIX", discord.ButtonStyle.primary, "copiar_pix"),
    "check": ("Verificar Pagamento", discord.ButtonStyle.secondary, "verificar_pagamento"),
    "deliver": ("Entreguei", discord.ButtonStyle.secondary, "pp_ticket"),
    "confirm": ("Liberar Dinheiro", discord.ButtonStyle.secondary, "liberar"),
    "confirm_yes": ("Sim, recebi", discord.ButtonStyle.danger, "pp_confirmar"),
    "dispute": ("Abrir Disputa", discord.ButtonStyle.danger, "disputa"),
    "support": ("Solicitar Suporte", discord.ButtonStyle.secondary, "suporte"),
    "finish": ("Finalizar Disputa", discord.ButtonStyle.danger, "pp_confirmar"),
    "win_buyer": ("Comprador", discord.ButtonStyle.secondary, "comprador"),
    "win_seller": ("Vendedor", discord.ButtonStyle.secondary, "vendedor"),
    "win_both": ("Ambos", discord.ButtonStyle.secondary, "ambos"),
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
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(content, ephemeral=True, **kwargs)


async def handle_button(interaction, action, tx_id):
    row = service.tx(tx_id) if service else None
    # O id vem do botão: confere que a transação é deste servidor e deste ticket.
    # Exceção: escolher o vencedor de uma disputa cujo ticket já foi apagado.
    orphan = bool(row) and action in ("win_buyer", "win_seller", "win_both") and not core["get_ticket"](row["channel_id"])
    if not row or row["guild_id"] != interaction.guild_id or (row["channel_id"] != interaction.channel_id and not orphan):
        raise PaymentError("Esta cobrança não pertence a este ticket.")
    user = interaction.user.id
    is_party = user in (row["buyer_id"], row["seller_id"])
    cfg = core["get_config"](interaction.guild_id)
    if action == "finish":  # botão de mensagens antigas
        raise PaymentError("A disputa agora é finalizada com o comando /finalizar disputa.")
    if action in ("win_buyer", "win_seller", "win_both"):
        return await finish_dispute(interaction, cfg, row, action)
    if not is_party and not core["is_admin_member"](interaction.user, cfg):
        raise PaymentError("Somente os participantes desta negociação podem usar este botão.")

    if action in ("confirm", "confirm_yes", "deliver", "dispute", "support") and row["status"] == "disputed":
        return await interaction.response.send_message(view=in_dispute_view(), ephemeral=True)

    if action == "qr":
        if row["status"] != "pending":
            raise PaymentError("Esta cobrança não está mais aberta.")
        return await reply(interaction, PIX_UNAVAILABLE)
    if action == "copy":
        if row["status"] != "pending":
            raise PaymentError("Esta cobrança não está mais aberta.")
        return await reply(interaction, PIX_UNAVAILABLE)
    if action == "check":
        label = {"pending": "Pendente", "paid": "Pago", "delivered": "Pago", "released": "Pago", "split": "Pago"}.get(
            row["status"], STATUS[row["status"]][0])
        await reply(interaction, f"Status: {label}.")
        return await sync(tx_id)  # só relê o estado salvo; o clique nunca confirma pagamento
    if action == "support":
        if not is_party:
            raise PaymentError("Somente o comprador ou o vendedor podem solicitar suporte.")
        return await request_support(interaction, row)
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
        return await reply(interaction, f"Deseja liberar **{brl(row['seller_cents'])}** ao vendedor?\n\n"
                           "Após confirmar esta ação, o pagamento será liberado ao vendedor e não será possível "
                           "solicitar o reembolso desse valor por meio desta negociação caso ocorra algum problema, "
                           "desacordo ou divergência posteriormente.", view=view)
    if action == "confirm_yes":
        service.confirm_receipt(tx_id, user)
        await interaction.response.edit_message(content="Recebimento confirmado.", view=None)
        return await sync(tx_id)
    if action == "dispute":
        if not is_party:
            raise PaymentError("Somente o comprador ou o vendedor podem pedir análise.")
        return await interaction.response.send_modal(DisputeModal(tx_id))


async def finish_dispute(interaction, cfg, row, action):
    if not core["is_staff_member"](interaction.user, cfg):
        raise PaymentError("Somente membros autorizados da equipe podem finalizar disputas.")
    if interaction.user.id in (row["buyer_id"], row["seller_id"]):
        raise PaymentError("Quem participa da negociação não pode decidir sobre ela.")
    if row["status"] != "disputed":
        finished = service.db.one("SELECT 1 FROM disputes WHERE transaction_id=? AND status='resolved'", row["id"])
        raise PaymentError("Esta disputa já foi finalizada." if finished else "Não há disputa aberta neste ticket.")
    if action == "finish":
        return await interaction.response.send_message(view=winner_choice_view(row["id"]), ephemeral=True)
    decision, winner = {"win_buyer": ("refund", "comprador"), "win_seller": ("release", "vendedor"),
                        "win_both": ("split", "ambos")}[action]
    service.resolve(row["id"], decision, interaction.user.id, f"vencedor: {winner}", interaction.guild_id)
    log.info("Disputa da transação %s finalizada (%s) por %s.", row["id"], winner, interaction.user.id)
    await interaction.response.edit_message(view=notice("Disputa finalizada: valor dividido entre ambos." if decision == "split"
                                                 else f"Disputa finalizada: {winner} venceu."))
    await sync(row["id"])


def winner_choice_view(tx_id):
    return box(
        text(f"# {premium.title_text('atencao')}Atenção!\n> Analise cuidadosamente as informações da negociação antes de definir o resultado. Essa "
             "decisão determinará o destino do valor retido pelo Middleman e não poderá ser desfeita após a "
             "confirmação."),
        text("**Comprador**\n> Selecionar o comprador como vencedor fará com que o valor da negociação seja "
             "reembolsado e creditado diretamente na carteira Moon Wallet do comprador, permitindo que ele solicite "
             "o saque posteriormente.\n\n"
             "**Vendedor**\n> Selecionar o vendedor como vencedor fará com que o valor da negociação seja liberado "
             "e creditado diretamente na carteira Moon Wallet do vendedor, permitindo que ele solicite o saque "
             "posteriormente.\n\n"
             "**Ambos**\n> Selecionar esta opção fará com que o valor retido na negociação seja dividido igualmente "
             "entre o comprador e o vendedor. Cada participante receberá 50% do valor total diretamente em sua Moon "
             "Wallet."),
        discord.ui.ActionRow(PayButton("win_buyer", tx_id), PayButton("win_seller", tx_id), PayButton("win_both", tx_id)),
        timeout=120)


def dispute_resolved_view(resolution):
    body = ("o valor da negociação foi dividido igualmente entre o comprador e o vendedor e creditado nas "
            "respectivas carteiras Moon Wallet." if resolution == "split" else
            "o comprador foi definido como vencedor. O valor da negociação foi reembolsado e creditado na carteira "
            "Moon Wallet do comprador." if resolution == "refund" else
            "o vendedor foi definido como vencedor. O valor da negociação foi liberado e creditado na carteira "
            "Moon Wallet do vendedor.")
    return notice(premium.title_text("disputa_resolvida") + "Disputa Resolvida",
                  "A disputa foi encerrada e " + body)


def resolved_dispute(tx_id):
    return service.db.one("SELECT resolution FROM disputes WHERE transaction_id=? AND status='resolved'", tx_id)


def closing_view():
    return notice("Atendimento Finalizado",
                  f"O atendimento foi finalizado e este canal será encerrado em {DISPUTE_DELETE_MINUTES} minuto.")


async def finish_dispute_command(interaction, reference=None):
    """/finalizar disputa. O código do ticket só é usado quando o canal já não existe."""
    try:
        if not enabled(interaction.guild_id):
            raise PaymentError("Os pagamentos não estão ativos neste servidor.")
        cfg = core["get_config"](interaction.guild_id)
        if not core["is_staff_member"](interaction.user, cfg):
            raise PaymentError("Somente membros autorizados da equipe podem finalizar disputas.")
        if reference:
            row = service.find(interaction.guild_id, reference)
            if row["channel_id"] != interaction.channel_id and core["get_ticket"](row["channel_id"]):
                raise PaymentError(f"Este ticket ainda existe: use o comando dentro de <#{row['channel_id']}>.")
        else:
            row = service.current(interaction.channel_id)
            if not row or row["guild_id"] != interaction.guild_id:
                raise PaymentError("Não há disputa aberta neste ticket.")
        await finish_dispute(interaction, cfg, row, "finish")
    except PaymentError as exc:
        await reply(interaction, str(exc))


async def request_support(interaction, row):
    """Registra o chamado, avisa no ticket e no canal de suporte. Não bloqueia carteiras."""
    support_id = service.open_support(row["id"], interaction.user.id)
    await interaction.response.send_message(view=notice(
        "Solicitação de Suporte Enviada!",
        "Sua solicitação foi encaminhada com sucesso para nossa equipe de atendimento.\n\n"
        "Um membro da equipe deverá assumir seu atendimento em breve para verificar a situação e prestar o "
        "auxílio necessário.\n\n"
        "Pedimos que aguarde enquanto nossa equipe se prepara para atendê-lo."))
    await send_card("support", support_id)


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
        await reply(interaction, "Disputa registrada.")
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
                if row["status"] in ("released", "refunded", "split"):  # atualiza os avisos da equipe
                    for support_id in service.close_support(tx_id):
                        await update_card("support", support_id)
                    for dispute in service.db.all("SELECT id FROM disputes WHERE transaction_id=?", tx_id):
                        await update_card("dispute", dispute["id"])
                if row["status"] == "refunded" and row["announced"] != "refunded":
                    await send_refund_dm(row)
                if row["status"] == "split" and row["announced"] != "split":
                    await send_split_dms(row)
                return
            await show_charge(channel, row)
            phase = "paid" if row["status"] == "delivered" else row["status"]
            announced = row["announced"] or ""
            if phase in ("paid", "released", "disputed", "refunded", "split") and phase != announced:
                await show_flow(channel, service.tx(tx_id), phase)
            service.db.run("UPDATE transactions SET announced=? WHERE id=?", phase, tx_id)
            if phase in ("released", "refunded", "split") and phase != announced:
                await finish_negotiation(channel, row, phase)
        except discord.HTTPException:
            log.exception("Não foi possível atualizar o ticket da transação %s.", tx_id)


async def finish_negotiation(channel, row, phase):
    """Dinheiro resolvido: marca a exclusão do ticket, encerra o suporte e atualiza os avisos da equipe."""
    if resolved_dispute(row["id"]):
        minutes = DISPUTE_DELETE_MINUTES
    else:
        minutes = REFUND_DELETE_MINUTES if phase == "refunded" else DELETE_MINUTES
    service.db.run("UPDATE transactions SET delete_at=COALESCE(delete_at, ?) WHERE id=?", later(minutes), row["id"])
    for support_id in service.close_support(row["id"]):
        await update_card("support", support_id)
    for dispute in service.db.all("SELECT * FROM disputes WHERE transaction_id=?", row["id"]):
        await update_card("dispute", dispute["id"])
    if phase == "released":
        await send_dm(row["seller_id"], notice(
            "Negociação Concluída", f"{brl(row['seller_cents'])} disponível na sua carteira.", PURPLE))
    if phase == "refunded":
        await send_refund_dm(row)
    if phase == "split":
        await send_split_dms(row)


async def send_split_dms(row):
    """Avisa cada participante da sua parte, já creditada."""
    for entry in service.db.all("SELECT user_id, available_delta FROM wallet_transactions WHERE ref_type='transaction'"
                                " AND ref_id=? AND available_delta > 0", str(row["id"])):
        await send_dm(entry["user_id"], notice(
            "Valor Dividido", f"{brl(entry['available_delta'])} já está disponível na sua Moon Wallet."))


async def send_refund_dm(row):
    """Só o comprador, e só depois do crédito gravado (o status 'refunded' nasce na mesma transação)."""
    await send_dm(row["buyer_id"], notice(
        "Reembolso Confirmado!",
        f"O reembolso da sua negociação foi realizado com sucesso! O valor de {brl(row['price_cents'])} já está "
        "disponível na sua Moon Wallet."))


def release_reason(row):
    move = service.db.one("SELECT actor_id FROM wallet_transactions WHERE ref_type='transaction' AND ref_id=?"
                          " AND kind='released'", str(row["id"]))
    if service.db.one("SELECT 1 FROM disputes WHERE transaction_id=? AND resolution='release'", row["id"]):
        return "a equipe finalizou a disputa a seu favor."
    if move and move["actor_id"] != row["buyer_id"]:
        return "a equipe confirmou a entrega do item."
    return "o comprador confirmou o recebimento do item."


async def show_charge(channel, row):
    if row["message_id"]:
        try:
            await channel.get_partial_message(row["message_id"]).edit(view=charge_view(row), allowed_mentions=NO_PING)
            return
        except discord.NotFound:
            pass
    if row["status"] == "pending":
        await channel.send(view=info_view(row), allowed_mentions=NO_PING)
    message = await channel.send(view=charge_view(row), allowed_mentions=discord.AllowedMentions(
        everyone=False, roles=False, users=[discord.Object(row["buyer_id"])]))
    service.db.run("UPDATE transactions SET message_id=? WHERE id=?", message.id, row["id"])


async def edit_or_send(channel, message_id, view):
    if message_id:
        try:
            await channel.get_partial_message(message_id).edit(view=view, allowed_mentions=NO_PING)
            return message_id
        except discord.NotFound:
            pass
    return (await channel.send(view=view, allowed_mentions=NO_PING)).id


async def show_flow(channel, row, phase):
    if phase == "paid":
        # delivery_step evita repetir mensagens se o bot reiniciar no meio da sequência.
        for step, build in enumerate((success_view, protocols_view, andamento_view), 1):
            if row["delivery_step"] >= step:
                continue
            if step > 1:
                await asyncio.sleep(STEP_DELAY)
            if service.tx(row["id"])["status"] not in ("paid", "delivered"):
                return
            mentions = NO_PING
            if build is success_view:  # só comprador e vendedor são notificados
                mentions = discord.AllowedMentions(everyone=False, roles=False, users=[
                    discord.Object(row["buyer_id"]), discord.Object(row["seller_id"])])
            message = await channel.send(view=build(row), allowed_mentions=mentions)
            service.db.run("UPDATE transactions SET delivery_step=? WHERE id=?", step, row["id"])
            if build is andamento_view:
                service.db.run("UPDATE transactions SET flow_message_id=? WHERE id=?", message.id, row["id"])
        return

    # Durante a disputa os três botões continuam visíveis (o clique é bloqueado); depois dela, saem.
    if row["flow_message_id"]:
        view = andamento_view(row) if phase == "disputed" else andamento_view(row, ())
        await edit_or_send(channel, row["flow_message_id"], view)

    if phase == "disputed":
        await channel.send(view=dispute_registered_view(), allowed_mentions=NO_PING)
        return
    resolved = resolved_dispute(row["id"])
    if resolved:
        await channel.send(view=dispute_resolved_view(resolved["resolution"]), allowed_mentions=NO_PING)
        await channel.send(view=closing_view(), allowed_mentions=NO_PING)
        return
    if phase == "released":
        await channel.send(view=released_view(row), allowed_mentions=discord.AllowedMentions(
            everyone=False, roles=False, users=[discord.Object(row["seller_id"])]))
        await channel.send(view=concluded_view(), allowed_mentions=NO_PING)
    else:
        await channel.send(view=notice(
            premium.title_text("reembolso") + "Negociação Reembolsada", f"<@{row['buyer_id']}>, {brl(row['price_cents'])} foram creditados na sua "
            "carteira do Middleman. Este ticket será excluído automaticamente em "
            f"{REFUND_DELETE_MINUTES} minuto.", RED),
            allowed_mentions=NO_PING)


async def send_dm(user_id, view):
    try:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
        await user.send(view=view)
        return True
    except discord.HTTPException:
        log.info("Não foi possível enviar mensagem privada ao usuário %s.", user_id)
        return False


CARD_HELP = {
    "dispute": (
        "* **Assumir Disputa:** Ao selecionar esta opção, você assumirá oficialmente a responsabilidade pelo "
        "atendimento desta disputa. Será necessário analisar as informações da negociação, verificar as "
        "divergências apresentadas pelas partes e buscar uma solução adequada para o problema.\n"
        "* **Visualizar Ticket:** Permite visualizar o conteúdo do ticket relacionado à disputa. Ao selecionar essa "
        "opção, você receberá o link direto do ticket para acompanhar a conversa e verificar o ocorrido, sem "
        "assumir a disputa ou modificar seu responsável."),
    "support": (
        "* **Assumir Suporte:** Ao selecionar esta opção, você ficará responsável por prestar suporte aos "
        "participantes da negociação. Analise a situação apresentada, converse com os envolvidos e forneça o auxílio "
        "necessário para solucionar o problema.\n"
        "* **Visualizar Ticket:** Permite visualizar o conteúdo do ticket relacionado à solicitação de suporte. "
        "Envia o link direto do ticket, sem assumir o atendimento."),
}
CARDS = {  # tipo -> (tabela, título, rótulo de assumir, coluna do canal configurado)
    "dispute": ("disputes", "Solicitação de Disputa", "Assumir Disputa", "dispute_channel_id"),
    "support": ("support_requests", "Solicitação De Suporte", "Assumir Suporte", "support_channel_id"),
}


def card_data(kind, record_id):
    return service.db.one(
        f"SELECT r.*, t.guild_id, t.channel_id, t.ticket_code, t.buyer_id AS tx_buyer, t.seller_id AS tx_seller,"
        f" t.total_cents, t.product FROM {CARDS[kind][0]} r JOIN transactions t ON t.id=r.transaction_id"
        f" WHERE r.id=?", record_id)


def dispute_sections(row):
    status = ("Finalizada" if row["status"] == "resolved"
              else "Assumida pela equipe" if row["staff_id"] else "Aguardando a equipe")
    staff = f"<@{row['staff_id']}>" if row["staff_id"] else "Nenhum até o momento"
    details = (f"## Detalhes da Disputa\n* **Motivo:** {safe(row['reason'])[:600]}\n* **Status:** {status}\n"
               f"* **Responsável:** {staff}\n"
               f"* **Solicitado em:** <t:{int(datetime.fromisoformat(row['created_at']).timestamp())}:f>")
    if row["origin"] == "system" and row["status"] != "resolved":
        details += f"\n-# Finalize com /finalizar disputa ticket:{row['ticket_code']}"
    return [text(f"## Informações do Middleman\n* **Comprador:** <@{row['tx_buyer']}>\n"
                 f"* **Vendedor:** <@{row['tx_seller']}>\n* **Valor:** {brl(row['total_cents'])}\n"
                 f"* **Item:** {safe(row['product'])[:300]}\n* **Ticket:** `{row['ticket_code']}`"),
            discord.ui.Separator(), text(details)]


def support_sections(row):
    status = ("Encerrado" if row["status"] == "closed"
              else f"Assumido por <@{row['staff_id']}>" if row["staff_id"] else "Aguardando a equipe")
    return [text("\n".join([
        f"* **Ticket:** {row['ticket_code']} (<#{row['channel_id']}>)",
        f"* **Comprador:** <@{row['tx_buyer']}>", f"* **Vendedor:** <@{row['tx_seller']}>",
        f"* **Valor:** {brl(row['total_cents'])}", "* **Tipo:** Middleman PIX",
        f"* **Item:** {safe(row['product'])[:300]}",
        f"* **Solicitado em:** <t:{int(datetime.fromisoformat(row['created_at']).timestamp())}:f>",
        f"* **Status:** {status}"]))]


def staff_card(kind, record_id):
    row = card_data(kind, record_id)
    closed = row["status"] in ("resolved", "closed")
    title = CARDS[kind][1]
    if kind == "dispute" and row["origin"] == "system":
        title = "Ticket Apagado Com Valor Reservado"
    sections = dispute_sections(row) if kind == "dispute" else support_sections(row)
    buttons = []
    if not closed:
        buttons.append(StaffButton("take", kind, record_id, disabled=bool(row["staff_id"])))
    buttons.append(StaffButton("view", kind, record_id))
    return box(text(f"# {title}"), discord.ui.Separator(), *sections,
               Collapsible("Ver o que cada botão faz", CARD_HELP[kind]), discord.ui.ActionRow(*buttons))


async def send_card(kind, record_id):
    """Publica o chamado no canal configurado (ou na log privada). Devolve True se saiu."""
    row = card_data(kind, record_id)
    cfg = core["get_config"](row["guild_id"])
    column = CARDS[kind][3]
    channel_id = (cfg[column] if column in cfg.keys() else None) or cfg["log_channel_id"]
    channel = await get_channel(channel_id) if channel_id else None
    if channel is None:
        log.warning("%s da transação %s sem canal da equipe configurado.", CARDS[kind][1], row["transaction_id"])
        return False
    roles = sorted(set(core["role_ids_to_list"](cfg["admin_role_ids"]) + core["role_ids_to_list"](cfg["staff_role_ids"])))
    if roles:  # menção em mensagem separada, acima do aviso
        await channel.send(" ".join(f"<@&{r}>" for r in roles), allowed_mentions=discord.AllowedMentions(
            everyone=False, users=False, roles=[discord.Object(r) for r in roles]))
    message = await channel.send(view=staff_card(kind, record_id), allowed_mentions=NO_PING)
    service.db.run(f"UPDATE {CARDS[kind][0]} SET staff_channel_id=?, staff_message_id=? WHERE id=?",
                   channel.id, message.id, record_id)
    return True


async def update_card(kind, record_id):
    row = card_data(kind, record_id)
    if not row or not row["staff_message_id"]:
        return
    channel = await get_channel(row["staff_channel_id"])
    if channel is None:
        return
    try:
        await channel.get_partial_message(row["staff_message_id"]).edit(
            view=staff_card(kind, record_id), allowed_mentions=NO_PING)
    except discord.HTTPException:
        log.warning("Não foi possível atualizar o aviso da equipe (%s %s).", kind, record_id)


async def notify_staff(row):
    """Envia ao canal de disputas as que ainda não foram avisadas."""
    for dispute in service.db.all("SELECT id FROM disputes WHERE transaction_id=? AND notified=0", row["id"]):
        if await send_card("dispute", dispute["id"]):
            service.db.run("UPDATE disputes SET notified=1 WHERE id=?", dispute["id"])


class StaffButton(discord.ui.DynamicItem[discord.ui.Button],
                  template=r"mmstaff:(?P<action>take|view):(?P<kind>dispute|support):(?P<id>[0-9]+)"):
    def __init__(self, action, kind, record_id, disabled=False):
        label, emoji = {"take": (CARDS[kind][2], "pp_confirmar"), "view": ("Visualizar Ticket", "pp_conferir")}[action]
        style = discord.ButtonStyle.secondary
        if action == "take":  # o Discord não tem botão roxo: "primary" é o tom mais próximo
            style = discord.ButtonStyle.primary if kind == "dispute" else discord.ButtonStyle.success
        super().__init__(discord.ui.Button(label=label, disabled=disabled, style=style, emoji=icon(emoji),
                                           custom_id=f"mmstaff:{action}:{kind}:{record_id}"))
        self.action, self.kind, self.record_id = action, kind, record_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["kind"], int(match["id"]))

    async def callback(self, interaction):
        try:
            await handle_staff(interaction, self.action, self.kind, self.record_id)
        except PaymentError as exc:
            await reply(interaction, str(exc))


async def handle_staff(interaction, action, kind, record_id):
    row = card_data(kind, record_id) if service else None
    if not row or row["guild_id"] != interaction.guild_id:
        raise PaymentError("Atendimento não encontrado neste servidor.")
    cfg = core["get_config"](interaction.guild_id)
    if not core["is_staff_member"](interaction.user, cfg):
        raise PaymentError("Somente membros autorizados da equipe podem usar este botão.")
    if action == "view":  # só o link: não assume nem altera nada
        link = f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}"
        if not core["get_ticket"](row["channel_id"]):
            raise PaymentError("Este ticket já foi excluído. O transcript está na log privada.")
        return await reply(interaction, f"Ticket: {link}")
    service.assume(kind, record_id, interaction.guild_id, interaction.user.id, interaction.user.display_name)
    await interaction.response.edit_message(view=staff_card(kind, record_id))
    if kind == "dispute" and core["get_ticket"](row["channel_id"]):
        for user_id in (row["tx_buyer"], row["tx_seller"]):
            if not await send_dm(user_id, assumed_dm_view(row)):
                service.audit(row["guild_id"], row["channel_id"], interaction.user.id,
                              "dm_disputa_falhou", str(user_id))
    channel = await get_channel(row["channel_id"])
    if channel is None:
        return
    title, body = ((premium.title_text("disputa_assumida") + "Disputa Assumida pela Equipe",
                    f"<@{interaction.user.id}> assumiu o atendimento desta disputa.")
                   if kind == "dispute" else
                   (premium.title_text("suporte_assumido") + "Atendimento Assumido",
                    f"O membro da equipe <@{interaction.user.id}> assumiu seu atendimento.\n\nEm breve, ele irá "
                    "analisar sua solicitação e prestar o auxílio necessário."))
    await channel.send(view=notice(title, body), allowed_mentions=NO_PING)


# ============================================================
# CARTEIRA E SAQUES
# ============================================================
def mask(key):
    return key[:3] + "•••" + key[-3:] if len(key) > 8 else "•••"


def wallet_view(user_id):
    wallet = service.balances(user_id)
    kinds = {
        "payment_reserved": "Pagamento reservado", "released": "Saldo liberado", "refunded": "Reembolso",
        "withdraw_reserved": "Saque solicitado", "withdraw_paid": "Saque concluído",
        "refund_received": "Reembolso recebido",
    }
    lines = []
    for entry in service.statement(user_id, limit=5):
        deltas = [entry[k] for k in ("available_delta", "pending_delta", "withdrawing_delta")]
        value = next((d for d in deltas if d), 0)
        lines.append(f"* {stamp(entry['created_at'])} {kinds.get(entry['kind'], entry['kind'])}: {brl(value)}")
    withdrawals = [f"* #{w['id']} {brl(w['amount_cents'])}: {WITHDRAWAL_STATUS[w['status']]}" for w in service.db.all(
        "SELECT * FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 5", user_id)]
    body = (f"* **Proprietário:** <@{user_id}>\n"
            f"* **Saldo disponível:** {brl(wallet['available_cents'])}\n"
            f"* **Saldo bloqueado:** {brl(wallet['blocked_cents'])}\n"
            f"* **Retido em negociações:** {brl(wallet['pending_cents'])}\n"
            f"* **Em saque:** {brl(wallet['withdrawing_cents'])}\n"
            f"* **Total recebido:** {brl(wallet['received_cents'])}\n"
            f"* **Total sacado:** {brl(wallet['withdrawn_cents'])}")
    if wallet["blocked"]:
        body += f"\n> {premium.moon_text('bloqueio')}Carteira bloqueada enquanto houver uma disputa aberta. Seu saldo está preservado."
    history = []
    if withdrawals:
        history.append("**Saques**\n" + "\n".join(withdrawals))
    if lines:
        history.append("**Histórico**\n" + "\n".join(lines))
    items = [text(f"# Carteira\n{body}")]
    if history:
        items += [discord.ui.Separator(), text("\n".join(history))]
    button = discord.ui.Button(label="Solicitar Saque", style=discord.ButtonStyle.success, emoji=icon("pp_valor"),
                               disabled=wallet["available_cents"] <= 0)

    async def ask(interaction):
        if interaction.user.id != user_id:
            return await reply(interaction, "Esta carteira não é sua.")
        await interaction.response.send_modal(WithdrawModal(service.balances(user_id)["available_cents"]))

    button.callback = ask
    items.append(discord.ui.ActionRow(button))
    return box(*items, timeout=600)


class WithdrawModal(discord.ui.Modal, title="Solicitar Saque"):
    def __init__(self, available_cents):
        super().__init__()
        self.key = discord.ui.TextInput(label="Chave Pix", placeholder="Digite sua chave Pix",
                                        max_length=255)
        self.kind = discord.ui.Label(text="Tipo de Chave Pix", component=discord.ui.Select(options=[
            discord.SelectOption(label=KEY_LABELS[t], value=t) for t in PIX_KEY_TYPES]))
        self.amount = discord.ui.TextInput(label="Valor do Saque", placeholder="Ex.: 35,00", max_length=16)
        for item in (text(f"Saldo disponível para saque: {brl(available_cents)}"), self.key, self.kind, self.amount):
            self.add_item(item)

    async def on_submit(self, interaction):
        # O saque usa sempre a carteira de quem enviou o formulário.
        await start_withdrawal(interaction, str(self.amount), self.kind.component.values[0], str(self.key))


# ============================================================
# PAINEL PÚBLICO DA WALLET
# ============================================================
WALLET_BUTTONS = {"withdraw": ("Sacar", "💸", discord.ButtonStyle.secondary),
                  "balance": ("Ver Saldo", "💰", discord.ButtonStyle.secondary),
                  "statement": ("Ver Extrato", "📄", discord.ButtonStyle.secondary)}
STATEMENT_PAGE = 5


class WalletButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"mmwallet:(?P<action>withdraw|balance|statement)"):
    def __init__(self, action):
        label, emoji, style = WALLET_BUTTONS[action]
        key = {"withdraw": "sacar", "balance": "saldo", "statement": "extrato"}[action]
        super().__init__(discord.ui.Button(label=label, emoji=premium.button_emoji(key) or emoji, style=style,
                                           custom_id=f"mmwallet:{action}"))
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"])

    async def callback(self, interaction):
        await handle_wallet(interaction, self.action)


async def handle_wallet(interaction, action):
    """Tudo é calculado a partir de quem clicou e respondido só para essa pessoa."""
    if not enabled(interaction.guild_id):
        return await reply(interaction, "Os pagamentos não estão ativos neste servidor.")
    user = interaction.user.id
    if action == "statement":
        return await interaction.response.send_message(view=statement_view(user), ephemeral=True)
    wallet = service.balances(user)
    if action == "balance":
        return await interaction.response.send_message(
            f"Seu saldo atualmente é **{brl(wallet['available_cents'])}**.", ephemeral=True)
    if wallet["blocked"]:
        return await reply(interaction, BLOCKED)
    await interaction.response.send_modal(WithdrawModal(wallet["available_cents"]))


def statement_view(user_id, page=0):
    """Saques concluídos da própria pessoa, cinco por página."""
    total = service.db.one("SELECT COUNT(*) n FROM withdrawals WHERE user_id=? AND status='paid'", user_id)["n"]
    pages = max(1, -(-total // STATEMENT_PAGE))
    page = min(max(page, 0), pages - 1)
    rows = service.db.all("SELECT * FROM withdrawals WHERE user_id=? AND status='paid' ORDER BY updated_at DESC, id DESC"
                          " LIMIT ? OFFSET ?", user_id, STATEMENT_PAGE, page * STATEMENT_PAGE)
    items = [text("# Extrato" + (f"\n-# Página {page + 1} de {pages}" if pages > 1 else ""))]
    if not rows:
        items.append(text("> Você ainda não tem saques concluídos."))
    for number, row in enumerate(rows, page * STATEMENT_PAGE + 1):
        items += [discord.ui.Separator(), text(
            f"**Saque {number:02d}**\n* **Valor:** {brl(row['amount_cents'])}\n"
            f"* **Chave Pix:** {safe(row['pix_key'])}\n"
            f"* **Data:** <t:{int(datetime.fromisoformat(row['updated_at']).timestamp())}:f>")]
    if pages > 1:
        items.append(discord.ui.ActionRow(
            *[StatementButton(target, label, emoji, disabled=not 0 <= target < pages)
              for target, label, emoji in ((page - 1, "Anterior", "ic_esquerda"), (page + 1, "Próxima", "ic_direita"))]))
    return box(*items)


class StatementButton(discord.ui.DynamicItem[discord.ui.Button], template=r"mmextrato:(?P<page>-?[0-9]+)"):
    def __init__(self, page, label="Página", emoji=None, disabled=False):
        super().__init__(discord.ui.Button(label=label, emoji=icon(emoji) if emoji else None, disabled=disabled,
                                           style=discord.ButtonStyle.secondary, custom_id=f"mmextrato:{page}"))
        self.page = page

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["page"]))

    async def callback(self, interaction):
        # O dono do extrato é sempre quem clicou: a mensagem é privada e não guarda outro usuário.
        await interaction.response.edit_message(view=statement_view(interaction.user.id, self.page))


def wallet_channel(guild_id):
    cfg = core["get_config"](guild_id)
    return cfg["wallet_channel_id"] if "wallet_channel_id" in cfg.keys() else None


def wallet_hint(guild_id):
    channel_id = wallet_channel(guild_id)
    return f"<#{channel_id}>" if channel_id else "/carteira"


def wallet_panel_view():
    return box(text(f"# {premium.title_text('wallet')}Moon Wallet\n> Bem-vindo à Moon Wallet! Aqui, você pode solicitar saques e consultar seu "
                    "histórico financeiro."),
               discord.ui.ActionRow(*[WalletButton(action) for action in WALLET_BUTTONS]))


async def publish_wallet_panel(interaction):
    """/painel wallet: só o dono do servidor, só no canal configurado."""
    if not enabled(interaction.guild_id):
        return await reply(interaction, "Os pagamentos não estão ativos neste servidor.")
    if interaction.user.id != interaction.guild.owner_id:
        return await reply(interaction, "Somente o proprietário do servidor pode publicar o painel da Wallet.")
    channel_id = wallet_channel(interaction.guild_id)
    if not channel_id:
        return await reply(interaction, "Defina o canal da Wallet em /painel middleman > Configurações > "
                                        "Disputas E Suporte.")
    if interaction.channel_id != channel_id:
        return await reply(interaction, f"Use este comando em <#{channel_id}>.")
    try:
        await interaction.channel.send(view=wallet_panel_view())
    except discord.HTTPException:
        return await reply(interaction, "Não consegui enviar o painel. Confira minhas permissões neste canal.")
    await reply(interaction, "Painel da Wallet publicado.")


async def open_wallet(interaction):
    if not enabled(interaction.guild_id):
        return await reply(interaction, "Os pagamentos não estão ativos neste servidor.")
    await interaction.response.send_message(view=wallet_view(interaction.user.id), ephemeral=True,
                                            allowed_mentions=NO_PING)


@app_commands.command(name="carteira", description="Consulta seu saldo e histórico de vendas.")
@app_commands.guild_only()
async def carteira(interaction: discord.Interaction):
    await open_wallet(interaction)


@app_commands.command(name="sacar", description="Solicita um saque do saldo disponível.")
@app_commands.guild_only()
@app_commands.describe(valor="Valor do saque, ex.: 35,00", tipo="Tipo da chave", chave="Sua chave PIX")
@app_commands.choices(tipo=[app_commands.Choice(name=KEY_LABELS[t], value=t) for t in PIX_KEY_TYPES])
async def sacar(interaction: discord.Interaction, valor: str, tipo: app_commands.Choice[str], chave: str):
    await start_withdrawal(interaction, valor, tipo.value, chave)


async def start_withdrawal(interaction, valor, tipo, chave):
    """Usado pelo /sacar e pelo botão da carteira: valida e pede confirmação."""
    if not enabled(interaction.guild_id):
        return await reply(interaction, "Os pagamentos não estão ativos neste servidor.")
    cents = parse_cents(valor)
    if cents is None:
        return await reply(interaction, "Valor inválido. Exemplo: 50,00")
    try:
        quote = service.quote_withdrawal(interaction.guild_id, interaction.user.id, cents, chave, tipo)
    except PaymentError as exc:
        return await reply(interaction, str(exc))

    confirm = discord.ui.Button(label="Confirmar", style=discord.ButtonStyle.success, emoji=icon("pp_confirmar"))
    cancel = discord.ui.Button(label="Cancelar", style=discord.ButtonStyle.secondary,
                               emoji=premium.button_emoji("cancelar_solicitacao"))
    view = withdrawal_request(quote["amount_cents"], buttons=[confirm, cancel])

    async def on_confirm(click):
        view.stop()
        try:
            service.request_withdrawal(quote)
        except PaymentError as exc:
            return await click.response.edit_message(view=notice("Saque Não Registrado", str(exc), RED))
        await click.response.edit_message(view=notice(
            "Saque em Andamento",
            "Seu saque já foi solicitado. Em breve, o dinheiro será depositado na sua conta bancária."))

    async def on_cancel(click):
        view.stop()
        await click.response.edit_message(view=notice("Saque Cancelado"))

    confirm.callback, cancel.callback = on_confirm, on_cancel
    await interaction.response.send_message(view=view, ephemeral=True)


def withdrawal_request(amount_cents, **kwargs):
    return notice("Solicitar Saque", f"* **Valor:** {brl(amount_cents)}", **{"timeout": 120, **kwargs})


def withdrawal_notice(row):
    return notice("Saque Concluído", "Seu saque foi processado com sucesso.", PURPLE, f"Saque #{row['id']}")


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
                       " FROM transactions WHERE guild_id=? AND status IN ('released','split')", guild_id)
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
            text(f"## {SECTIONS[section]}"), text(body), discord.ui.Separator(),
            discord.ui.ActionRow(select),
            discord.ui.ActionRow(
                self.button("Anterior", lambda i: self.show(i, page=max(0, page - 1))),
                self.button("Próxima", lambda i: self.show(i, page=page + 1))),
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


# ============================================================
# COMANDOS DA EQUIPE (somente administradores)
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

        command = app_commands.command(name=name, description=description)(callback)
        command.guild_only = True
        COMMANDS.append(command)
        return command
    return wrap


async def apply_to_transaction(interaction, reference, operation, done):
    row = service.find(interaction.guild_id, reference)
    row = operation(row["id"], interaction.user.id, interaction.guild_id)
    log.info("Ação de %s na transação %s: %s.", interaction.user.id, row["id"], row["status"])
    await interaction.response.defer(ephemeral=True)
    await sync(row["id"])
    await reply(interaction, f"{row['ticket_code']}, transação #{row['id']}: {done}")


@app_commands.command(name="confirmar_pagamento", description="Confirma o pagamento recebido de uma negociação.")
@app_commands.guild_only()
@app_commands.describe(id="Opcional: sem ID, aprova o pagamento do ticket onde o comando foi usado")
async def confirmar_pagamento(interaction: discord.Interaction, id: str | None = None):
    if not await is_finance_admin(interaction):
        return
    try:
        reference = (id or "").strip()
        if not reference:
            row = service.current(interaction.channel_id)
            if not row or row["guild_id"] != interaction.guild_id:
                raise PaymentError("Não há cobrança neste canal. Use o comando dentro do ticket ou informe o ID.")
            reference = str(row["id"])
        await apply_to_transaction(interaction, reference, service.confirm_payment, "pagamento aprovado.")
    except PaymentError as exc:
        await reply(interaction, str(exc))


@admin_command("confirmar_entrega", "Confirma o recebimento no lugar do comprador.")
async def confirmar_entrega(interaction, reference):
    await apply_to_transaction(interaction, reference, service.confirm_delivery, "saldo liberado ao vendedor.")


@admin_command("reembolsar", "Reembolsa um pagamento ainda não liberado.")
async def reembolsar(interaction, reference):
    await apply_to_transaction(interaction, reference, service.refund, "reembolso registrado.")


@admin_command("confirmar_saque", "Marca um saque como pago, depois de enviar o PIX (ID da solicitação).")
async def confirmar_saque(interaction, reference):
    number = reference.lstrip("#")
    if not number.isdigit() or len(number) > 12:
        raise PaymentError("Informe o número da solicitação de saque.")
    row = service.complete_withdrawal(int(number), interaction.user.id, interaction.guild_id)
    log.info("Saque %s concluído por %s.", row["id"], interaction.user.id)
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


COMMANDS += [confirmar_pagamento, carteira, sacar]
