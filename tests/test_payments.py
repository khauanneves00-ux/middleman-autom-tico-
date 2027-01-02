"""Testes dos pagamentos. Sem rede e sem credenciais.

Rodar: python -m unittest discover -s tests
"""
import asyncio
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_PATH"] = os.path.join(tempfile.mkdtemp(), "bot.db")

import discord  # noqa: E402

import main  # noqa: E402
import perfil
from payments import db, money, ui  # noqa: E402
from payments.service import PaymentError, PaymentService  # noqa: E402
from payments.manual import ManualGateway  # noqa: E402

GUILD, CHANNEL, BUYER, SELLER, ADMIN, OTHER = 1, 100, 11, 22, 33, 44


def _walk(components):
    for component in components:
        yield component
        yield from _walk(component.get("components", []))


def rendered(view):
    return "\n".join(str(c.get("content", "")) + str(c.get("label", "")) for c in _walk(view.to_components()))


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "t.db")
        self.service = PaymentService(db.Database(self.path), ManualGateway())

    def negotiation(self, channel=CHANNEL, price=3_500, fee=200, code="MM-000001"):
        return self.service.open_negotiation(
            guild_id=GUILD, channel_id=channel, ticket_code=code, buyer_id=BUYER, seller_id=SELLER,
            product="Conta de jogo", price_cents=price, mm_fee_cents=fee)

    def paid(self, **kwargs):
        tx = self.negotiation(**kwargs)
        return self.service.confirm_payment(tx, ADMIN, GUILD)

    def released(self, **kwargs):
        return self.service.confirm_receipt(self.paid(**kwargs)["id"], BUYER)

    def withdraw(self, cents, user=SELLER):
        return self.service.request_withdrawal(
            self.service.quote_withdrawal(GUILD, user, cents, "chave-ficticia", "evp"))

    def wallet(self, user=SELLER):
        return self.service.wallet(user)


class Charges(Base):
    def test_charge_has_only_the_middleman_fee(self):
        row = self.service.tx(self.negotiation())
        self.assertEqual((row["price_cents"], row["mm_fee_cents"], row["gateway_fee_cents"], row["total_cents"],
                          row["seller_cents"], row["status"]), (3500, 200, 0, 3700, 3500, "pending"))
        self.assertEqual(row["pix_code"], f"MM-000001-3700-{row['id']}")

    def test_code_is_unique_and_no_gateway_limit(self):
        first = self.service.tx(self.negotiation())
        second = self.service.tx(self.negotiation(channel=101, price=500_000, code="MM-000002"))
        self.assertNotEqual(first["pix_code"], second["pix_code"])
        self.assertEqual(second["total_cents"], 500_200)

    def test_one_negotiation_per_ticket(self):
        self.assertEqual(self.negotiation(), self.negotiation())

    def test_parse_and_format(self):
        self.assertEqual(money.parse_cents("R$ 1.234,56"), 123456)
        self.assertIsNone(money.parse_cents("cem reais"))
        self.assertEqual(money.brl(3700), "R$ 37,00")


class PaymentAndDelivery(Base):
    def test_payment_is_registered_once(self):
        row = self.paid()
        self.assertEqual((row["status"], self.wallet()["pending_cents"], self.wallet()["available_cents"]),
                         ("paid", 3500, 0))
        with self.assertRaisesRegex(PaymentError, "não está aguardando pagamento"):
            self.service.confirm_payment(row["id"], ADMIN, GUILD)
        self.assertEqual(len(self.service.statement(SELLER)), 1)

    def test_no_release_before_payment(self):
        tx = self.negotiation()
        for call in (lambda: self.service.confirm_receipt(tx, BUYER),
                     lambda: self.service.confirm_delivery(tx, ADMIN, GUILD)):
            with self.assertRaises(PaymentError):
                call()
        self.assertEqual(self.wallet()["available_cents"], 0)

    def test_only_buyer_releases_full_amount_once(self):
        row = self.paid()
        for user in (SELLER, ADMIN, OTHER):
            with self.assertRaises(PaymentError):
                self.service.confirm_receipt(row["id"], user)
        self.service.mark_delivered(row["id"], SELLER)
        self.service.confirm_receipt(row["id"], BUYER)
        for call in (lambda: self.service.confirm_receipt(row["id"], BUYER),
                     lambda: self.service.confirm_delivery(row["id"], ADMIN, GUILD)):
            with self.assertRaises(PaymentError):
                call()
        wallet = self.wallet()
        self.assertEqual((wallet["pending_cents"], wallet["available_cents"], wallet["received_cents"]), (0, 3500, 3500))

    def test_dispute_blocks_until_admin_decides(self):
        row = self.paid()
        self.service.open_dispute(row["id"], BUYER, "não recebi o produto")
        with self.assertRaisesRegex(PaymentError, "disputa"):
            self.service.confirm_receipt(row["id"], BUYER)
        with self.assertRaisesRegex(PaymentError, "disputa"):
            self.service.confirm_delivery(row["id"], ADMIN, GUILD)
        with self.assertRaisesRegex(PaymentError, "participa"):
            self.service.resolve(row["id"], "release", SELLER, "eu mesmo", GUILD)
        self.service.resolve(row["id"], "release", ADMIN, "produto entregue", GUILD)
        self.assertEqual(self.wallet()["available_cents"], 3500)

    def test_refund_once_and_never_after_release(self):
        row = self.paid()
        self.service.refund(row["id"], ADMIN, GUILD)
        with self.assertRaises(PaymentError):
            self.service.refund(row["id"], ADMIN, GUILD)
        self.assertEqual((self.wallet()["pending_cents"], self.wallet()["available_cents"]), (0, 0))
        other = self.released(channel=101, code="MM-000002")
        with self.assertRaises(PaymentError):
            self.service.refund(other["id"], ADMIN, GUILD)
        self.assertEqual(self.wallet()["available_cents"], 3500)

    def test_other_guild_cannot_touch(self):
        tx = self.negotiation()
        with self.assertRaises(PaymentError):
            self.service.confirm_payment(tx, ADMIN, 999)
        with self.assertRaises(PaymentError):
            self.service.find(999, "MM-000001")


class Withdrawals(Base):
    def test_full_cycle_without_any_fee(self):
        self.released()
        row = self.withdraw(3500)
        self.assertEqual((row["status"], row["fee_cents"], row["debit_cents"]), ("pending", 0, 3500))
        self.assertEqual((self.wallet()["available_cents"], self.wallet()["withdrawing_cents"]), (0, 3500))
        self.assertEqual(self.service.complete_withdrawal(row["id"], ADMIN, GUILD)["status"], "paid")
        with self.assertRaises(PaymentError):
            self.service.complete_withdrawal(row["id"], ADMIN, GUILD)
        self.assertEqual((self.wallet()["withdrawing_cents"], self.wallet()["withdrawn_cents"]), (0, 3500))
        self.assertEqual([e["kind"] for e in reversed(self.service.statement(SELLER))],
                         ["payment_reserved", "released", "withdraw_reserved", "withdraw_paid"])

    def test_cannot_withdraw_pending_or_more_than_available(self):
        self.paid()
        with self.assertRaisesRegex(PaymentError, "insuficiente"):
            self.withdraw(100)
        self.released(channel=101, code="MM-000002")
        for cents in (3501, 0, -1):
            with self.assertRaises(PaymentError):
                self.withdraw(cents)

    def test_double_submit_and_second_open_request(self):
        self.released()
        quote = self.service.quote_withdrawal(GUILD, SELLER, 1000, "x", "evp")
        self.service.request_withdrawal(quote)
        with self.assertRaises(PaymentError):
            self.service.request_withdrawal(quote)
        with self.assertRaisesRegex(PaymentError, "em andamento"):
            self.withdraw(1000)
        self.assertEqual(self.wallet()["available_cents"], 2500)


class DiscordAndBot(Base):
    """Telas e comandos montados pela biblioteca, sem conectar ao Discord."""
    def setUp(self):
        super().setUp()
        main.init_database()
        ui.service, ui.guild_id_enabled, ui.bot = self.service, 0, main.bot
        ui.core = {name: getattr(main, name) for name in (
            "get_config", "get_ticket", "is_admin_member", "is_staff_member", "role_ids_to_list",
            "calculate_middleman_fee")}
        ui.core["finalize_ticket"] = mock.AsyncMock(return_value=True)
        patcher = mock.patch.object(ui, "STEP_DELAY", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sent = mock.AsyncMock(return_value=SimpleNamespace(id=555))
        self.edit = mock.AsyncMock()
        self.channel = SimpleNamespace(
            id=CHANNEL, guild=SimpleNamespace(id=GUILD), mention="#ticket", send=self.sent,
            get_partial_message=lambda _id: SimpleNamespace(edit=self.edit))
        self.dm = mock.AsyncMock(return_value=True)
        for name, value in (("get_channel", mock.AsyncMock(return_value=self.channel)), ("send_dm", self.dm)):
            patcher = mock.patch.object(ui, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        ui.service = None

    def interaction(self, user, admin=False, channel=CHANNEL):
        done = []

        async def answer(*_args, **_kwargs):
            done.append(True)

        response = SimpleNamespace(
            is_done=lambda: bool(done), send_message=mock.AsyncMock(side_effect=answer),
            defer=mock.AsyncMock(side_effect=answer), edit_message=mock.AsyncMock(side_effect=answer))
        member = mock.Mock(spec=discord.Member)
        member.id, member.roles = user, []
        member.guild_permissions = discord.Permissions(administrator=admin)
        return SimpleNamespace(user=member, guild_id=GUILD, guild=self.channel.guild, channel_id=channel,
                               channel=self.channel, response=response, followup=SimpleNamespace(send=mock.AsyncMock()))

    def answer(self, interaction):
        calls = interaction.response.send_message.call_args_list + interaction.followup.send.call_args_list
        return calls[-1].args[0]

    async def command(self, command, reference, user=ADMIN, admin=True):
        interaction = self.interaction(user, admin)
        await command.callback(interaction, reference)
        return self.answer(interaction)

    async def test_confirmation_flow_cleans_up_and_opens_payment(self):
        data = {"payer": BUYER, "receiver": SELLER, "stage": "review", "item": "Skin", "amount": "R$ 35,00",
                "ticket_code": "MM-000009"}
        deleted = []

        def message(number):
            item = SimpleNamespace(id=number)
            item.delete = mock.AsyncMock(side_effect=lambda: deleted.append(number))
            return item

        summary, original = message(1), message(2)
        data["summary_message"] = summary
        data["stage_messages"] = {1: summary, 2: original}
        data["workflow_message"] = original
        self.channel.purge = mock.AsyncMock(side_effect=lambda **_: deleted.append("purge"))
        pause = mock.AsyncMock(side_effect=lambda seconds: deleted.append(seconds))
        with mock.patch.dict(main.negotiations, {CHANNEL: data}), \
                mock.patch.object(main, "mark_ticket_activity"), mock.patch.object(main, "send_log", mock.AsyncMock()), \
                mock.patch.object(main.asyncio, "sleep", pause), \
                mock.patch.object(main, "get_ticket", return_value={"guild_id": GUILD}):
            view = main.confirmation_layout(CHANNEL)
            buttons = [i for i in view.walk_children() if isinstance(i, discord.ui.Button)]
            self.assertEqual([b.label for b in buttons], ["Confirmar"])  # não existe cancelar

            async def click(user):
                interaction = self.interaction(user)
                interaction.message = original
                before = self.sent.await_count
                await buttons[0].callback(interaction)
                interaction.response.edit_message.assert_not_called()
                if self.sent.await_count > before:
                    return rendered(self.sent.call_args_list[before].kwargs["view"])
                return interaction.response.send_message.call_args.args[0]

            self.assertEqual(await click(OTHER), "Somente o comprador e o vendedor podem confirmar.")
            self.assertIn(f"<@{BUYER}> confirmou com sucesso", await click(BUYER))
            self.assertIsNone(self.service.current(CHANNEL))
            self.assertEqual(await click(BUYER), "Sua confirmação já foi registrada.")
            self.assertIn("Solicitação Confirmada", await click(SELLER))
            self.assertEqual(await click(SELLER), "A negociação já foi confirmada.")
        row = self.service.current(CHANNEL)
        self.assertEqual((row["status"], row["price_cents"]), ("pending", 3500))
        self.assertEqual(deleted, ["purge", 5])
        posted = [rendered(c.kwargs["view"]) for c in self.sent.call_args_list]
        self.assertIn("Informações do Middleman", posted[-2])
        self.assertIn("**Valor Total:** R$ 35,00", posted[-2])
        self.assertIn("Pagamento do Middleman", posted[-1])

    async def test_screens_are_short_and_have_no_gateway_fee(self):
        row = self.service.tx(self.negotiation())
        charge = rendered(ui.charge_view(row))
        for part in ("# Pagamento do Middleman", "**Status:** Pendente", "QR Code", "Copiar PIX", "Verificar Pagamento"):
            self.assertIn(part, charge)
        for removed in ("Pagador", "Recebedor"):
            self.assertNotIn(removed, charge)
        approved = rendered(ui.charge_view(self.service.confirm_payment(row["id"], ADMIN, GUILD)))
        self.assertIn("**Status:** Pago", approved)
        self.assertNotIn("QR Code", approved)
        screens = [charge, approved, rendered(ui.andamento_view(row)), rendered(ui.wallet_view(SELLER)),
                   ]
        request = rendered(ui.withdrawal_request(100))
        for hidden in ("Status", "Saque #"):
            self.assertNotIn(hidden, request)
        top, container = ui.success_view(row).to_components()
        self.assertEqual(top["content"], f"<@{BUYER}> <@{SELLER}>")
        self.assertIn("o valor está retido", str(container))
        top, container = ui.charge_view(row).to_components()
        self.assertEqual(top["content"], f"<@{BUYER}>")
        self.assertNotIn(f"<@{BUYER}>", str(container))
        screens += [rendered(ui.FinanceView(GUILD, section)) for section in ui.SECTIONS]
        ticket = [charge, approved, rendered(ui.andamento_view(row))]
        for screen in ticket:
            for hidden in ("MM-000001",):
                self.assertNotIn(hidden, screen)
        for screen in screens:
            for word in ("SIMULAÇÃO", "fictíci"):
                self.assertNotIn(word, screen)
            for forbidden in ("Gateway:", "Taxa Da Gateway", "Taxa de saque", "RZMPay"):
                self.assertNotIn(forbidden, screen)

    async def test_buttons(self):
        tx = self.negotiation()
        for action, expected in (("copy", "ainda não está disponível"), ("qr", "ainda não está disponível"), ("check", "Pendente")):
            interaction = self.interaction(BUYER)
            await ui.handle_button(interaction, action, tx)
            self.assertIn(expected, self.answer(interaction))
        with self.assertRaises(PaymentError):
            await ui.handle_button(self.interaction(OTHER), "copy", tx)
        with self.assertRaises(PaymentError):
            await ui.handle_button(self.interaction(BUYER, channel=999), "copy", tx)

    async def test_commands_require_admin(self):
        self.negotiation()
        for command in (ui.confirmar_pagamento, ui.confirmar_entrega, ui.reembolsar, ui.confirmar_saque,
                        ui.consultar_transacao):
            self.assertIn("permissão", await self.command(command, "1", user=BUYER, admin=False))
        self.assertEqual(self.service.tx(1)["status"], "pending")

    async def test_confirm_payment_without_id_uses_the_ticket(self):
        tx = self.negotiation()
        self.sent.side_effect = [SimpleNamespace(id=n) for n in range(555, 565)]
        self.assertIn("aprovado", await self.command(ui.confirmar_pagamento, None))
        self.assertEqual(self.service.tx(tx)["status"], "paid")

    async def test_complete_flow(self):
        tx = self.negotiation()
        self.sent.side_effect = [SimpleNamespace(id=n) for n in range(555, 565)]
        await ui.sync(tx)
        self.assertIn("aprovado", await self.command(ui.confirmar_pagamento, "MM-000001"))
        self.assertTrue(self.edit.called)  # painel original atualizado
        self.assertIn("aguardando", await self.command(ui.confirmar_pagamento, str(tx)))
        confirm = self.interaction(BUYER)
        await ui.handle_button(confirm, "confirm_yes", tx)
        self.assertEqual(self.dm.call_args.args[0], SELLER)
        self.assertIsNotNone(self.service.tx(tx)["delete_at"])
        row = self.withdraw(3500)
        self.assertIn("avisado", await self.command(ui.confirmar_saque, str(row["id"])))
        self.assertIn("não está pendente", await self.command(ui.confirmar_saque, str(row["id"])))
        self.assertIn("MM-000001", await self.command(ui.consultar_transacao, f"#{tx}"))
        self.assertEqual(self.wallet()["withdrawn_cents"], 3500)
        posted = [rendered(c.kwargs["view"]) for c in self.sent.call_args_list]
        order = ["Informações do Middleman", "Pagamento do Middleman", "Pagamento Confirmado com Sucesso!",
                 "Protocolos de Segurança", "Atendimento em Andamento", "Pagamento liberado com sucesso!",
                 "Middleman Concluído"]
        self.assertEqual(len(posted), len(order))
        for title, screen in zip(order, posted):
            self.assertIn(title, screen)
        final = rendered(self.edit.call_args.kwargs["view"])
        self.assertIn("Atendimento em Andamento", final)
        self.assertNotIn("Liberar Dinheiro\n", final)
        self.assertNotIn("mmpay:", str(self.edit.call_args.kwargs["view"].to_components()))

    async def test_setup_needs_no_credentials_and_uses_separate_database(self):
        ui.service = None
        bot = mock.MagicMock()
        bot.wait_until_ready = mock.AsyncMock(side_effect=asyncio.CancelledError)
        main_db = os.path.join(tempfile.mkdtemp(), "intermediacao.db")
        with mock.patch.dict(os.environ, {"PAYMENTS_GUILD_ID": ""}):
            await ui.setup(bot, ui.core, main_db)
        bot._payments_task.cancel()
        bot._payments_delete_task.cancel()
        self.assertTrue(ui.service.db.path.endswith("intermediacao-pagamentos.db"))
        self.assertTrue(ui.enabled(GUILD))
        names = {call.args[0].name for call in bot.tree.add_command.call_args_list}
        self.assertEqual(names, {"confirmar_pagamento", "confirmar_entrega", "confirmar_saque", "reembolsar",
                                 "consultar_transacao", "carteira", "sacar"})


class Profile(Base):
    def test_only_released_sales_count_and_ranks_by_money(self):
        month = perfil.month_start()
        empty = self.service.profile_stats(GUILD, SELLER, month)
        self.assertEqual(empty, {"trades": 0, "total_cents": 0, "rank": None, "biggest_cents": 0,
                                 "month_cents": 0, "month_rank": None})
        for number, cents in enumerate((5000, 6000, 3000), 1):
            self.released(channel=number, code=f"MM-{number}", price=cents)
        old = self.released(channel=4, code="MM-4", price=20000)
        self.service.db.run("UPDATE transactions SET released_at='2000-01-01T00:00:00+00:00', seller_id=? WHERE id=?",
                            OTHER, old["id"])
        self.negotiation(channel=5, code="MM-5")  # aguardando pagamento
        self.paid(channel=6, code="MM-6")  # ainda não concluída
        refunded = self.paid(channel=7, code="MM-7")
        self.service.refund(refunded["id"], ADMIN, GUILD)
        split = self.paid(channel=8, code="MM-8")
        self.service.open_dispute(split["id"], BUYER, "problema na entrega")
        self.service.resolve(split["id"], "split", ADMIN, "ambos", GUILD)

        self.assertEqual(self.service.profile_stats(GUILD, SELLER, month),
                         {"trades": 3, "total_cents": 14000, "rank": 2, "biggest_cents": 6000,
                          "month_cents": 14000, "month_rank": 1})
        other = self.service.profile_stats(GUILD, OTHER, month)
        self.assertEqual((other["rank"], other["month_rank"], other["month_cents"]), (1, None, 0))
        buyer = self.service.profile_stats(GUILD, BUYER, month)
        self.assertEqual((buyer["trades"], buyer["total_cents"], buyer["rank"]), (4, 0, None))
        self.assertEqual(self.service.profile_stats(999, SELLER, month)["trades"], 0)

    def test_month_starts_at_brasilia_midnight(self):
        moment = main.datetime(2027, 2, 1, 2, 0, tzinfo=main.timezone.utc)  # ainda é janeiro no Brasil
        self.assertEqual(perfil.month_start(moment), "2027-01-01T03:00:00+00:00")


class ItemAndAmount(Base):
    async def test_goes_straight_to_the_summary(self):
        data = {"payer": BUYER, "receiver": SELLER, "stage": "item", "item": None, "amount": None,
                "workflow_message": SimpleNamespace(id=1, delete=mock.AsyncMock()), "stage_messages": {}}
        posted = []

        async def send(content=None, view=None):
            message = SimpleNamespace(id=50 + len(posted), view=view, content=content,
                                      edit=mock.AsyncMock(), delete=mock.AsyncMock())
            posted.append(message)
            return message

        channel = SimpleNamespace(id=CHANNEL, send=send)

        def say(user, content):
            return main.on_message(SimpleNamespace(
                id=900 + user, author=SimpleNamespace(id=user, bot=False), guild=True, channel=channel,
                content=content, delete=mock.AsyncMock()))

        with mock.patch.dict(main.negotiations, {CHANNEL: data}), \
                mock.patch.object(main, "mark_ticket_activity"), \
                mock.patch.object(main.bot, "process_commands", mock.AsyncMock()), \
                mock.patch.object(main.asyncio, "sleep", mock.AsyncMock()), \
                mock.patch.object(main, "get_ticket", return_value={"guild_id": GUILD}), \
                mock.patch.object(main, "calculate_middleman_fee", return_value=(main.Decimal("2"), "R$ 2,00", "")):
            await say(SELLER, "Skin rara")
            self.assertEqual((data["stage"], data["item"]), ("amount", "Skin rara"))
            await say(BUYER, "150")
            self.assertEqual((data["stage"], data["amount"]), ("review", "150,00"))
            screens = [rendered(m.view) for m in posted]
            self.assertFalse(any("Conferência" in screen or "Editar" in screen for screen in screens))
            summary = rendered(data["summary_message"].view)
            for part in ("# ", "* **Item:** Skin rara", "* **Valor:** R$ 150,00"):
                self.assertIn(part, summary)


class Collapsibles(Base):
    async def test_sections_start_closed_and_buttons_stay_outside(self):
        ui.core = {"get_config": lambda _guild: {}}
        row = self.service.tx(self.negotiation())
        boxes = [view.to_components()[0] for view in (ui.protocols_view(row), ui.andamento_view(row))]
        for box, hidden in zip(boxes, ("Compartilhamento de Informações", "Solicitar Suporte:")):
            section = next(c for c in box["components"] if c["type"] == 24)["items"][0]
            self.assertFalse(section["expanded"])
            self.assertIn(hidden, section["components"][0]["content"])
            self.assertTrue(box["components"][0]["content"].startswith("# "))
        self.assertEqual([c["type"] for c in boxes[1]["components"]], [10, 24, 1])

        # Ao clicar, o discord.py relê a mensagem: o tipo 24 não pode impedir de achar o botão.
        message = SimpleNamespace(components=[discord.components._component_factory(c) for c in boxes])
        found = discord.ui.LayoutView.from_message(message, timeout=None)
        ids = {getattr(i, "custom_id", None) for i in found.walk_children()}
        self.assertTrue({"mmpay:confirm:1", "mmpay:dispute:1", "mmpay:support:1"} <= ids)


class FakeChannel:
    """Canal que guarda o que foi enviado e editado, como o Discord faria."""
    def __init__(self, channel_id):
        self.id, self.guild, self.messages, self.deleted = channel_id, SimpleNamespace(id=GUILD), {}, False
        self.mention, self.order = f"<#{channel_id}>", []

    async def send(self, content=None, view=None, **_):
        number = self.id * 1000 + len(self.order)
        self.messages[number] = view or content
        self.order.append(number)
        return SimpleNamespace(id=number)

    def get_partial_message(self, number):
        async def edit(view, **_):
            self.messages[number] = view
        return SimpleNamespace(edit=edit)

    def screens(self):
        return [rendered(m) if hasattr(m, "to_components") else str(m) for m in (self.messages[n] for n in self.order)]


STAFF, STAFF_2, DISPUTES, SUPPORT, LOGS = 55, 66, 300, 400, 500


class StaffFlows(Base):
    def setUp(self):
        super().setUp()
        main.init_database()
        self.channels = {n: FakeChannel(n) for n in (CHANNEL, DISPUTES, SUPPORT, LOGS)}
        self.cfg = {"admin_role_ids": "", "staff_role_ids": "77", "log_channel_id": LOGS,
                    "dispute_channel_id": DISPUTES, "support_channel_id": SUPPORT,
                    "middleman_protocols_intro": "", "middleman_protocols": ""}
        ui.service, ui.guild_id_enabled, ui.bot = self.service, 0, main.bot
        ui.core = {"get_config": lambda _g: self.cfg, "role_ids_to_list": main.role_ids_to_list,
                   "is_admin_member": lambda *_: False, "is_staff_member": lambda m, _c: m.id in (STAFF, STAFF_2),
                   "get_ticket": lambda _c: {"guild_id": GUILD}, "finalize_ticket": mock.AsyncMock(return_value=True),
                   "calculate_middleman_fee": main.calculate_middleman_fee}
        for name, value in (("get_channel", mock.AsyncMock(side_effect=self.channels.get)),
                            ("send_dm", mock.AsyncMock(return_value=True))):
            patcher = mock.patch.object(ui, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(ui, "STEP_DELAY", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        ui.service = None

    def click(self, user, channel=CHANNEL):
        member = SimpleNamespace(id=user, display_name=f"user{user}")
        response = SimpleNamespace(is_done=lambda: False, send_message=mock.AsyncMock(),
                                   edit_message=mock.AsyncMock(), defer=mock.AsyncMock(), send_modal=mock.AsyncMock())
        return SimpleNamespace(user=member, guild_id=GUILD, channel_id=channel, response=response,
                               followup=SimpleNamespace(send=mock.AsyncMock()))

    async def start(self):
        tx = self.paid()["id"]
        await ui.sync(tx)
        return tx

    async def dispute(self, tx, user=BUYER):
        modal = ui.DisputeModal(tx)
        modal.reason._value = "O item não foi entregue."
        await modal.on_submit(self.click(user))

    async def test_messages_arrive_in_order_once(self):
        tx = await self.start()
        await ui.sync(tx)
        screens = self.channels[CHANNEL].screens()
        self.assertEqual(len(screens), 4)  # cobrança e as três depois do pagamento
        for title, screen in zip(("Pagamento do Middleman", "Confirmado com Sucesso!",
                                  "Protocolos de Segurança", "Atendimento em Andamento"), screens):
            self.assertIn(title, screen)

    async def test_custom_protocols_and_default(self):
        row = self.paid()
        self.assertIn("Comprovação da Entrega", rendered(ui.protocols_view(row)) +
                      str(ui.protocols_view(row).to_components()))
        self.cfg["middleman_protocols"] = "Texto do servidor"
        self.assertIn("Texto do servidor", str(ui.protocols_view(row).to_components()))

    async def test_dispute_blocks_both_wallets_and_buyer_wins(self):
        self.released(channel=101, code="MM-000002")  # saldo antigo do vendedor
        tx = await self.start()
        await self.dispute(tx)
        screens = self.channels[CHANNEL].screens()
        self.assertIn("Disputa Solicitada com Sucesso!", screens[-1])
        self.assertFalse(any("Finalizar Disputa" in s or "Controle Da Equipe" in s for s in screens))
        for label in ("Liberar Dinheiro", "Abrir Disputa", "Solicitar Suporte"):
            self.assertIn(label, screens[3])  # os botões continuam visíveis
        for action, user in (("confirm", BUYER), ("confirm_yes", BUYER), ("dispute", SELLER), ("support", SELLER)):
            click = self.click(user)
            await ui.handle_button(click, action, tx)
            self.assertIn("Negociação em Disputa!", rendered(click.response.send_message.call_args.kwargs["view"]))
        self.assertIsNone(self.service.db.one("SELECT 1 FROM support_requests"))
        with self.assertRaisesRegex(PaymentError, "finalizar disputa"):
            self.service.refund(tx, ADMIN, GUILD)
        card = self.channels[DISPUTES].screens()[-1]  # antes dele vai a menção, em mensagem separada
        for part in ("Solicitação de Disputa", "Informações do Middleman", "Detalhes da Disputa", "`MM-000001`",
                     f"<@{BUYER}>", "O item não foi entregue.", "Aguardando a equipe", "Assumir Disputa",
                     "Visualizar Ticket"):
            self.assertIn(part, card)
        for user in (BUYER, SELLER):
            self.assertTrue(self.service.balances(user)["blocked"])
        self.assertEqual((self.service.balances(SELLER)["available_cents"],
                          self.service.balances(SELLER)["blocked_cents"]), (0, 7000))
        with self.assertRaisesRegex(PaymentError, "bloqueada"):
            self.withdraw(100)
        with self.assertRaisesRegex(PaymentError, "disputa"):
            self.service.confirm_receipt(tx, BUYER)

        dispute = self.service.db.one("SELECT id FROM disputes")["id"]
        view = self.click(STAFF, DISPUTES)
        await ui.handle_staff(view, "view", "dispute", dispute)
        self.assertIn(f"/{GUILD}/{CHANNEL}", view.response.send_message.call_args.args[0])
        self.assertIsNone(self.service.db.one("SELECT staff_id FROM disputes")["staff_id"])
        for user in (OTHER, BUYER):
            with self.assertRaises(PaymentError):
                await ui.handle_staff(self.click(user, DISPUTES), "take", "dispute", dispute)
        self.assertNotIn("Copiar Código", card)
        ui.send_dm.assert_not_called()
        await ui.handle_staff(self.click(STAFF, DISPUTES), "take", "dispute", dispute)
        self.assertEqual([c.args[0] for c in ui.send_dm.call_args_list], [BUYER, SELLER])
        link = ui.send_dm.call_args.args[1].to_components()
        self.assertIn(f"/channels/{GUILD}/{CHANNEL}", str(link))
        with self.assertRaisesRegex(PaymentError, "já foi assumido"):
            await ui.handle_staff(self.click(STAFF_2, DISPUTES), "take", "dispute", dispute)
        self.assertEqual(ui.send_dm.call_count, 2)  # sem DM repetida
        self.assertIn("Disputa Assumida pela Equipe", self.channels[CHANNEL].screens()[-1])

        for user in (BUYER, SELLER, OTHER):
            with self.assertRaises(PaymentError):
                await ui.handle_button(self.click(user), "win_buyer", tx)
            denied = self.click(user)
            await ui.finish_dispute_command(denied)
            self.assertNotIn("view", denied.response.send_message.call_args.kwargs)
        ask = self.click(STAFF)
        await ui.finish_dispute_command(ask)
        choices = ask.response.send_message.call_args.kwargs["view"]
        self.assertEqual([i.custom_id for i in choices.walk_children() if getattr(i, "custom_id", None)], [f"mmpay:win_buyer:{tx}", f"mmpay:win_seller:{tx}", f"mmpay:win_both:{tx}"])
        await ui.handle_button(self.click(STAFF), "win_buyer", tx)
        with self.assertRaisesRegex(PaymentError, "já foi finalizada"):
            await ui.handle_button(self.click(STAFF), "win_seller", tx)
        row = self.service.db.one("SELECT * FROM disputes")
        self.assertEqual((row["winner_id"], row["resolved_by"], row["amount_cents"]), (BUYER, STAFF, 3500))
        self.assertEqual(self.service.balances(BUYER)["available_cents"], 3500)  # sem a taxa
        self.assertEqual([c.args[0] for c in ui.send_dm.call_args_list[2:]], [BUYER])  # DM do reembolso
        self.assertIn("R$ 35,00", rendered(ui.send_dm.call_args.args[1]))
        self.assertLess(self.service.tx(tx)["delete_at"], ui.later(1.1))
        self.assertIn("Disputa Resolvida", self.channels[CHANNEL].screens()[-2])
        await ui.sync(tx)
        self.assertEqual(ui.send_dm.call_count, 3)
        self.assertEqual(self.service.balances(SELLER)["available_cents"], 3500)
        self.assertFalse(self.service.balances(SELLER)["blocked"])
        self.assertIsNotNone(self.service.tx(tx)["delete_at"])
        self.assertNotIn("Liberar Dinheiro", self.channels[CHANNEL].screens()[3])
        self.assertIn("Finalizada", self.channels[DISPUTES].screens()[-1])

    async def test_seller_wins_and_other_dispute_keeps_block(self):
        other = self.paid(channel=101, code="MM-000002")["id"]
        self.service.open_dispute(other, BUYER, "outra disputa aberta")
        tx = await self.start()
        await self.dispute(tx, SELLER)
        await ui.handle_button(self.click(STAFF), "win_seller", tx)
        self.assertEqual(self.service.wallet(SELLER)["available_cents"], 3500)
        self.assertTrue(self.service.balances(SELLER)["blocked"])  # a outra continua aberta

    async def test_refund_dm_goes_out_even_without_the_ticket(self):
        tx = await self.start()
        self.service.refund(tx, ADMIN, GUILD)
        del self.channels[CHANNEL]
        await ui.sync(tx)
        await ui.sync(tx)
        self.assertEqual([c.args[0] for c in ui.send_dm.call_args_list], [BUYER])

    async def test_resolved_card_wallet_and_single_credit_for_each_winner(self):
        for action, winner, other, message in (
                ("win_buyer", BUYER, SELLER, "reembolsado e creditado na carteira Moon Wallet do comprador"),
                ("win_seller", SELLER, BUYER, "liberado e creditado na carteira Moon Wallet do vendedor")):
            with self.subTest(action):
                self.setUp()
                tx = await self.start()
                await self.dispute(tx, BUYER)
                await ui.handle_button(self.click(STAFF), action, tx)
                screen = self.channels[CHANNEL].screens()[-2]
                self.assertIn("Disputa Resolvida", screen)
                self.assertIn(message, screen)
                with self.assertRaises(PaymentError):
                    await ui.handle_button(self.click(STAFF), action, tx)
                await ui.sync(tx)
                self.assertEqual(self.service.wallet(winner)["available_cents"], 3500)
                self.assertEqual(self.service.wallet(other)["available_cents"], 0)
                self.assertEqual(sum("Disputa Resolvida" in s for s in self.channels[CHANNEL].screens()), 1)
                self.assertEqual(self.service.db.one(
                    "SELECT COUNT(*) n FROM wallet_transactions WHERE available_delta>0")["n"], 1)

    async def test_both_split_the_held_value_once(self):
        for price, buyer_half, seller_half in ((5000, 2500, 2500), (3501, 1751, 1750), (1, 1, 0)):
            with self.subTest(price):
                self.setUp()
                tx = await self.start()
                self.service.db.run("UPDATE transactions SET price_cents=?, seller_cents=? WHERE id=?", price, price, tx)
                self.service.db.run("UPDATE wallets SET pending_cents=?", price)
                await self.dispute(tx)
                await ui.handle_button(self.click(STAFF), "win_both", tx)
                for action in ("win_both", "win_buyer", "win_seller"):
                    with self.assertRaisesRegex(PaymentError, "já foi finalizada"):
                        await ui.handle_button(self.click(STAFF), action, tx)
                await ui.sync(tx)
                self.assertEqual((self.service.wallet(BUYER)["available_cents"],
                                  self.service.wallet(SELLER)["available_cents"],
                                  self.service.wallet(SELLER)["pending_cents"]), (buyer_half, seller_half, 0))
                self.assertEqual(self.service.tx(tx)["status"], "split")
                row = self.service.db.one("SELECT * FROM disputes")
                self.assertEqual((row["resolution"], row["amount_cents"]), ("split", price))
                self.assertIn("dividido igualmente", self.channels[CHANNEL].screens()[-2])
                self.assertIsNotNone(self.service.tx(tx)["delete_at"])

    async def test_ticket_closes_one_minute_after_any_dispute_result(self):
        for action in ("win_buyer", "win_seller", "win_both"):
            with self.subTest(action):
                self.setUp()
                tx = await self.start()
                await self.dispute(tx)
                await ui.handle_staff(self.click(STAFF, DISPUTES), "take", "dispute",
                                      self.service.db.one("SELECT id FROM disputes")["id"])
                self.assertIsNone(self.service.tx(tx)["delete_at"])  # pedir e assumir não iniciam o prazo
                await ui.handle_button(self.click(STAFF), action, tx)
                screens = self.channels[CHANNEL].screens()
                self.assertIn("Disputa Resolvida", screens[-2])
                self.assertIn("encerrado em 1 minuto", screens[-1])
                self.assertTrue(ui.later(0.9) < self.service.tx(tx)["delete_at"] <= ui.later(1))
                await ui.delete_due()
                ui.core["finalize_ticket"].assert_not_called()
                self.service.db.run("UPDATE transactions SET delete_at=?", ui.later(-0.1))
                await ui.delete_due()
                ui.core["finalize_ticket"].assert_awaited_once()

    async def test_deleted_ticket_dispute_is_finished_by_code(self):
        tx = await self.start()
        ui.core["get_ticket"] = lambda _c: None
        self.service.freeze_orphan(CHANNEL)
        ask = self.click(STAFF, LOGS)
        await ui.finish_dispute_command(ask, "MM-000001")
        self.assertIn("view", ask.response.send_message.call_args.kwargs)
        await ui.handle_button(self.click(STAFF, LOGS), "win_seller", tx)
        self.assertEqual(self.service.tx(tx)["status"], "released")

    async def test_support_does_not_block_and_is_assumed_once(self):
        tx = await self.start()
        await ui.handle_button(self.click(SELLER), "support", tx)
        with self.assertRaisesRegex(PaymentError, "já foi solicitado"):
            await ui.handle_button(self.click(BUYER), "support", tx)
        self.assertIn("Assumir Suporte", self.channels[SUPPORT].screens()[-1])
        self.assertFalse(self.service.is_blocked(SELLER))
        request = self.service.db.one("SELECT id FROM support_requests")["id"]
        await ui.handle_staff(self.click(STAFF, SUPPORT), "take", "support", request)
        with self.assertRaises(PaymentError):
            await ui.handle_staff(self.click(STAFF_2, SUPPORT), "take", "support", request)
        self.assertIn("Atendimento Assumido", self.channels[CHANNEL].screens()[-1])
        self.service.confirm_receipt(tx, BUYER)
        await ui.sync(tx)
        self.assertIn("Encerrado", self.channels[SUPPORT].screens()[-1])

    async def test_ticket_is_deleted_only_after_the_deadline(self):
        tx = await self.start()
        self.service.confirm_receipt(tx, BUYER)
        await ui.sync(tx)
        await ui.delete_due()
        ui.core["finalize_ticket"].assert_not_called()
        self.service.db.run("UPDATE transactions SET delete_at=?", ui.later(-1))
        await ui.delete_due()
        ui.core["finalize_ticket"].assert_awaited_once()
        self.assertIsNone(self.service.tx(tx)["delete_at"])

    async def test_wallet_panel_and_withdrawal(self):
        self.released()
        view = ui.wallet_view(SELLER)
        self.assertIn(f"**Proprietário:** <@{SELLER}>", rendered(view))
        self.assertIn("Solicitar Saque", rendered(view))
        call = self.click(SELLER)
        await ui.start_withdrawal(call, "35,00", "evp", "chave")
        view = call.response.send_message.call_args.kwargs["view"]
        self.assertIn("**Valor:** R$ 35,00", rendered(view))
        confirm = next(i for i in view.walk_children() if getattr(i, "label", "") == "Confirmar")
        click = self.click(SELLER)
        await confirm.callback(click)
        done = rendered(click.response.edit_message.call_args.kwargs["view"])
        self.assertIn("Saque em Andamento", done)
        self.assertIn("Seu saque já foi solicitado.", done)
        self.assertNotIn("35,00", done)
        ui.WithdrawModal(100)  # o formulário do botão monta sem erro


class WalletPanel(StaffFlows):
    async def test_publish_is_owner_only_in_the_configured_channel(self):
        async def run(user, channel, configured):
            self.cfg["wallet_channel_id"] = configured
            call = self.click(user, channel)
            call.guild = SimpleNamespace(owner_id=ADMIN)
            call.channel = SimpleNamespace(send=mock.AsyncMock())
            await ui.publish_wallet_panel(call)
            return call.channel.send
        for user, channel, configured in ((STAFF, LOGS, LOGS), (ADMIN, CHANNEL, LOGS), (ADMIN, LOGS, None)):
            (await run(user, channel, configured)).assert_not_called()
        view = (await run(ADMIN, LOGS, LOGS)).call_args.kwargs["view"]
        for label in ("Sacar", "Ver Saldo", "Ver Extrato"):
            self.assertIn(label, rendered(view))

    async def test_balance_statement_and_pages_are_private(self):
        self.released()
        for _ in range(6):
            row = self.withdraw(100)
            self.service.complete_withdrawal(row["id"], ADMIN, GUILD)
        call = self.click(SELLER)
        await ui.handle_wallet(call, "balance")
        call.response.send_message.assert_awaited_once_with("Seu saldo atualmente é **R$ 29,00**.", ephemeral=True)
        first, last = rendered(ui.statement_view(SELLER)), rendered(ui.statement_view(SELLER, 1))
        self.assertEqual((first.count("**Saque "), last.count("**Saque ")), (5, 1))
        self.assertIn("Próxima", first)
        other = rendered(ui.statement_view(BUYER))
        self.assertNotIn("chave-ficticia", other)
        self.assertNotIn("Próxima", other)
        modal = self.click(SELLER)
        await ui.handle_wallet(modal, "withdraw")
        self.assertIn("R$ 29,00", str(modal.response.send_modal.call_args.args[0].to_dict()))

    async def test_release_sends_conclusion_once_and_schedules_deletion(self):
        tx = await self.start()
        self.service.confirm_receipt(tx, BUYER)
        await ui.sync(tx)
        await ui.sync(tx)
        screens = self.channels[CHANNEL].screens()
        self.assertEqual(sum("Middleman Concluído" in s for s in screens), 1)
        self.assertGreater(self.service.tx(tx)["delete_at"], ui.later(4))


for _name in [n for n in vars(StaffFlows) if n.startswith("test_")]:
    setattr(WalletPanel, _name, None)


class Finalize(Base):
    """/finalizar ticket: só a equipe, nunca com dinheiro retido."""
    def setUp(self):
        super().setUp()
        main.init_database()
        ui.service, ui.guild_id_enabled = self.service, 0

    def tearDown(self):
        ui.service = None

    async def run_close(self, staff):
        member = mock.Mock(spec=discord.Member)
        member.id, member.roles, member.mention = STAFF, [], "<@55>"
        member.guild_permissions = discord.Permissions(administrator=staff)
        log_channel = mock.Mock(spec=discord.TextChannel)
        log_channel.send = mock.AsyncMock()
        self.log_channel = log_channel
        guild = SimpleNamespace(id=GUILD, get_channel=lambda _i: log_channel, get_member=lambda _i: None)
        channel = SimpleNamespace(id=CHANNEL, guild=guild, delete=mock.AsyncMock(), created_at=main.datetime.now(
            main.timezone.utc))
        interaction = SimpleNamespace(user=member, guild=guild, channel=channel,
                                      response=SimpleNamespace(send_message=mock.AsyncMock(), defer=mock.AsyncMock()),
                                      followup=SimpleNamespace(send=mock.AsyncMock()))
        cfg = {"admin_role_ids": "", "staff_role_ids": "", "log_channel_id": 9, "public_log_channel_id": None}
        with mock.patch.object(main, "get_config", return_value=cfg), \
                mock.patch.object(main, "get_ticket", return_value={"user_id": BUYER, "ticket_code": "MM-000001"}), \
                mock.patch.object(main, "remove_ticket"), mock.patch.object(main, "record_ticket_history"), \
                mock.patch.object(main, "calculate_middleman_fee", return_value=(0, "R$ 2,00", "R$ 33,00")), \
                mock.patch.object(main, "create_ticket_transcript",
                                  mock.AsyncMock(return_value=(__import__("io").BytesIO(b"x"), "t.html"))), \
                mock.patch.object(main.bot, "fetch_user", mock.AsyncMock(return_value=SimpleNamespace(
                    send=mock.AsyncMock()))) as fetch_user:
            await main.close_ticket(interaction)
            fetch_user.return_value.send.assert_not_called()  # sem recibo por DM
        answers = interaction.response.send_message.call_args_list + interaction.followup.send.call_args_list
        return channel, answers[-1].args[0]

    async def test_rules(self):
        tx = self.paid()["id"]
        channel, answer = await self.run_close(staff=False)
        self.assertIn("Somente a equipe", answer)
        channel, answer = await self.run_close(staff=True)
        self.assertIn("dinheiro retido", answer)
        channel.delete.assert_not_called()
        self.service.confirm_receipt(tx, BUYER)
        channel, answer = await self.run_close(staff=True)
        channel.delete.assert_awaited_once()
        self.assertEqual(self.service.tx(tx)["status"], "released")  # os dados ficam
        self.assertEqual(self.service.db.one("SELECT action FROM audit_log")["action"],
                         "ticket_finalizado_manualmente")

    def private_log(self):
        return str(self.log_channel.send.call_args_list[0].kwargs["view"].to_components())

    async def test_log_shows_dispute_winner_staff_and_destination(self):
        tx = self.paid()["id"]
        self.service.open_dispute(tx, BUYER, "item não entregue")
        dispute = self.service.db.one("SELECT id FROM disputes")["id"]
        self.service.assume("dispute", dispute, GUILD, STAFF, "staff")
        self.service.resolve(tx, "refund", ADMIN, "vencedor: comprador", GUILD)
        await self.run_close(staff=True)
        row, text = self.service.tx(tx), self.private_log()
        for expected in (f"**Valor Total:** R$ {main.money_text(row['price_cents'] / 100)}",
                         f"**Taxa do MM:** R$ {main.money_text(row['mm_fee_cents'] / 100)}",
                         f"Vencedor: <@{BUYER}> (Comprador)\\nID: {BUYER}",
                         f"**Atendente:** <@{ADMIN}>\\n",
                         "Valor reembolsado ao comprador."):
            self.assertIn(expected, text)
        self.assertNotIn("Após A Taxa", text)


class Migration(unittest.TestCase):
    def test_existing_data_is_preserved(self):
        main.init_database()
        main.update_config(GUILD, "ticket_limit", 7)
        db.Database(os.environ["DATABASE_PATH"])
        self.assertEqual(main.get_config(GUILD)["ticket_limit"], 7)


if __name__ == "__main__":
    unittest.main()
