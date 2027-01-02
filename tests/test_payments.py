"""Testes do ambiente de simulação. Sem rede, sem credenciais, sem dinheiro.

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
from payments import db, money, ui  # noqa: E402
from payments.service import PaymentError, PaymentService  # noqa: E402
from payments.simulado import SimulatedGateway  # noqa: E402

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
        self.service = PaymentService(db.Database(self.path), SimulatedGateway())

    def negotiation(self, channel=CHANNEL, price=3_500, fee=200, code="MM-000001"):
        return self.service.open_negotiation(
            guild_id=GUILD, channel_id=channel, ticket_code=code, buyer_id=BUYER, seller_id=SELLER,
            product="Conta de jogo", price_cents=price, mm_fee_cents=fee)

    def paid(self, **kwargs):
        tx = self.negotiation(**kwargs)
        return self.service.simulate_payment(tx, ADMIN, GUILD)

    def released(self, **kwargs):
        return self.service.confirm_receipt(self.paid(**kwargs)["id"], BUYER)

    def withdraw(self, cents, user=SELLER):
        return self.service.request_withdrawal(
            self.service.quote_withdrawal(GUILD, user, cents, "chave-ficticia", "evp"))

    def wallet(self, user=SELLER):
        return self.service.wallet(user)


class Charges(Base):
    def test_fake_charge_has_only_the_middleman_fee(self):
        row = self.service.tx(self.negotiation())
        self.assertEqual((row["price_cents"], row["mm_fee_cents"], row["gateway_fee_cents"], row["total_cents"],
                          row["seller_cents"], row["status"]), (3500, 200, 0, 3700, 3500, "pending"))
        self.assertEqual(row["pix_code"], f"PIX-SIMULACAO-MM-000001-VALOR-3700-N{row['id']}")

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
            self.service.simulate_payment(row["id"], ADMIN, GUILD)
        self.assertEqual(len(self.service.statement(SELLER)), 1)

    def test_no_release_before_payment(self):
        tx = self.negotiation()
        for call in (lambda: self.service.confirm_receipt(tx, BUYER),
                     lambda: self.service.simulate_delivery(tx, ADMIN, GUILD)):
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
                     lambda: self.service.simulate_delivery(row["id"], ADMIN, GUILD)):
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
            self.service.simulate_delivery(row["id"], ADMIN, GUILD)
        with self.assertRaisesRegex(PaymentError, "participa"):
            self.service.resolve(row["id"], "release", SELLER, "eu mesmo", GUILD)
        self.service.resolve(row["id"], "release", ADMIN, "produto entregue", GUILD)
        self.assertEqual(self.wallet()["available_cents"], 3500)

    def test_refund_once_and_never_after_release(self):
        row = self.paid()
        self.service.simulate_refund(row["id"], ADMIN, GUILD)
        with self.assertRaises(PaymentError):
            self.service.simulate_refund(row["id"], ADMIN, GUILD)
        self.assertEqual((self.wallet()["pending_cents"], self.wallet()["available_cents"]), (0, 0))
        other = self.released(channel=101, code="MM-000002")
        with self.assertRaises(PaymentError):
            self.service.simulate_refund(other["id"], ADMIN, GUILD)
        self.assertEqual(self.wallet()["available_cents"], 3500)

    def test_other_guild_cannot_touch(self):
        tx = self.negotiation()
        with self.assertRaises(PaymentError):
            self.service.simulate_payment(tx, ADMIN, 999)
        with self.assertRaises(PaymentError):
            self.service.find(999, "MM-000001")


class Withdrawals(Base):
    def test_full_cycle_without_any_fee(self):
        self.released()
        row = self.withdraw(3500)
        self.assertEqual((row["status"], row["fee_cents"], row["debit_cents"]), ("pending", 0, 3500))
        self.assertEqual((self.wallet()["available_cents"], self.wallet()["withdrawing_cents"]), (0, 3500))
        self.assertEqual(self.service.simulate_withdrawal(row["id"], ADMIN, GUILD)["status"], "paid")
        with self.assertRaises(PaymentError):
            self.service.simulate_withdrawal(row["id"], ADMIN, GUILD)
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
            "get_config", "get_ticket", "is_admin_member", "role_ids_to_list", "calculate_middleman_fee")}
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
        self.sent.side_effect = [message(3), message(5), message(4)]
        with mock.patch.dict(main.negotiations, {CHANNEL: data}), \
                mock.patch.object(main, "mark_ticket_activity"), mock.patch.object(main, "send_log", mock.AsyncMock()), \
                mock.patch.object(main, "get_ticket", return_value={"guild_id": GUILD}):
            confirm = main.WorkflowActionButton(CHANNEL, "confirm_attendance", "Confirmar")
            cancel = main.WorkflowActionButton(CHANNEL, "cancel_attendance", "Cancelar")

            async def click(button, user):
                interaction = self.interaction(user)
                interaction.message = original
                before = self.sent.await_count
                await button.callback(interaction)
                interaction.response.edit_message.assert_not_called()
                if self.sent.await_count > before:  # mensagem solta no canal, não uma resposta
                    interaction.response.send_message.assert_not_called()
                    call = self.sent.call_args_list[before]
                    self.assertEqual(list(call.kwargs), ["view"])
                    return rendered(call.kwargs["view"])
                return interaction.response.send_message.call_args.args[0]

            self.assertIn(f"<@{BUYER}> confirmou com sucesso a solicitação do Middleman.",
                          await click(confirm, BUYER))
            self.assertIsNone(self.service.current(CHANNEL))
            self.assertEqual(await click(confirm, BUYER), "Sua confirmação já foi registrada.")
            self.assertEqual(await click(cancel, BUYER), "Sua confirmação já foi registrada.")
            self.assertIn("Solicitação Confirmada", await click(confirm, SELLER))
            self.assertEqual(await click(cancel, SELLER), "A negociação já foi confirmada.")
        row = self.service.current(CHANNEL)
        self.assertEqual((row["status"], row["price_cents"], row["message_id"]), ("pending", 3500, 4))
        self.assertEqual(deleted, [1])  # só o resumo; a confirmação original fica

    async def test_cancel_answers_separately(self):
        data = {"payer": BUYER, "receiver": SELLER, "stage": "review"}
        interaction = self.interaction(SELLER)
        interaction.message = SimpleNamespace(id=2)
        interaction.channel = SimpleNamespace(id=CHANNEL, send=mock.AsyncMock())
        with mock.patch.dict(main.negotiations, {CHANNEL: data}), mock.patch.object(main, "mark_ticket_activity"):
            await main.WorkflowActionButton(CHANNEL, "cancel_attendance", "Cancelar").callback(interaction)
        interaction.response.edit_message.assert_not_called()
        self.assertIn(f"<@{SELLER}> cancelou a solicitação do Middleman.",
                      rendered(interaction.channel.send.call_args.kwargs["view"]))
        self.assertEqual(data["stage"], "cancelled")

    async def test_screens_are_short_marked_and_have_no_gateway_fee(self):
        row = self.service.tx(self.negotiation())
        charge = rendered(ui.charge_view(row))
        for part in ("# Pagamento do Middleman", "**Status:** Pendente", "QR Code", "Copiar PIX", "Verificar Pagamento"):
            self.assertIn(part, charge)
        for removed in ("Pagador", "Recebedor"):
            self.assertNotIn(removed, charge)
        approved = rendered(ui.charge_view(self.service.simulate_payment(row["id"], ADMIN, GUILD)))
        self.assertIn("**Status:** Pago", approved)
        self.assertNotIn("QR Code", approved)
        screens = [charge, approved, rendered(ui.delivery_view(row)), rendered(ui.wallet_view(SELLER)),
                   rendered(ui.withdrawal_request(100, "x"))]
        screens += [rendered(ui.FinanceView(GUILD, section)) for section in ui.SECTIONS]
        ticket = [charge, approved, rendered(ui.delivery_view(row))]
        for screen in ticket:
            for hidden in (ui.SIM, "MM-000001"):
                self.assertNotIn(hidden, screen)
        for screen in screens:
            if screen not in ticket:
                self.assertIn(ui.SIM, screen)
            for forbidden in ("Gateway:", "Taxa Da Gateway", "Taxa de saque", "RZMPay"):
                self.assertNotIn(forbidden, screen)

    async def test_buttons(self):
        tx = self.negotiation()
        for action, expected in (("copy", "PIX-SIMULACAO"), ("qr", "QR Code ·"), ("check", "Pendente")):
            interaction = self.interaction(BUYER)
            await ui.handle_button(interaction, action, tx)
            self.assertIn(expected, self.answer(interaction))
        with self.assertRaises(PaymentError):
            await ui.handle_button(self.interaction(OTHER), "copy", tx)
        with self.assertRaises(PaymentError):
            await ui.handle_button(self.interaction(BUYER, channel=999), "copy", tx)

    async def test_support_and_dispute(self):
        tx = self.negotiation()
        await self.command(ui.simular_pagamento, str(tx))
        ui._support_calls.clear()
        cfg = {"admin_role_ids": "", "staff_role_ids": "77", "log_channel_id": None}
        with mock.patch.dict(ui.core, {"get_config": lambda _guild: cfg, "is_admin_member": lambda *_: False,
                                       "role_ids_to_list": main.role_ids_to_list}):
            call = self.interaction(SELLER)
            await ui.handle_button(call, "support", tx)
            self.assertIn("<@&77>", rendered(call.response.send_message.call_args.kwargs["view"]))
            for user, action in ((SELLER, "support"), (OTHER, "support"), (OTHER, "dispute"), (SELLER, "confirm")):
                with self.assertRaises(PaymentError):
                    await ui.handle_button(self.interaction(user), action, tx)
            modal = ui.DisputeModal(tx)
            modal.reason._value = "O item não foi entregue."
            await modal.on_submit(self.interaction(BUYER))
        self.assertEqual(self.service.tx(tx)["status"], "disputed")

    async def test_commands_require_admin(self):
        self.negotiation()
        for command in (ui.simular_pagamento, ui.simular_entrega, ui.simular_reembolso, ui.simular_saque,
                        ui.consultar_transacao):
            self.assertIn("permissão", await self.command(command, "1", user=BUYER, admin=False))
        self.assertEqual(self.service.tx(1)["status"], "pending")

    async def test_complete_flow(self):
        tx = self.negotiation()
        self.sent.side_effect = [SimpleNamespace(id=n) for n in range(555, 565)]
        await ui.sync(tx)
        self.assertIn("aprovado", await self.command(ui.simular_pagamento, "MM-000001"))
        self.assertTrue(self.edit.called)  # painel original atualizado
        self.assertIn("aguardando", await self.command(ui.simular_pagamento, str(tx)))
        confirm = self.interaction(BUYER)
        await ui.handle_button(confirm, "confirm_yes", tx)
        self.assertEqual(self.dm.call_args.args[0], SELLER)
        row = self.withdraw(3500)
        self.assertIn("avisado", await self.command(ui.simular_saque, str(row["id"])))
        self.assertIn("não está pendente", await self.command(ui.simular_saque, str(row["id"])))
        self.assertIn("MM-000001", await self.command(ui.consultar_transacao, f"#{tx}"))
        self.assertEqual(self.wallet()["withdrawn_cents"], 3500)
        posted = [rendered(c.kwargs["view"]) for c in self.sent.call_args_list]
        self.assertEqual(len(posted), 2)  # painel de pagamento e confirmação de entrega
        for title in ("Pagamento Efetuado com Sucesso", "Protocolos de Segurança", "Atendimento em Andamento",
                      "Liberar Dinheiro", "Abrir Disputa", "Solicitar Suporte"):
            self.assertIn(title, posted[1])
        final = rendered(self.edit.call_args.kwargs["view"])
        self.assertIn("Negociação Concluída\n> O recebimento foi confirmado. O saldo está disponível", final)
        self.assertNotIn("Liberar Dinheiro", final)

    async def test_setup_needs_no_credentials_and_uses_separate_database(self):
        ui.service = None
        bot = mock.MagicMock()
        bot.wait_until_ready = mock.AsyncMock(side_effect=asyncio.CancelledError)
        main_db = os.path.join(tempfile.mkdtemp(), "intermediacao.db")
        with mock.patch.dict(os.environ, {"PAYMENTS_GUILD_ID": ""}):
            await ui.setup(bot, ui.core, main_db)
        bot._payments_task.cancel()
        self.assertTrue(ui.service.db.path.endswith("intermediacao-simulacao.db"))
        self.assertTrue(ui.enabled(GUILD))
        names = {call.args[0].name for call in bot.tree.add_command.call_args_list}
        self.assertEqual(names, {"simular_pagamento", "simular_entrega", "simular_saque", "simular_reembolso",
                                 "consultar_transacao", "carteira", "sacar"})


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
        view = ui.delivery_view(self.service.tx(self.negotiation()))
        boxes = view.to_components()
        for box, hidden in ((boxes[1], "Compartilhamento de Informações"), (boxes[2], "Solicitar Suporte:")):
            section = next(c for c in box["components"] if c["type"] == 24)["items"][0]
            self.assertFalse(section["expanded"])
            self.assertIn(hidden, section["components"][0]["content"])
            self.assertTrue(box["components"][0]["content"].startswith("# "))
        self.assertEqual([c["type"] for c in boxes[2]["components"]], [10, 24, 1])

        # Ao clicar, o discord.py relê a mensagem: o tipo 24 não pode impedir de achar o botão.
        message = SimpleNamespace(components=[discord.components._component_factory(c) for c in boxes])
        found = discord.ui.LayoutView.from_message(message, timeout=None)
        ids = {getattr(i, "custom_id", None) for i in found.walk_children()}
        self.assertTrue({"mmpay:confirm:1", "mmpay:dispute:1", "mmpay:support:1"} <= ids)


class Migration(unittest.TestCase):
    def test_existing_data_is_preserved(self):
        main.init_database()
        main.update_config(GUILD, "ticket_limit", 7)
        db.Database(os.environ["DATABASE_PATH"])
        self.assertEqual(main.get_config(GUILD)["ticket_limit"], 7)


if __name__ == "__main__":
    unittest.main()
