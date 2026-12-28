"""Testes com respostas SIMULADAS da RZMPay: nenhuma chamada real, nenhum dinheiro.

Rodar: python -m unittest discover -s tests
"""
import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_PATH"] = os.path.join(tempfile.mkdtemp(), "bot.db")

import discord  # noqa: E402

import main  # noqa: E402
from payments import db, money, rzmpay, ui, webhook  # noqa: E402
from payments.service import PaymentError, PaymentService  # noqa: E402

GUILD, CHANNEL, BUYER, SELLER, ADMIN, OTHER = 1, 100, 11, 22, 33, 44
TOKEN = "token-de-teste"


class FakeGateway(rzmpay.RZMPayClient):
    """Substitui só o transporte HTTP, com os formatos da documentação."""
    def __init__(self):
        super().__init__(TOKEN, "cliente")
        self.calls, self.payments, self.withdrawals, self.meds = [], {}, {}, {}
        self.fee, self.fail = 0.30, {}

    async def _send(self, method, path, body=None, params=None):
        self.calls.append((method, path, body))
        await asyncio.sleep(0)
        key = (method, path.rsplit("/", 1)[0] if method == "GET" and path.count("/") > 1 else path)
        if queued := self.fail.get(key):
            outcome = queued.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            status, payload = outcome
            return status, {"Retry-After": "0"}, json.dumps(payload)
        ok = lambda **data: (200, {}, json.dumps({"success": True, **data}))
        if (method, path) == ("POST", "/payments/pix"):
            uid = f"uuid-{len(self.payments) + 1}"
            self.payments[uid] = {"uuid": uid, "amount": body["amount"], "fee": self.fee,
                                  "amount_net": round(body["amount"] - self.fee, 2), "type": "pix", "status": "pending",
                                  "description": body["description"]}
            return ok(data={**self.payments[uid], "transaction_uuid": uid, "pix_code": "000201" + uid,
                            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()})
        if path.startswith("/payments/"):
            return ok(data=self.payments[path.split("/")[-1]])
        if path == "/transactions":
            return ok(data=list(self.payments.values()))
        if (method, path) == ("POST", "/cashout/pix"):
            number = len(self.withdrawals) + 500
            self.withdrawals[number] = {"id": number, "amount": body["amount"], "amount_gross": body["amount"] + 1,
                                        "fee": 1, "status": "processing", "pix_key": body["pix_key"]}
            return ok(withdrawal=self.withdrawals[number])
        if path.startswith("/cashout/pix/"):
            return ok(withdrawal=self.withdrawals[int(path.split("/")[-1])])
        if path.startswith("/med/"):
            return ok(data=self.meds[int(path.split("/")[-1])])
        raise AssertionError((method, path))

    def pay(self, uid):
        self.payments[uid]["status"] = "completed"


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "t.db")
        self.gateway = FakeGateway()
        self.service = PaymentService(db.Database(self.path), self.gateway)
        self.service.save_settings(GUILD, 30, 100, ADMIN)

    def negotiation(self, channel=CHANNEL, price=10_000, fee=500):
        return self.service.open_negotiation(
            guild_id=GUILD, channel_id=channel, ticket_code="MM-000001", buyer_id=BUYER, seller_id=SELLER,
            product="Conta de jogo", price_cents=price, mm_fee_cents=fee)

    async def charge(self, **kwargs):
        return await self.service.create_charge(self.negotiation(**kwargs), BUYER, "Fulano de Tal", "a@b.com", "12345678909")

    async def paid(self, **kwargs):
        row = await self.charge(**kwargs)
        self.gateway.pay(row["gateway_uuid"])
        return await self.service.verify_payment(row["id"])

    def wallet(self, user=SELLER):
        return self.service.wallet(user)

    def posts(self, path):
        return sum(1 for method, p, _ in self.gateway.calls if method == "POST" and p == path)


class MoneyAndCharges(Base):
    def test_parse_and_format(self):
        for text, cents in {"100": 10000, "R$ 1.234,56": 123456, "99,9": 9990, "150.00": 15000, "1.000": 100000,
                            "R$100,00 reais": 10000}.items():
            self.assertEqual(money.parse_cents(text), cents, text)
        for text in ("cem reais", "-5", "10 a 20", "", "1,234", "150 pix"):
            self.assertIsNone(money.parse_cents(text), text)
        self.assertEqual(money.brl(123456), "R$ 1.234,56")

    async def test_total_is_price_plus_both_fees_and_no_split(self):
        row = await self.charge()
        self.assertEqual((row["total_cents"], row["status"]), (10_530, "pending"))
        body = self.gateway.calls[0][2]
        self.assertEqual((body["amount"], body["splits"]), (105.3, []))
        self.assertTrue(row["pix_code"])
        with open(self.path, "rb") as handle:
            self.assertNotIn(b"12345678909", handle.read())  # CPF não é guardado

    async def test_real_gateway_fee_replaces_configured_one(self):
        self.gateway.fee = 0.50
        row = await self.charge()
        self.assertEqual((row["total_cents"], row["gateway_fee_cents"]), (10_550, 50))
        self.assertEqual(self.service.settings(GUILD)["gateway_fee_cents"], 50)

    async def test_only_buyer_and_only_one_charge(self):
        tx = self.negotiation()
        with self.assertRaises(PaymentError):
            await self.service.create_charge(tx, SELLER, "x", "a@b.com", "1")
        results = await asyncio.gather(*(self.service.create_charge(tx, BUYER, "x", "a@b.com", "1") for _ in range(5)),
                                       return_exceptions=True)
        self.assertEqual(sum(not isinstance(r, Exception) for r in results), 1)
        self.assertEqual(self.posts("/payments/pix"), 1)

    async def test_limit_of_300_reais(self):
        with self.assertRaisesRegex(PaymentError, "limite"):
            await self.charge(price=30_000)
        self.assertEqual(self.posts("/payments/pix"), 0)


class Confirmation(Base):
    async def test_pending_is_not_credited_and_completed_is_credited_once(self):
        row = await self.charge()
        self.assertEqual((await self.service.verify_payment(row["id"]))["status"], "pending")
        self.gateway.pay(row["gateway_uuid"])
        await asyncio.gather(*(self.service.verify_payment(row["id"]) for _ in range(5)))
        self.assertEqual(self.service.tx(row["id"])["status"], "paid")
        self.assertEqual((self.wallet()["pending_cents"], self.wallet()["available_cents"]), (10_000, 0))
        self.assertEqual(len(self.service.statement(SELLER)), 1)

    async def test_divergent_amount_goes_to_review(self):
        row = await self.charge()
        self.gateway.payments[row["gateway_uuid"]]["amount"] = 1.00
        self.gateway.pay(row["gateway_uuid"])
        result = await self.service.verify_payment(row["id"])
        self.assertEqual(result["status"], "review")
        self.assertEqual(self.wallet()["pending_cents"], 0)
        with self.assertRaises(PaymentError):
            self.service.confirm_receipt(row["id"], BUYER)
        with self.assertRaisesRegex(PaymentError, "não cobre"):
            self.service.resolve(row["id"], "release", ADMIN, "conferido", GUILD)

    async def test_second_payment_of_same_ticket_never_pays_seller_twice(self):
        first = await self.charge()
        self.gateway.payments[first["gateway_uuid"]]["status"] = "expired"
        await self.service.verify_payment(first["id"])
        second = await self.service.create_charge(first["id"], BUYER, "x", "a@b.com", "1")
        for row in (second, first):
            self.gateway.pay(row["gateway_uuid"])
            await self.service.verify_payment(row["id"])
        self.assertEqual(self.service.tx(second["id"])["status"], "paid")
        self.assertEqual(self.service.tx(first["id"])["status"], "review")
        self.assertEqual(self.wallet()["pending_cents"], 10_000)
        with self.assertRaisesRegex(PaymentError, "já recebeu"):
            self.service.resolve(first["id"], "release", ADMIN, "conferido", GUILD)

    async def test_payment_after_ticket_closed_is_held_for_review(self):
        row = await self.charge()
        self.service.cancel_unpaid(CHANNEL)
        self.gateway.pay(row["gateway_uuid"])
        self.assertEqual((await self.service.verify_payment(row["id"], ticket_open=False))["status"], "review")
        self.assertEqual(self.wallet()["pending_cents"], 0)


class Receipt(Base):
    async def test_only_buyer_releases_and_only_once(self):
        row = await self.paid()
        for user in (SELLER, ADMIN, OTHER):
            with self.assertRaises(PaymentError):
                self.service.confirm_receipt(row["id"], user)
        with self.assertRaises(PaymentError):
            self.service.mark_delivered(row["id"], BUYER)
        self.service.mark_delivered(row["id"], SELLER)
        self.service.confirm_receipt(row["id"], BUYER)
        with self.assertRaises(PaymentError):
            self.service.confirm_receipt(row["id"], BUYER)
        wallet = self.wallet()
        self.assertEqual((wallet["pending_cents"], wallet["available_cents"], wallet["received_cents"]), (0, 10_000, 10_000))

    async def test_dispute_blocks_release_until_admin_decides(self):
        row = await self.paid()
        with self.assertRaises(PaymentError):
            self.service.open_dispute(row["id"], OTHER, "não sou parte disso")
        self.service.open_dispute(row["id"], BUYER, "não recebi o produto")
        self.assertTrue(self.service.holds_money(CHANNEL))
        with self.assertRaisesRegex(PaymentError, "disputa"):
            self.service.confirm_receipt(row["id"], BUYER)
        with self.assertRaises(PaymentError):
            self.service.resolve(row["id"], "release", SELLER, "eu mesmo", GUILD)
        with self.assertRaises(PaymentError):
            self.service.resolve(row["id"], "release", ADMIN, "outro servidor", 999)
        self.service.resolve(row["id"], "refund", ADMIN, "PIX devolvido por fora", GUILD)
        self.assertEqual((self.wallet()["pending_cents"], self.wallet()["available_cents"]), (0, 0))
        self.assertFalse(self.service.holds_money(CHANNEL))

    async def test_deleted_channel_becomes_dispute(self):
        row = await self.paid()
        self.service.freeze_orphan(CHANNEL)
        self.assertEqual(self.service.tx(row["id"])["status"], "disputed")


class Withdrawals(Base):
    async def funded(self):
        row = await self.paid()
        self.service.confirm_receipt(row["id"], BUYER)

    def quote(self, cents=5_000):
        return self.service.quote_withdrawal(GUILD, SELLER, cents, "a@b.com", "email")

    async def test_pending_balance_cannot_be_withdrawn(self):
        await self.paid()
        with self.assertRaisesRegex(PaymentError, "insuficiente"):
            self.quote()

    async def test_reserved_then_paid_only_after_gateway_confirms(self):
        await self.funded()
        row = await self.service.request_withdrawal(self.quote())
        self.assertEqual(row["status"], "processing")
        self.assertEqual((self.wallet()["available_cents"], self.wallet()["withdrawing_cents"],
                          self.wallet()["withdrawn_cents"]), (4_900, 5_100, 0))
        self.gateway.withdrawals[row["gateway_id"]]["status"] = "paid"
        for _ in range(2):
            await self.service.check_withdrawal(row["id"])
        self.assertEqual((self.wallet()["withdrawing_cents"], self.wallet()["withdrawn_cents"]), (0, 5_100))
        self.gateway.withdrawals[row["gateway_id"]]["status"] = "failed"  # devolução rara do banco
        await self.service.check_withdrawal(row["id"])
        self.assertEqual((self.wallet()["available_cents"], self.wallet()["withdrawn_cents"]), (10_000, 0))

    async def test_refused_withdrawal_returns_balance(self):
        await self.funded()
        self.gateway.fail[("POST", "/cashout/pix")] = [(422, {"success": False, "message": "Seu Saque Falhou.",
                                                             "withdrawal_id": 77})]
        row = await self.service.request_withdrawal(self.quote())
        self.assertEqual((row["status"], row["gateway_id"]), ("failed", 77))
        self.assertEqual(self.wallet()["available_cents"], 10_000)

    async def test_timeout_keeps_money_reserved_and_never_resends(self):
        await self.funded()
        for failure in (asyncio.TimeoutError(), (500, {"success": False, "message": "erro"})):
            self.gateway.fail[("POST", "/cashout/pix")] = [failure]
            quote = self.quote(1_000)
            row = await self.service.request_withdrawal(quote)
            self.assertEqual(row["status"], "unknown")
            with self.assertRaises(PaymentError):
                await self.service.request_withdrawal(self.quote(1_000))
            self.service.db.run("UPDATE withdrawals SET created_at=? WHERE id=?",
                                (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(), row["id"])
            await self.service.resolve_unknown_withdrawal(row["id"], 0, GUILD)
            self.assertEqual(self.wallet()["available_cents"], 10_000)
        self.assertEqual(self.posts("/cashout/pix"), 2)

    async def test_concurrent_and_repeated_requests(self):
        await self.funded()
        quote = self.quote(9_000)
        results = await asyncio.gather(self.service.request_withdrawal(quote), self.service.request_withdrawal(quote),
                                       self.service.request_withdrawal(self.quote(9_000)), return_exceptions=True)
        self.assertEqual(sum(not isinstance(r, Exception) for r in results), 1)
        self.assertEqual(self.posts("/cashout/pix"), 1)
        self.assertGreaterEqual(self.wallet()["available_cents"], 0)


class Med(Base):
    def med(self, row, status="open", amount=105.30):
        self.gateway.meds[9] = {"id": 9, "status": status, "amount": amount, "transaction": {"uuid": row["gateway_uuid"]}}
        return self.gateway.meds[9]

    async def test_med_before_release(self):
        row = await self.paid()
        self.service.apply_med(self.med(row))
        self.service.apply_med(self.med(row))
        with self.assertRaises(PaymentError):
            self.service.confirm_receipt(row["id"], BUYER)
        with self.assertRaisesRegex(PaymentError, "MED"):
            self.service.resolve(row["id"], "release", ADMIN, "tentativa", GUILD)
        self.service.apply_med(self.med(row, "refunded"))
        self.assertEqual((self.service.tx(row["id"])["status"], self.wallet()["pending_cents"]), ("refunded", 0))

    async def test_med_after_release_blocks_then_returns(self):
        row = await self.paid()
        self.service.confirm_receipt(row["id"], BUYER)
        self.service.apply_med(self.med(row))
        self.assertEqual((self.wallet()["available_cents"], self.wallet()["blocked_cents"]), (0, 10_000))
        self.service.apply_med(self.med(row, "released"))
        self.assertEqual((self.wallet()["available_cents"], self.wallet()["blocked_cents"]), (10_000, 0))

    async def test_med_on_top_of_user_dispute(self):
        row = await self.paid()
        self.service.open_dispute(row["id"], BUYER, "produto com defeito")
        self.service.apply_med(self.med(row))
        self.service.apply_med(self.med(row, "refunded"))
        self.assertEqual((self.service.tx(row["id"])["status"], self.wallet()["pending_cents"]), ("refunded", 0))


class GatewayFailures(Base):
    async def test_charge_timeout_is_not_retried(self):
        self.gateway.fail[("POST", "/payments/pix")] = [asyncio.TimeoutError()]
        with self.assertRaisesRegex(PaymentError, "não respondeu"):
            await self.charge()
        self.assertEqual(self.posts("/payments/pix"), 1)
        self.assertEqual(self.service.current(CHANNEL)["status"], "failed")

    async def test_429_is_retried_and_401_is_reported(self):
        self.gateway.fail[("POST", "/payments/pix")] = [(429, {"success": False, "message": "calma"})]
        with mock.patch("asyncio.sleep", new=mock.AsyncMock()):
            self.assertEqual((await self.charge())["status"], "pending")
        self.gateway.fail[("POST", "/payments/pix")] = [(401, {"success": False, "message": "Credenciais inválidas"})]
        with self.assertRaisesRegex(PaymentError, "Credenciais"):
            await self.charge(channel=101)

    async def test_get_retries_network_errors(self):
        row = await self.charge()
        self.gateway.fail[("GET", "/payments")] = [aiohttp.ClientError(), (502, {})]
        with mock.patch("asyncio.sleep", new=mock.AsyncMock()):
            self.assertEqual((await self.service.verify_payment(row["id"]))["status"], "pending")

    async def test_reconciliation_recovers_lost_webhook(self):
        row = await self.charge()
        self.gateway.pay(row["gateway_uuid"])
        await self.service.reconcile(lambda _c: True)
        self.assertEqual(self.service.tx(row["id"])["status"], "pending")  # antes do vencimento não consulta
        self.service.db.run("UPDATE transactions SET expires_at=?",
                            (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
        changed, _ = await self.service.reconcile(lambda _c: True)
        self.assertEqual((changed, self.service.tx(row["id"])["status"]), ({row["id"]}, "paid"))


class Webhook(Base):
    async def asyncSetUp(self):
        self.processed = []

        async def on_event(event_id):
            self.processed.append(await self.service.process_event(event_id, lambda _c: True))

        self.http = TestClient(TestServer(webhook.build_app(self.service, TOKEN, on_event)))
        await self.http.start_server()

    async def asyncTearDown(self):
        await self.http.close()

    async def send(self, uid, event="transaction.completed", signature=None, amount="105.30"):
        raw = json.dumps({"event": event, "data": {"transaction_id": uid, "status": "completed",
                                                   "amount_gross": amount}}).encode()
        signature = signature or hmac.new(TOKEN.encode(), raw, hashlib.sha256).hexdigest()
        response = await self.http.post(webhook.PATH, data=raw, headers={"X-Webhook-Signature": signature})
        await asyncio.sleep(0.05)
        return response.status

    async def test_forged_signature_is_rejected(self):
        row = await self.charge()
        self.gateway.pay(row["gateway_uuid"])
        for signature in ("0" * 64, "é", "abc"):
            self.assertEqual(await self.send(row["gateway_uuid"], signature=signature), 401)
        self.assertEqual(self.service.tx(row["id"])["status"], "pending")

    async def test_valid_webhook_alone_is_not_enough(self):
        row = await self.charge()  # a API ainda diz "pending"
        self.assertEqual(await self.send(row["gateway_uuid"]), 200)
        self.assertEqual(self.service.tx(row["id"])["status"], "pending")
        self.assertEqual(self.wallet()["pending_cents"], 0)

    async def test_duplicates_and_unknown_transactions(self):
        row = await self.charge()
        self.gateway.pay(row["gateway_uuid"])
        for _ in range(3):
            self.assertEqual(await self.send(row["gateway_uuid"]), 200)
        await self.send("uuid-de-outro-sistema")
        self.assertEqual(self.wallet()["pending_cents"], 10_000)
        self.assertEqual(self.processed, [row["id"], None])


class DiscordAndBot(Base):
    """Telas montadas de verdade pela biblioteca, sem conectar ao Discord."""
    def setUp(self):
        super().setUp()
        main.init_database()
        ui.service, ui.guild_id_enabled, ui.bot = self.service, GUILD, main.bot
        ui.core = {name: getattr(main, name) for name in (
            "get_config", "get_ticket", "is_admin_member", "role_ids_to_list", "calculate_middleman_fee")}

    def tearDown(self):
        ui.service, ui.guild_id_enabled = None, 0

    def interaction(self, user, channel=CHANNEL, guild=GUILD):
        response = SimpleNamespace(is_done=lambda: False, send_message=mock.AsyncMock(), send_modal=mock.AsyncMock())
        member = mock.Mock(spec=discord.Member)
        member.id, member.roles = user, []
        member.guild_permissions = discord.Permissions.none()
        return SimpleNamespace(user=member, guild_id=guild, channel_id=channel, response=response)

    async def test_screens_build_for_every_status(self):
        row = await self.charge()
        ids = [c.get("custom_id") for c in _walk(ui.charge_view(row).to_components())]
        self.assertIn(f"mmpay:copy:{row['id']}", ids)
        for status in ui.STATUS:
            ui.charge_view({**dict(row), "status": status}).to_components()
        ui.paid_view(row).to_components()
        ui.wallet_view(SELLER).to_components()
        for section in ui.SECTIONS:
            ui.FinanceView(GUILD, section).to_components()
        self.assertEqual(ui.qr_file(row["pix_code"]).filename, "pix.png")

    async def test_button_permissions(self):
        row = await self.paid()
        for user, action, channel in ((OTHER, "confirm", CHANNEL), (SELLER, "confirm", CHANNEL),
                                      (SELLER, "confirm_yes", CHANNEL), (BUYER, "deliver", CHANNEL),
                                      (BUYER, "confirm", 999), (SELLER, "generate", CHANNEL)):
            with self.assertRaises(PaymentError, msg=(user, action)):
                await ui.handle_button(self.interaction(user, channel), action, row["id"])
        self.assertEqual(self.service.tx(row["id"])["status"], "paid")

    async def test_common_user_cannot_open_finance(self):
        interaction = self.interaction(OTHER)
        await ui.open_finance(interaction)
        self.assertIn("permissão", interaction.response.send_message.call_args.args[0])

    async def test_confirmed_negotiation_creates_record_and_blocks_close(self):
        sent = mock.AsyncMock(return_value=SimpleNamespace(id=555))
        channel = SimpleNamespace(id=CHANNEL, guild=SimpleNamespace(id=GUILD), send=sent,
                                  get_partial_message=lambda _id: SimpleNamespace(edit=mock.AsyncMock()))
        data = {"amount": "R$ 100,00", "item": "Skin", "payer": BUYER, "receiver": SELLER, "ticket_code": "MM-000009"}
        with mock.patch.object(ui, "get_channel", mock.AsyncMock(return_value=channel)):
            await ui.on_confirmed(channel, data)
            await ui.on_confirmed(channel, data)
        row = self.service.current(CHANNEL)
        self.assertEqual((row["status"], row["price_cents"], row["message_id"]), ("awaiting", 10_000, 555))
        self.assertEqual(len(self.service.db.all("SELECT * FROM transactions")), 1)
        self.assertFalse(ui.blocks_close(CHANNEL))

    async def test_disabled_without_credentials(self):
        ui.service = None
        with mock.patch.dict(os.environ, {"RZMPAY_TOKEN": ""}):
            await ui.setup(main.bot, ui.core, self.path)
        self.assertFalse(ui.enabled(GUILD))
        self.assertFalse(ui.blocks_close(CHANNEL))


class Migration(unittest.TestCase):
    def test_existing_data_is_preserved(self):
        main.init_database()
        main.update_config(GUILD, "ticket_limit", 7)
        db.Database(os.environ["DATABASE_PATH"])
        db.Database(os.environ["DATABASE_PATH"])
        self.assertEqual(main.get_config(GUILD)["ticket_limit"], 7)


def _walk(components):
    for component in components:
        yield component
        yield from _walk(component.get("components", []))


if __name__ == "__main__":
    unittest.main()
