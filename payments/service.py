"""Regras financeiras, sem nada de Discord: cobrança, confirmação, liberação, saque, disputa e MED."""
import asyncio
import json
import logging
import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from . import db as dbm
from .db import HELD, move, now, update
from .money import brl, reais, to_cents
from .rzmpay import APIError, UncertainError

log = logging.getLogger("pagamentos")

# Limites publicados pela RZMPay
MIN_CHARGE, MAX_CHARGE = 75, 30_000
MIN_WITHDRAW, MAX_WITHDRAW = 100, 300_000
PIX_KEY_TYPES = ("cpf", "cnpj", "email", "phone", "evp")
OPEN_WITHDRAWAL = ("created", "pending", "processing", "unknown")


class PaymentError(Exception):
    """Mensagem segura para mostrar ao usuário."""


def _age(iso):
    return datetime.now(timezone.utc) - datetime.fromisoformat(iso) if iso else timedelta.max


class PaymentService:
    def __init__(self, database: dbm.Database, client):
        self.db, self.client = database, client
        self._locks = defaultdict(asyncio.Lock)

    # ---------- consultas ----------
    def tx(self, tx_id):
        return self.db.one("SELECT * FROM transactions WHERE id = ?", tx_id)

    def current(self, channel_id):
        return self.db.one("SELECT * FROM transactions WHERE channel_id = ? ORDER BY id DESC LIMIT 1", channel_id)

    def holds_money(self, channel_id):
        return self.db.one(f"SELECT 1 FROM transactions WHERE channel_id = ? AND status IN ({','.join('?' * len(HELD))})",
                           channel_id, *HELD) is not None

    def wallet(self, user_id):
        row = self.db.one("SELECT * FROM wallets WHERE user_id = ?", user_id)
        keys = ("available_cents", "pending_cents", "withdrawing_cents", "blocked_cents", "received_cents", "withdrawn_cents")
        return {k: row[k] if row else 0 for k in keys}

    def statement(self, user_id, limit=10):
        return self.db.all("SELECT * FROM wallet_transactions WHERE user_id = ? ORDER BY id DESC LIMIT ?", user_id, limit)

    def settings(self, guild_id):
        row = self.db.one("SELECT * FROM payment_settings WHERE guild_id = ?", guild_id)
        return {"gateway_fee_cents": row["gateway_fee_cents"] if row else None,
                "withdrawal_fee_cents": row["withdrawal_fee_cents"] if row else None}

    def save_settings(self, guild_id, gateway_fee_cents, withdrawal_fee_cents, actor):
        self.db.run("INSERT INTO payment_settings VALUES (?,?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET "
                    "gateway_fee_cents=excluded.gateway_fee_cents, withdrawal_fee_cents=excluded.withdrawal_fee_cents,"
                    " updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                    guild_id, gateway_fee_cents, withdrawal_fee_cents, actor, now())

    # ---------- cobrança ----------
    def open_negotiation(self, *, guild_id, channel_id, ticket_code, buyer_id, seller_id, product, price_cents, mm_fee_cents):
        """Grava a negociação confirmada pelos dois lados (sobrevive a reinícios). Retorna o id."""
        if buyer_id == seller_id:
            raise PaymentError("O comprador e o vendedor precisam ser pessoas diferentes.")
        with self.db.tx() as conn:
            row = conn.execute("SELECT id FROM transactions WHERE channel_id = ? ORDER BY id DESC LIMIT 1",
                               (channel_id,)).fetchone()
            if row:
                return row["id"]
            gateway = self.settings(guild_id)["gateway_fee_cents"] or 0
            return conn.execute(
                "INSERT INTO transactions (guild_id, channel_id, ticket_code, buyer_id, seller_id, product, price_cents,"
                " gateway_fee_cents, mm_fee_cents, total_cents, seller_cents, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,'awaiting',?,?)",
                (guild_id, channel_id, ticket_code, buyer_id, seller_id, product, price_cents, gateway, mm_fee_cents,
                 price_cents + gateway + mm_fee_cents, price_cents, now(), now())).lastrowid

    async def create_charge(self, tx_id, actor_id, payer_name, payer_email, payer_cpf):
        """Cria o PIX na RZMPay. Os dados do pagador vão para a gateway e não são guardados."""
        base = self.tx(tx_id)
        if not base or actor_id != base["buyer_id"]:
            raise PaymentError("Somente o comprador desta negociação pode gerar a cobrança.")
        async with self._locks[base["channel_id"]]:
            base = self.current(base["channel_id"])
            if base["status"] not in ("awaiting", "expired", "failed"):
                raise PaymentError("Já existe uma cobrança para esta negociação.")
            gateway_fee = self.settings(base["guild_id"])["gateway_fee_cents"]
            if gateway_fee is None:
                raise PaymentError("A taxa da gateway ainda não foi configurada. Avise um administrador.")
            payer = dict(payer_name=payer_name.strip(), payer_email=payer_email.strip(), payer_cpf=payer_cpf.strip())
            # Duas voltas no máximo: se a tarifa real da conta for diferente da configurada, refaz com a real.
            # A primeira cobrança nunca é exibida, então não pode ser paga.
            for attempt in (1, 2):
                row = self._reserve_charge(base, gateway_fee)
                data = await self._post_charge(row, payer)
                real_fee = to_cents(data["fee"])
                if real_fee == gateway_fee:
                    break
                self._set(row["id"], status="failed", gateway_uuid=data["transaction_uuid"],
                          problem="tarifa diferente da configurada; código nunca exibido")
                if attempt == 2:
                    raise PaymentError("A tarifa da gateway variou entre as tentativas. Avise um administrador.")
                log.warning("Tarifa real %s difere da configurada %s; atualizando.", brl(real_fee), brl(gateway_fee))
                gateway_fee = real_fee
                self.save_settings(base["guild_id"], real_fee, self.settings(base["guild_id"])["withdrawal_fee_cents"], None)
                base = self.tx(row["id"])
            if to_cents(data["amount"]) != row["total_cents"] or not data.get("pix_code"):
                self._set(row["id"], status="failed", gateway_uuid=data["transaction_uuid"], problem="resposta divergente")
                raise PaymentError("A gateway devolveu um valor diferente do pedido. A cobrança foi descartada.")
            self._set(row["id"], status="pending", gateway_uuid=data["transaction_uuid"], pix_code=data["pix_code"],
                      gateway_fee_real_cents=to_cents(data["fee"]), net_cents=to_cents(data["amount_net"]),
                      expires_at=data["expires_at"])
            return self.tx(row["id"])

    def _set(self, tx_id, **fields):
        with self.db.tx() as conn:
            update(conn, "transactions", tx_id, **fields)

    def _reserve_charge(self, base, gateway_fee):
        total = base["price_cents"] + gateway_fee + base["mm_fee_cents"]
        if not MIN_CHARGE <= total <= MAX_CHARGE:
            raise PaymentError(f"O total ({brl(total)}) está fora do limite da RZMPay por cobrança: "
                               f"{brl(MIN_CHARGE)} a {brl(MAX_CHARGE)}.")
        try:
            with self.db.tx() as conn:
                if base["status"] == "awaiting":
                    update(conn, "transactions", base["id"], status="creating",
                           gateway_fee_cents=gateway_fee, total_cents=total)
                    tx_id = base["id"]
                else:  # a anterior venceu ou falhou: nova linha, o histórico fica
                    tx_id = conn.execute(
                        "INSERT INTO transactions (guild_id, channel_id, ticket_code, buyer_id, seller_id, product,"
                        " price_cents, gateway_fee_cents, mm_fee_cents, total_cents, seller_cents, status, message_id,"
                        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,'creating',?,?,?)",
                        (base["guild_id"], base["channel_id"], base["ticket_code"], base["buyer_id"], base["seller_id"],
                         base["product"], base["price_cents"], gateway_fee, base["mm_fee_cents"], total,
                         base["price_cents"], base["message_id"], now(), now())).lastrowid
        except sqlite3.IntegrityError:
            raise PaymentError("Já existe uma cobrança em andamento neste ticket.") from None
        return self.tx(tx_id)

    async def _post_charge(self, row, payer):
        description = f"{row['ticket_code']}-{row['id']} {row['product']}"[:500]
        try:
            return await self.client.create_pix(amount=reais(row["total_cents"]), description=description, **payer)
        except APIError as exc:
            self._set(row["id"], status="failed", problem=f"gateway: {exc.message}")
            raise PaymentError(f"A gateway recusou a cobrança: {exc.message}") from None
        except UncertainError:
            # A resposta se perdeu. Procura a cobrança pela descrição, como manda a documentação, só para registro:
            # sem o código PIX ela nunca chega a ninguém e vence sozinha.
            found = None
            try:
                day = (datetime.now(timezone.utc) - timedelta(hours=3)).date().isoformat()
                found = next((t["uuid"] for t in await self.client.list_pix(day)
                              if str(t.get("description", "")).startswith(f"{row['ticket_code']}-{row['id']} ")), None)
            except (APIError, UncertainError):
                pass
            self._set(row["id"], status="failed", gateway_uuid=found, problem="sem resposta ao criar a cobrança")
            raise PaymentError("A gateway não respondeu. Nenhum código foi gerado; tente novamente em instantes.") from None
        except Exception:
            self._set(row["id"], status="failed", problem="erro interno ao criar a cobrança")
            raise

    # ---------- confirmação do pagamento ----------
    async def verify_payment(self, tx_id, ticket_open=True):
        """Consulta a RZMPay e só então credita. Pode ser chamada quantas vezes for preciso."""
        row = self.tx(tx_id)
        if not row or not row["gateway_uuid"]:
            return row
        data = await self.client.get_payment(row["gateway_uuid"])
        status = data.get("status")
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            conn.execute("UPDATE transactions SET last_checked_at = ? WHERE id = ?", (now(), tx_id))
            if row["paid_at"]:
                return row  # já processado: nunca credita duas vezes
            if status in ("expired", "cancelled", "failed"):
                if row["status"] == "pending":
                    update(conn, "transactions", tx_id, status="expired")
            elif status == "completed":
                self._settle(conn, row, data, ticket_open)
        return self.tx(tx_id)

    def _settle(self, conn, row, data, ticket_open):
        paid = to_cents(data["amount"])
        net = min(to_cents(data["amount_net"]), paid)  # resposta incoerente não aumenta o que entrou
        other = conn.execute("SELECT 1 FROM transactions WHERE channel_id = ? AND id != ? AND paid_at IS NOT NULL",
                             (row["channel_id"], row["id"])).fetchone()
        problem = None
        if data.get("uuid") != row["gateway_uuid"] or data.get("type") != "pix":
            problem = "a gateway devolveu outra transação"
        elif paid != row["total_cents"]:
            problem = f"valor divergente: esperado {brl(row['total_cents'])}, recebido {brl(paid)}"
        elif net < row["seller_cents"]:
            problem = f"líquido {brl(net)} menor que o valor do vendedor"
        elif other:
            problem = "pagamento repetido: o ticket já tinha outro pagamento"
        elif not ticket_open:
            problem = "pagamento recebido depois que o ticket foi encerrado"
        elif row["status"] not in ("pending", "expired", "cancelled"):
            problem = f"pagamento de cobrança descartada ({row['status']})"
        busy = conn.execute(
            f"SELECT 1 FROM transactions WHERE channel_id = ? AND id != ? AND status IN ({','.join('?' * len(dbm.ACTIVE))})",
            (row["channel_id"], row["id"], *dbm.ACTIVE)).fetchone()
        if not problem and busy:
            # O comprador pagou o código antigo depois de gerar outro: este vale, o novo deixa de valer.
            conn.execute("UPDATE transactions SET status='cancelled', updated_at=? WHERE channel_id=? AND id!=?"
                         " AND status IN ('creating','pending')", (now(), row["channel_id"], row["id"]))
        fields = dict(paid_at=now(), net_cents=net, problem=problem, status="review" if problem else "paid")
        update(conn, "transactions", row["id"], **fields)
        if not problem:
            move(conn, row["seller_id"], "payment_reserved", "transaction", row["id"],
                 pending=row["seller_cents"], note=row["ticket_code"])
        else:
            log.error("Pagamento da transação %s precisa de análise: %s", row["id"], problem)

    def cancel_unpaid(self, channel_id):
        """Ticket encerrado sem pagamento. Se o PIX for pago depois, cai em análise."""
        self.db.run("UPDATE transactions SET status='cancelled', updated_at=? WHERE channel_id=?"
                    " AND status IN ('awaiting','creating','pending')", now(), channel_id)

    def freeze_orphan(self, channel_id):
        """Canal apagado à mão com dinheiro reservado: vira disputa para a equipe decidir."""
        for row in self.db.all("SELECT * FROM transactions WHERE channel_id=? AND status IN ('paid','delivered')", channel_id):
            with self.db.tx() as conn:
                conn.execute(
                    "INSERT INTO disputes (transaction_id, origin, buyer_id, seller_id, reason, previous_status, created_at)"
                    " VALUES (?,'system',?,?,?,?,?)",
                    (row["id"], row["buyer_id"], row["seller_id"], "O canal do ticket foi apagado com o valor reservado.",
                     row["status"], now()))
                update(conn, "transactions", row["id"], status="disputed")
        self.cancel_unpaid(channel_id)

    # ---------- entrega ----------
    def mark_delivered(self, tx_id, actor_id):
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not row or actor_id != row["seller_id"]:
                raise PaymentError("Somente o vendedor pode marcar a entrega.")
            if row["status"] != "paid":
                raise PaymentError("Esta negociação não está aguardando entrega.")
            update(conn, "transactions", tx_id, status="delivered")
        return self.tx(tx_id)

    def confirm_receipt(self, tx_id, actor_id):
        """Só o comprador registrado libera o saldo. Não existe versão administrativa nem automática disto."""
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not row or actor_id != row["buyer_id"]:
                raise PaymentError("Somente o comprador desta negociação pode confirmar o recebimento.")
            if row["status"] == "disputed":
                raise PaymentError("A negociação está em disputa; o saldo fica bloqueado até a análise.")
            if row["status"] not in ("paid", "delivered") or not row["paid_at"]:
                raise PaymentError("Esta negociação não está aguardando a sua confirmação.")
            self._release(conn, row, actor_id, "comprador confirmou o recebimento")
        return self.tx(tx_id)

    def _release(self, conn, row, actor, note):
        move(conn, row["seller_id"], "released", "transaction", row["id"], pending=-row["seller_cents"],
             available=row["seller_cents"], received=row["seller_cents"], actor=actor, note=note)
        update(conn, "transactions", row["id"], status="released", released_at=now())

    # ---------- disputas ----------
    def open_dispute(self, tx_id, actor_id, reason):
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not row or actor_id not in (row["buyer_id"], row["seller_id"]):
                raise PaymentError("Somente o comprador ou o vendedor podem pedir análise.")
            if row["status"] == "disputed":
                raise PaymentError("Já existe uma análise aberta para esta negociação.")
            if row["status"] not in ("paid", "delivered"):
                raise PaymentError("Só há disputa enquanto o valor está reservado.")
            dispute = conn.execute(
                "INSERT INTO disputes (transaction_id, opened_by, buyer_id, seller_id, reason, previous_status, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (tx_id, actor_id, row["buyer_id"], row["seller_id"], reason.strip()[:1000], row["status"], now())).lastrowid
            update(conn, "transactions", tx_id, status="disputed")
        return dispute

    def resolve(self, tx_id, decision, admin_id, note, guild_id):
        """Decisão administrativa para disputa ou pagamento em análise: 'release' ou 'refund'.

        'refund' só registra: a API da RZMPay não tem estorno, o PIX de volta ao comprador é feito por fora."""
        if decision not in ("release", "refund"):
            raise PaymentError("Decisão inválida.")
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM transactions WHERE id = ? AND guild_id = ?", (tx_id, guild_id)).fetchone()
            if not row or row["status"] not in ("disputed", "review"):
                raise PaymentError("Essa transação não está em disputa nem em análise.")
            if admin_id in (row["buyer_id"], row["seller_id"]):
                raise PaymentError("Quem participa da negociação não pode decidir sobre ela.")
            if conn.execute("SELECT 1 FROM disputes WHERE transaction_id=? AND origin='med' AND status='open'",
                            (tx_id,)).fetchone():
                raise PaymentError("Há um MED aberto na RZMPay. Aguarde o resultado dele.")
            credited = conn.execute("SELECT 1 FROM wallet_transactions WHERE ref_type='transaction' AND ref_id=?"
                                    " AND kind='payment_reserved'", (str(tx_id),)).fetchone()
            if decision == "release":
                if not credited:  # pagamento em análise: só libera se o valor que entrou cobre o vendedor
                    if conn.execute("SELECT 1 FROM transactions WHERE channel_id=? AND id!=? AND paid_at IS NOT NULL"
                                    " AND status IN ('paid','delivered','disputed','released')", (row["channel_id"], tx_id)).fetchone():
                        raise PaymentError("O vendedor já recebeu por outro pagamento deste ticket. Registre o reembolso.")
                    if (row["net_cents"] or 0) < row["seller_cents"]:
                        raise PaymentError("O valor recebido não cobre o vendedor. Registre o reembolso.")
                    move(conn, row["seller_id"], "payment_reserved", "transaction", tx_id,
                         pending=row["seller_cents"], actor=admin_id, note=note)
                self._release(conn, row, admin_id, f"decisão administrativa: {note}")
            else:
                if credited:
                    move(conn, row["seller_id"], "refunded", "transaction", tx_id,
                         pending=-row["seller_cents"], actor=admin_id, note=note)
                update(conn, "transactions", tx_id, status="refunded", problem=f"reembolso manual: {note}"[:300])
            conn.execute("UPDATE disputes SET status='resolved', resolution=?, resolved_by=?, note=?, resolved_at=?"
                         " WHERE transaction_id=? AND status='open'", (decision, admin_id, note, now(), tx_id))
        return self.tx(tx_id)

    # ---------- MED ----------
    def apply_med(self, med):
        """Aplica o estado de um MED já consultado na API. Idempotente."""
        sale = (med.get("transaction") or {}).get("uuid")
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM transactions WHERE gateway_uuid = ?", (sale,)).fetchone()
            if not row:
                return None
            med_id, amount = str(med["id"]), min(to_cents(med["amount"]), row["seller_cents"])
            dispute = conn.execute("SELECT * FROM disputes WHERE origin='med' AND external_id=?", (med_id,)).fetchone()
            if not dispute:
                previous = row["status"]
                if previous == "disputed":  # já havia disputa: guarda o estado em que o dinheiro estava
                    found = conn.execute("SELECT previous_status FROM disputes WHERE transaction_id=? AND status='open'",
                                         (row["id"],)).fetchone()
                    previous = found["previous_status"] if found else "paid"
                conn.execute(
                    "INSERT INTO disputes (transaction_id, origin, external_id, buyer_id, seller_id, reason, amount_cents,"
                    " previous_status, created_at) VALUES (?,'med',?,?,?,?,?,?,?)",
                    (row["id"], med_id, row["buyer_id"], row["seller_id"],
                     f"MED {med_id}: {med.get('reason') or 'devolução pedida pelo pagador'}"[:1000], amount, previous, now()))
                if previous in ("paid", "delivered"):
                    update(conn, "transactions", row["id"], status="disputed")
                elif previous == "released":
                    # Já liberado: bloqueia o valor. Se já foi sacado, o disponível fica negativo (dívida).
                    move(conn, row["seller_id"], "med_blocked", "med", med_id, available=-amount, blocked=amount)
                dispute = conn.execute("SELECT * FROM disputes WHERE origin='med' AND external_id=?", (med_id,)).fetchone()
            result = med.get("status")
            if dispute["status"] != "open" or result not in ("refunded", "released"):
                return row["id"]
            amount, previous = dispute["amount_cents"], dispute["previous_status"]
            row = conn.execute("SELECT * FROM transactions WHERE id = ?", (row["id"],)).fetchone()
            if previous == "released":
                if result == "released":
                    move(conn, row["seller_id"], "med_returned", "med", med_id, available=amount, blocked=-amount)
                else:
                    move(conn, row["seller_id"], "med_refunded", "med", med_id, blocked=-amount)
            conn.execute("UPDATE disputes SET status='resolved', resolution=?, resolved_at=? WHERE id=?",
                         (f"med_{result}", now(), dispute["id"]))
            if row["status"] == "disputed" and previous in ("paid", "delivered"):
                user_open = conn.execute("SELECT 1 FROM disputes WHERE transaction_id=? AND status='open'",
                                         (row["id"],)).fetchone()
                if result == "refunded":
                    move(conn, row["seller_id"], "med_refunded", "med", med_id, pending=-amount)
                    remaining = row["seller_cents"] - amount
                    # Devolução parcial: o restante continua reservado para análise.
                    update(conn, "transactions", row["id"], seller_cents=remaining,
                           status="refunded" if remaining == 0 else previous if not user_open else "disputed")
                    if remaining == 0:
                        conn.execute("UPDATE disputes SET status='resolved', resolution='med_refunded', resolved_at=?"
                                     " WHERE transaction_id=? AND status='open'", (now(), row["id"]))
                elif not user_open:
                    update(conn, "transactions", row["id"], status=previous)
            return row["id"]

    # ---------- saques ----------
    def quote_withdrawal(self, guild_id, user_id, amount_cents, pix_key, pix_key_type):
        fee = self.settings(guild_id)["withdrawal_fee_cents"]
        if fee is None:
            raise PaymentError("A taxa de saque ainda não foi configurada. Avise um administrador.")
        if pix_key_type not in PIX_KEY_TYPES or not 1 <= len(pix_key.strip()) <= 255:
            raise PaymentError("Chave PIX ou tipo de chave inválido.")
        if not MIN_WITHDRAW <= amount_cents <= MAX_WITHDRAW:
            raise PaymentError(f"O saque precisa ficar entre {brl(MIN_WITHDRAW)} e {brl(MAX_WITHDRAW)}.")
        available = self.wallet(user_id)["available_cents"]
        if amount_cents + fee > available:
            raise PaymentError(f"Saldo disponível insuficiente: {brl(available)} para um débito de {brl(amount_cents + fee)}.")
        return {"request_id": str(uuid.uuid4()), "guild_id": guild_id, "user_id": user_id, "amount_cents": amount_cents,
                "fee_cents": fee, "pix_key": pix_key.strip(), "pix_key_type": pix_key_type}

    async def request_withdrawal(self, quote):
        debit = quote["amount_cents"] + quote["fee_cents"]
        try:
            with self.db.tx() as conn:
                wallet = conn.execute("SELECT available_cents FROM wallets WHERE user_id=?", (quote["user_id"],)).fetchone()
                if not wallet or wallet["available_cents"] < debit:
                    raise PaymentError("Saldo disponível insuficiente.")
                wd_id = conn.execute(
                    "INSERT INTO withdrawals (request_id, guild_id, user_id, amount_cents, fee_cents, debit_cents, pix_key,"
                    " pix_key_type, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,'created',?,?)",
                    (quote["request_id"], quote["guild_id"], quote["user_id"], quote["amount_cents"], quote["fee_cents"],
                     debit, quote["pix_key"], quote["pix_key_type"], now(), now())).lastrowid
                move(conn, quote["user_id"], "withdraw_reserved", "withdrawal", wd_id, available=-debit, withdrawing=debit)
        except sqlite3.IntegrityError:
            raise PaymentError("Você já tem um saque em andamento. Aguarde o resultado dele.") from None

        try:
            data = await self.client.cashout(amount=reais(quote["amount_cents"]), pix_key=quote["pix_key"],
                                             pix_key_type=quote["pix_key_type"])
        except APIError as exc:
            gateway_id = exc.payload.get("withdrawal_id")
            self._finish_withdrawal(wd_id, "failed", gateway_id=gateway_id, problem=exc.message)
        except Exception as exc:  # timeout, 5xx ou erro inesperado: o dinheiro PODE ter saído, fica reservado
            log.error("Saque %s sem confirmação da gateway: %s", wd_id, type(exc).__name__)
            gateway_id = None
            with self.db.tx() as conn:
                update(conn, "withdrawals", wd_id, status="unknown", problem="sem resposta da gateway; conferir no painel")
        else:
            self._apply_withdrawal(wd_id, data)
        return self.db.one("SELECT * FROM withdrawals WHERE id=?", wd_id)

    def _apply_withdrawal(self, wd_id, data):
        status = data.get("status")
        debit = to_cents(data["amount_gross"]) if data.get("amount_gross") is not None else None
        if status in ("failed", "cancelled", "paid"):
            self._finish_withdrawal(wd_id, status, gateway_id=data.get("id"), debit=debit)
        elif status in ("pending", "processing"):
            with self.db.tx() as conn:
                update(conn, "withdrawals", wd_id, status=status, gateway_id=data.get("id"), problem=None)

    def _finish_withdrawal(self, wd_id, status, *, gateway_id=None, debit=None, problem=None):
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM withdrawals WHERE id=?", (wd_id,)).fetchone()
            reserved, user = row["debit_cents"], row["user_id"]
            if status == "paid" and row["status"] in OPEN_WITHDRAWAL:
                real = debit or reserved  # o que a gateway realmente debitou
                move(conn, user, "withdraw_paid", "withdrawal", wd_id, withdrawing=-reserved,
                     available=reserved - real, withdrawn=real)
                update(conn, "withdrawals", wd_id, status="paid", debit_cents=real, gateway_id=gateway_id or row["gateway_id"],
                       problem=None)
            elif status in ("failed", "cancelled") and row["status"] in OPEN_WITHDRAWAL:
                move(conn, user, "withdraw_returned", "withdrawal", wd_id, withdrawing=-reserved, available=reserved)
                update(conn, "withdrawals", wd_id, status=status, gateway_id=gateway_id or row["gateway_id"], problem=problem)
            elif status in ("failed", "cancelled") and row["status"] == "paid":  # devolução do banco
                move(conn, user, "withdraw_reversed", "withdrawal", wd_id, available=reserved, withdrawn=-reserved)
                update(conn, "withdrawals", wd_id, status=status, problem="devolvido depois de pago")

    async def check_withdrawal(self, wd_id):
        row = self.db.one("SELECT * FROM withdrawals WHERE id=?", wd_id)
        if row and row["gateway_id"]:
            self._apply_withdrawal(wd_id, await self.client.get_cashout(row["gateway_id"]))
            self.db.run("UPDATE withdrawals SET last_checked_at=? WHERE id=?", now(), wd_id)
        return self.db.one("SELECT * FROM withdrawals WHERE id=?", wd_id)

    async def resolve_unknown_withdrawal(self, wd_id, gateway_id, guild_id):
        """Saque sem resposta: o admin informa o número visto no painel da RZMPay, ou 0 se ele não existe lá."""
        row = self.db.one("SELECT * FROM withdrawals WHERE id=? AND guild_id=?", wd_id, guild_id)
        if not row or row["status"] not in ("unknown", "created"):
            raise PaymentError("Esse saque não está aguardando conferência.")
        if _age(row["created_at"]) < timedelta(minutes=2):
            raise PaymentError("O envio ainda pode estar em andamento. Espere dois minutos.")
        if not gateway_id:
            self._finish_withdrawal(wd_id, "cancelled", problem="admin conferiu: não foi criado na gateway")
        else:
            data = await self.client.get_cashout(gateway_id)
            if to_cents(data["amount"]) != row["amount_cents"] or \
                    str(data.get("pix_key", "")).lower().lstrip("+") not in _key_forms(row["pix_key"]):
                raise PaymentError("O saque informado não bate com este (valor ou chave diferente).")
            if self.db.one("SELECT 1 FROM withdrawals WHERE gateway_id=?", gateway_id):
                raise PaymentError("Esse saque da gateway já está ligado a outra solicitação.")
            self._apply_withdrawal(wd_id, data)
        return self.db.one("SELECT * FROM withdrawals WHERE id=?", wd_id)

    # ---------- webhook ----------
    def record_event(self, raw: bytes):
        """Guarda o evento (já com a assinatura conferida). Retorna o id, ou None se repetido/irrelevante."""
        body = json.loads(raw)
        event, data = str(body.get("event", "")), body.get("data") or {}
        if event.startswith("transaction."):
            object_id = str(data.get("transaction_id") or "")
        elif event.startswith("med."):
            object_id = str(data.get("id") or "")
        else:
            return None
        if not object_id:
            return None
        amount = to_cents(data["amount_gross"]) if data.get("amount_gross") is not None else None
        status = str(data.get("status") or "")
        with self.db.tx() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO webhook_events (dedup_key, event, object_id, gateway_status, amount_cents, received_at)"
                " VALUES (?,?,?,?,?,?)", (f"{object_id}|{event}|{status}", event, object_id, status, amount, now()))
            return cursor.lastrowid if cursor.rowcount else None

    async def process_event(self, event_id, ticket_is_open):
        """Processa um evento guardado. Retorna o id da transação afetada (ou None)."""
        event = self.db.one("SELECT * FROM webhook_events WHERE id=?", event_id)
        if not event or event["state"] not in ("received", "retry"):
            return None
        tx_id, state, detail = None, "done", None
        try:
            if event["event"].startswith("med."):
                tx_id = self.apply_med(await self.client.get_med(event["object_id"]))
                state = "done" if tx_id else "ignored"
            else:
                row = self.db.one("SELECT * FROM transactions WHERE gateway_uuid=?", event["object_id"])
                if not row:
                    state = "retry" if _age(event["received_at"]) < timedelta(hours=1) else "ignored"
                    detail = "transação desconhecida"
                else:
                    tx_id = row["id"]
                    result = await self.verify_payment(tx_id, ticket_is_open(row["channel_id"]))
                    if event["event"] == "transaction.completed" and not result["paid_at"]:
                        state, detail = "retry", "a API ainda não confirma o pagamento"
                    if event["amount_cents"] is not None and event["amount_cents"] != row["total_cents"]:
                        detail = "valor do webhook difere da cobrança"
        except (APIError, UncertainError) as exc:
            state, detail = "retry", str(exc)[:200]
        if state == "retry" and _age(event["received_at"]) > timedelta(days=1):
            state = "failed"
        self.db.run("UPDATE webhook_events SET state=?, detail=?, processed_at=? WHERE id=?",
                    state, detail, now(), event_id)
        return tx_id

    # ---------- reconciliação ----------
    async def reconcile(self, ticket_is_open):
        """Cobre webhooks perdidos e acompanha saques (que não têm webhook). Retorna transações afetadas."""
        changed = set()
        self.db.run("UPDATE transactions SET status='failed', problem='bot reiniciou durante a criação', updated_at=?"
                    " WHERE status='creating' AND updated_at < ?", now(), _ago(minutes=5))
        for row in self.db.all("SELECT id, received_at, processed_at FROM webhook_events WHERE state IN ('received','retry')"):
            if _age(row["processed_at"]) > timedelta(minutes=1):
                if tx_id := await self.process_event(row["id"], ticket_is_open):
                    changed.add(tx_id)
        # Só depois do vencimento (documentação): a cada 10 min, por até 24 h.
        for row in self.db.all("SELECT * FROM transactions WHERE status IN ('pending','expired','cancelled') AND paid_at IS NULL"
                               " AND gateway_uuid IS NOT NULL AND expires_at IS NOT NULL LIMIT 200"):
            past = _age(row["expires_at"])
            if timedelta(0) < past < timedelta(hours=24) and _age(row["last_checked_at"]) > timedelta(minutes=10):
                try:
                    result = await self.verify_payment(row["id"], ticket_is_open(row["channel_id"]))
                    if result["status"] != row["status"]:
                        changed.add(row["id"])
                except (APIError, UncertainError) as exc:
                    log.warning("Reconciliação da transação %s: %s", row["id"], exc)
        withdrawals = []
        for row in self.db.all("SELECT * FROM withdrawals WHERE status IN ('created','pending','processing','paid')"
                               " ORDER BY id DESC LIMIT 200"):
            if row["status"] == "created":
                if _age(row["created_at"]) > timedelta(minutes=5):
                    self.db.run("UPDATE withdrawals SET status='unknown', problem='bot reiniciou durante o envio',"
                                " updated_at=? WHERE id=? AND status='created'", now(), row["id"])
                continue
            interval = timedelta(days=1) if row["status"] == "paid" else timedelta(minutes=3)
            if row["status"] == "paid" and _age(row["created_at"]) > timedelta(days=7):
                continue
            if _age(row["last_checked_at"]) > interval:
                try:
                    result = await self.check_withdrawal(row["id"])
                    if result["status"] != row["status"]:
                        withdrawals.append(result)
                except (APIError, UncertainError) as exc:
                    log.warning("Consulta do saque %s: %s", row["id"], exc)
        return changed, withdrawals


def _ago(**kwargs):
    return (datetime.now(timezone.utc) - timedelta(**kwargs)).isoformat()


def _key_forms(key):
    """Formas normalizadas em que a gateway pode devolver a chave."""
    lowered = key.strip().lower()
    compact = "".join(c for c in lowered if c.isalnum())
    return {lowered.lstrip("+"), compact, "55" + compact}
