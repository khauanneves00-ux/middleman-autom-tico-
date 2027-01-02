"""Regras financeiras, sem nada de Discord e sem chamadas externas.

A única taxa é a do Middleman, paga pelo comprador. O vendedor recebe o valor do produto e
saca sem desconto. Saldos só mudam por db.move(), sempre com um lançamento no histórico.
"""
import logging
import sqlite3
import uuid

from . import db as dbm
from .db import HELD, move, now, update
from .money import brl

log = logging.getLogger("pagamentos")

PIX_KEY_TYPES = ("cpf", "cnpj", "email", "phone", "evp")
BLOCKED = "Sua carteira está bloqueada enquanto houver uma disputa aberta. Seu saldo está preservado."


class PaymentError(Exception):
    """Mensagem segura para mostrar ao usuário."""


class PaymentService:
    def __init__(self, database: dbm.Database, gateway):
        self.db, self.gateway = database, gateway

    # ---------- consultas ----------
    def tx(self, tx_id):
        return self.db.one("SELECT * FROM transactions WHERE id = ?", tx_id)

    def current(self, channel_id):
        return self.db.one("SELECT * FROM transactions WHERE channel_id = ? ORDER BY id DESC LIMIT 1", channel_id)

    def find(self, guild_id, reference):
        """Aceita o número da transação ('3', '#3') ou o código do ticket ('MM-000001')."""
        reference = str(reference).strip().upper().lstrip("#")
        if reference.isdigit() and len(reference) <= 12:
            row = self.db.one("SELECT * FROM transactions WHERE guild_id=? AND id=?", guild_id, int(reference))
        else:
            row = self.db.one("SELECT * FROM transactions WHERE guild_id=? AND ticket_code=? ORDER BY id DESC LIMIT 1",
                              guild_id, reference)
        if not row:
            raise PaymentError("Negociação não encontrada neste servidor.")
        return row

    def holds_money(self, channel_id):
        return self.db.one(f"SELECT 1 FROM transactions WHERE channel_id = ? AND status IN ({','.join('?' * len(HELD))})",
                           channel_id, *HELD) is not None

    def wallet(self, user_id):
        row = self.db.one("SELECT * FROM wallets WHERE user_id = ?", user_id)
        keys = ("available_cents", "pending_cents", "withdrawing_cents", "received_cents", "withdrawn_cents")
        return {k: row[k] if row else 0 for k in keys}

    def is_blocked(self, user_id, conn=None):
        """Carteira bloqueada enquanto a pessoa tiver qualquer disputa aberta, como compradora ou vendedora."""
        sql = "SELECT 1 FROM disputes WHERE status='open' AND (buyer_id=? OR seller_id=?) LIMIT 1"
        row = conn.execute(sql, (user_id, user_id)).fetchone() if conn else self.db.one(sql, user_id, user_id)
        return row is not None

    def balances(self, user_id):
        """Saldos como a pessoa os vê. O bloqueio não move dinheiro: só muda o que pode ser sacado."""
        wallet = self.wallet(user_id)
        blocked = self.is_blocked(user_id)
        disputed = self.db.one("SELECT COALESCE(SUM(seller_cents),0) n FROM transactions"
                               " WHERE seller_id=? AND status='disputed'", user_id)["n"]
        return {**wallet, "blocked": blocked,
                "available_cents": 0 if blocked else wallet["available_cents"],
                "pending_cents": wallet["pending_cents"] - disputed,
                "blocked_cents": disputed + (wallet["available_cents"] if blocked else 0)}

    def statement(self, user_id, limit=10):
        return self.db.all("SELECT * FROM wallet_transactions WHERE user_id = ? ORDER BY id DESC LIMIT ?", user_id, limit)

    def profile_stats(self, guild_id, user_id, month_start):
        """Números do /perfil. Só conta negociação concluída (valor liberado ao vendedor).

        Cada negociação é uma linha, então nunca conta duas vezes. Canceladas, reembolsadas,
        divididas por disputa e em aberto ficam de fora. Os valores são os do item, sem a taxa.
        """
        done = "FROM transactions WHERE guild_id=? AND status='released'"
        trades = self.db.one(f"SELECT COUNT(*) n {done} AND (buyer_id=? OR seller_id=?)",
                             guild_id, user_id, user_id)["n"]

        def ranking(since):
            totals = {row["seller_id"]: row["total"] for row in self.db.all(
                f"SELECT seller_id, SUM(price_cents) total {done} AND released_at >= ? GROUP BY seller_id",
                guild_id, since)}
            mine = totals.get(user_id, 0)
            # empate divide a mesma posição
            return mine, 1 + sum(total > mine for total in totals.values()) if mine else None

        total, rank = ranking("")
        month, month_rank = ranking(month_start)
        biggest = self.db.one(f"SELECT COALESCE(MAX(price_cents),0) n {done} AND seller_id=?", guild_id, user_id)["n"]
        return {"trades": trades, "total_cents": total, "rank": rank, "biggest_cents": biggest,
                "month_cents": month, "month_rank": month_rank}

    # ---------- cobrança ----------
    def open_negotiation(self, *, guild_id, channel_id, ticket_code, buyer_id, seller_id, product, price_cents, mm_fee_cents):
        """Grava a negociação confirmada pelos dois lados e já gera o código da cobrança. Retorna o id."""
        if buyer_id == seller_id:
            raise PaymentError("O comprador e o vendedor precisam ser pessoas diferentes.")
        if price_cents <= 0 or mm_fee_cents < 0:
            raise PaymentError("O valor da negociação precisa ser maior que zero.")
        total = price_cents + mm_fee_cents
        with self.db.tx() as conn:
            row = conn.execute("SELECT id FROM transactions WHERE channel_id = ? ORDER BY id DESC LIMIT 1",
                               (channel_id,)).fetchone()
            if row:
                return row["id"]
            tx_id = conn.execute(
                "INSERT INTO transactions (guild_id, channel_id, ticket_code, buyer_id, seller_id, product, price_cents,"
                " gateway_fee_cents, mm_fee_cents, total_cents, seller_cents, status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,0,?,?,?,'pending',?,?)",
                (guild_id, channel_id, ticket_code, buyer_id, seller_id, product, price_cents, mm_fee_cents, total,
                 price_cents, now(), now())).lastrowid
            update(conn, "transactions", tx_id, pix_code=self.gateway.pix_code(ticket_code, tx_id, total))
        return tx_id

    def confirm_payment(self, tx_id, admin_id, guild_id):
        with self.db.tx() as conn:
            row = self._row(conn, tx_id, guild_id)
            if row["status"] != "pending" or row["paid_at"]:
                raise PaymentError("Esta negociação não está aguardando pagamento.")
            update(conn, "transactions", tx_id, status="paid", paid_at=now(), net_cents=row["total_cents"])
            move(conn, row["seller_id"], "payment_reserved", "transaction", tx_id, pending=row["seller_cents"],
                 actor=admin_id, note="pagamento confirmado pela equipe")
        return self.tx(tx_id)

    def _row(self, conn, tx_id, guild_id):
        row = conn.execute("SELECT * FROM transactions WHERE id = ? AND guild_id = ?", (tx_id, guild_id)).fetchone()
        if not row:
            raise PaymentError("Negociação não encontrada neste servidor.")
        return row

    def cancel_unpaid(self, channel_id):
        """Ticket encerrado sem pagamento."""
        self.db.run("UPDATE transactions SET status='cancelled', updated_at=? WHERE channel_id=? AND status='pending'",
                    now(), channel_id)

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
        """Botão do comprador registrado."""
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if not row or actor_id != row["buyer_id"]:
                raise PaymentError("Somente o comprador desta negociação pode confirmar o recebimento.")
            self._confirm(conn, row, actor_id, "comprador confirmou o recebimento")
        return self.tx(tx_id)

    def confirm_delivery(self, tx_id, admin_id, guild_id):
        """Mesmas regras do botão, registrando qual administrador confirmou."""
        with self.db.tx() as conn:
            row = self._row(conn, tx_id, guild_id)
            self._confirm(conn, row, admin_id, "entrega confirmada por administrador")
        return self.tx(tx_id)

    def _confirm(self, conn, row, actor, note):
        if row["status"] == "disputed":
            raise PaymentError("A negociação está em disputa; o saldo fica bloqueado até a análise.")
        if row["status"] not in ("paid", "delivered") or not row["paid_at"]:
            raise PaymentError("Esta negociação não está aguardando a confirmação do recebimento.")
        self._release(conn, row, actor, note)

    def _release(self, conn, row, actor, note):
        move(conn, row["seller_id"], "released", "transaction", row["id"], pending=-row["seller_cents"],
             available=row["seller_cents"], received=row["seller_cents"], actor=actor, note=note)
        update(conn, "transactions", row["id"], status="released", released_at=now())

    # ---------- disputas e reembolso ----------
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
        """Decisão administrativa de uma disputa: 'release', 'refund' ou 'split'."""
        if decision not in ("release", "refund", "split"):
            raise PaymentError("Decisão inválida.")
        return self._decide(tx_id, decision, admin_id, note, guild_id, ("disputed",))

    def refund(self, tx_id, admin_id, guild_id):
        """Reembolso enquanto o valor ainda está reservado. Disputa aberta só se encerra por /finalizar disputa."""
        if self._row_status(tx_id, guild_id) == "disputed":
            raise PaymentError("A negociação está em disputa; use /finalizar disputa.")
        return self._decide(tx_id, "refund", admin_id, "reembolso feito pela equipe", guild_id, ("paid", "delivered"))

    def _row_status(self, tx_id, guild_id):
        row = self.db.one("SELECT status FROM transactions WHERE id=? AND guild_id=?", tx_id, guild_id)
        return row["status"] if row else None

    def _decide(self, tx_id, decision, admin_id, note, guild_id, allowed):
        with self.db.tx() as conn:
            row = self._row(conn, tx_id, guild_id)
            if row["status"] not in allowed:
                raise PaymentError("Não há valor reservado em disputa." if allowed == ("disputed",)
                                   else "Só é possível reembolsar um pagamento aprovado e ainda não liberado.")
            if admin_id in (row["buyer_id"], row["seller_id"]):
                raise PaymentError("Quem participa da negociação não pode decidir sobre ela.")
            if decision == "release":
                self._release(conn, row, admin_id, f"decisão administrativa: {note}")
            elif decision == "split":
                self._split(conn, row, admin_id, note)
            else:  # o comprador recebe o valor do item; a taxa do Middleman não é devolvida
                move(conn, row["seller_id"], "refunded", "transaction", tx_id,
                     pending=-row["seller_cents"], actor=admin_id, note=note)
                move(conn, row["buyer_id"], "refund_received", "transaction", tx_id,
                     available=row["price_cents"], received=row["price_cents"], actor=admin_id, note=note)
                update(conn, "transactions", tx_id, status="refunded", problem=note[:300])
            winner, amount = {"release": (row["seller_id"], row["seller_cents"]),
                              "refund": (row["buyer_id"], row["price_cents"]),
                              "split": (None, row["seller_cents"])}[decision]
            conn.execute("UPDATE disputes SET status='resolved', resolution=?, resolved_by=?, note=?, resolved_at=?,"
                         " winner_id=?, amount_cents=? WHERE transaction_id=? AND status='open'",
                         (decision, admin_id, note, now(), winner, amount, tx_id))
            self.audit(row["guild_id"], row["channel_id"], admin_id, "disputa_resolvida" if row["status"] == "disputed"
                       else "decisao_administrativa", f"{decision} {brl(amount)}", conn)
        return self.tx(tx_id)

    def _split(self, conn, row, actor, note):
        """Divide o valor retido (sem a taxa). Centavo que sobra vai para o comprador, que fez o pagamento."""
        held = row["seller_cents"]
        seller_half = held // 2
        buyer_half = held - seller_half
        move(conn, row["seller_id"], "released", "transaction", row["id"], pending=-held,
             available=seller_half, received=seller_half, actor=actor, note=note)
        move(conn, row["buyer_id"], "refund_received", "transaction", row["id"],
             available=buyer_half, received=buyer_half, actor=actor, note=note)
        update(conn, "transactions", row["id"], status="split", released_at=now(), problem=note[:300])

    # ---------- saques ----------
    def quote_withdrawal(self, guild_id, user_id, amount_cents, pix_key, pix_key_type):
        if pix_key_type not in PIX_KEY_TYPES or not 1 <= len(pix_key.strip()) <= 255:
            raise PaymentError("Chave PIX ou tipo de chave inválido.")
        if amount_cents <= 0:
            raise PaymentError("O valor do saque precisa ser maior que zero.")
        if self.is_blocked(user_id):
            raise PaymentError(BLOCKED)
        available = self.wallet(user_id)["available_cents"]
        if amount_cents > available:
            raise PaymentError(f"Saldo disponível insuficiente: {brl(available)}.")
        return {"request_id": str(uuid.uuid4()), "guild_id": guild_id, "user_id": user_id,
                "amount_cents": amount_cents, "pix_key": pix_key.strip(), "pix_key_type": pix_key_type}

    def request_withdrawal(self, quote):
        """Reserva o valor. Fica aguardando até um administrador usar /confirmar_saque."""
        amount, user = quote["amount_cents"], quote["user_id"]
        try:
            with self.db.tx() as conn:
                if self.is_blocked(user, conn):
                    raise PaymentError(BLOCKED)
                wallet = conn.execute("SELECT available_cents FROM wallets WHERE user_id=?", (user,)).fetchone()
                if amount <= 0 or not wallet or wallet["available_cents"] < amount:
                    raise PaymentError("Saldo disponível insuficiente.")
                wd_id = conn.execute(
                    "INSERT INTO withdrawals (request_id, guild_id, user_id, amount_cents, fee_cents, debit_cents, pix_key,"
                    " pix_key_type, status, created_at, updated_at) VALUES (?,?,?,?,0,?,?,?,'pending',?,?)",
                    (quote["request_id"], quote["guild_id"], user, amount, amount, quote["pix_key"],
                     quote["pix_key_type"], now(), now())).lastrowid
                move(conn, user, "withdraw_reserved", "withdrawal", wd_id, available=-amount, withdrawing=amount)
        except sqlite3.IntegrityError:
            raise PaymentError("Você já tem um saque em andamento. Aguarde a conclusão dele.") from None
        return self.db.one("SELECT * FROM withdrawals WHERE id=?", wd_id)

    def complete_withdrawal(self, wd_id, admin_id, guild_id):
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM withdrawals WHERE id=? AND guild_id=?", (wd_id, guild_id)).fetchone()
            if not row:
                raise PaymentError("Solicitação de saque não encontrada neste servidor.")
            if row["status"] != "pending":
                raise PaymentError("Este saque não está pendente.")
            if self.is_blocked(row["user_id"], conn):
                raise PaymentError("A carteira deste usuário está bloqueada por uma disputa aberta.")
            amount = row["debit_cents"]
            move(conn, row["user_id"], "withdraw_paid", "withdrawal", wd_id, withdrawing=-amount, withdrawn=amount,
                 actor=admin_id, note="saque concluído pela equipe")
            update(conn, "withdrawals", wd_id, status="paid")
        return self.db.one("SELECT * FROM withdrawals WHERE id=?", wd_id)

    # ---------- equipe: suporte, responsáveis e registro ----------
    def audit(self, guild_id, channel_id, actor_id, action, detail="", conn=None):
        sql = ("INSERT INTO audit_log (guild_id, channel_id, actor_id, action, detail, created_at)"
               " VALUES (?,?,?,?,?,?)")
        values = (guild_id, channel_id, actor_id, action, detail, now())
        conn.execute(sql, values) if conn else self.db.run(sql, *values)

    def open_support(self, tx_id, actor_id):
        try:
            with self.db.tx() as conn:
                row = conn.execute("SELECT * FROM transactions WHERE id=?", (tx_id,)).fetchone()
                if not row or actor_id not in (row["buyer_id"], row["seller_id"]):
                    raise PaymentError("Somente o comprador ou o vendedor podem solicitar suporte.")
                if row["status"] not in ("paid", "delivered", "disputed"):
                    raise PaymentError("Este atendimento já foi encerrado.")
                return conn.execute("INSERT INTO support_requests (transaction_id, opened_by, created_at)"
                                    " VALUES (?,?,?)", (tx_id, actor_id, now())).lastrowid
        except sqlite3.IntegrityError:
            raise PaymentError("O suporte já foi solicitado. Aguarde o atendimento da equipe.") from None

    def close_support(self, tx_id):
        """Encerra o chamado do atendimento; devolve os que mudaram, para atualizar o aviso da equipe."""
        rows = self.db.all("SELECT id FROM support_requests WHERE transaction_id=? AND status!='closed'", tx_id)
        self.db.run("UPDATE support_requests SET status='closed', closed_at=? WHERE transaction_id=? AND status!='closed'",
                    now(), tx_id)
        return [row["id"] for row in rows]

    def assume(self, kind, record_id, guild_id, staff_id, staff_name):
        """'dispute' ou 'support'. A trava é o próprio UPDATE: só o primeiro staff consegue."""
        table = {"dispute": "disputes", "support": "support_requests"}[kind]
        open_status = "resolved" if kind == "dispute" else "closed"
        with self.db.tx() as conn:
            row = conn.execute(f"SELECT r.*, t.guild_id, t.channel_id, t.buyer_id AS tx_buyer, t.seller_id AS tx_seller"
                               f" FROM {table} r JOIN transactions t ON t.id=r.transaction_id WHERE r.id=?",
                               (record_id,)).fetchone()
            if not row or row["guild_id"] != guild_id:
                raise PaymentError("Atendimento não encontrado neste servidor.")
            if staff_id in (row["tx_buyer"], row["tx_seller"]):
                raise PaymentError("Quem participa da negociação não pode assumir este atendimento.")
            if row["status"] == open_status:
                raise PaymentError("Este atendimento já foi encerrado.")
            if row["staff_id"]:
                raise PaymentError(f"Este atendimento já foi assumido por {row['staff_name']}.")
            conn.execute(f"UPDATE {table} SET staff_id=?, staff_name=?, assumed_at=? WHERE id=? AND staff_id IS NULL",
                         (staff_id, staff_name, now(), record_id))
            self.audit(guild_id, row["channel_id"], staff_id,
                       "disputa_assumida" if kind == "dispute" else "suporte_assumido", str(record_id), conn)
        return row
