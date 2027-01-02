"""Tabelas financeiras no mesmo SQLite do bot. Só cria o que falta; não altera as tabelas existentes.

Saldos só mudam por `move()`, dentro de uma transação SQL, sempre com um lançamento em
wallet_transactions. O índice único (ref_type, ref_id, kind) impede o mesmo lançamento duas vezes.
"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

# Cobranças que ocupam o ticket: só pode existir uma por ticket.
ACTIVE = ("creating", "pending", "paid", "delivered", "disputed", "released")
# Dinheiro recebido e ainda não entregue a ninguém: o ticket não pode ser fechado.
HELD = ("paid", "delivered", "disputed")

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS payment_settings (
    guild_id INTEGER PRIMARY KEY,
    gateway_fee_cents INTEGER CHECK (gateway_fee_cents >= 0),
    withdrawal_fee_cents INTEGER CHECK (withdrawal_fee_cents >= 0),
    updated_by INTEGER, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, ticket_code TEXT NOT NULL,
    buyer_id INTEGER NOT NULL, seller_id INTEGER NOT NULL, product TEXT NOT NULL,
    price_cents INTEGER NOT NULL CHECK (price_cents > 0),
    gateway_fee_cents INTEGER NOT NULL DEFAULT 0, mm_fee_cents INTEGER NOT NULL DEFAULT 0,
    total_cents INTEGER NOT NULL,
    seller_cents INTEGER NOT NULL,
    status TEXT NOT NULL,
    gateway_uuid TEXT UNIQUE, gateway_fee_real_cents INTEGER, net_cents INTEGER,
    pix_code TEXT, expires_at TEXT, message_id INTEGER, announced TEXT, problem TEXT, last_checked_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, paid_at TEXT, released_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_transactions_ticket ON transactions(channel_id)
    WHERE status IN ({",".join(repr(s) for s in ACTIVE)});
CREATE INDEX IF NOT EXISTS ix_transactions_status ON transactions(status);
CREATE INDEX IF NOT EXISTS ix_transactions_guild ON transactions(guild_id, id);
CREATE TABLE IF NOT EXISTS wallets (
    user_id INTEGER PRIMARY KEY,
    available_cents INTEGER NOT NULL DEFAULT 0,
    pending_cents INTEGER NOT NULL DEFAULT 0 CHECK (pending_cents >= 0),
    withdrawing_cents INTEGER NOT NULL DEFAULT 0 CHECK (withdrawing_cents >= 0),
    blocked_cents INTEGER NOT NULL DEFAULT 0 CHECK (blocked_cents >= 0),
    received_cents INTEGER NOT NULL DEFAULT 0,
    withdrawn_cents INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS wallet_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES wallets(user_id),
    kind TEXT NOT NULL, ref_type TEXT NOT NULL, ref_id TEXT NOT NULL,
    available_delta INTEGER NOT NULL DEFAULT 0, pending_delta INTEGER NOT NULL DEFAULT 0,
    withdrawing_delta INTEGER NOT NULL DEFAULT 0, blocked_delta INTEGER NOT NULL DEFAULT 0,
    actor_id INTEGER, note TEXT, created_at TEXT NOT NULL,
    UNIQUE (ref_type, ref_id, kind)
);
CREATE INDEX IF NOT EXISTS ix_wallet_transactions_user ON wallet_transactions(user_id, id);
CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0), fee_cents INTEGER NOT NULL,
    debit_cents INTEGER NOT NULL,
    pix_key TEXT NOT NULL, pix_key_type TEXT NOT NULL,
    status TEXT NOT NULL, gateway_id INTEGER UNIQUE, problem TEXT, last_checked_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_withdrawals_open ON withdrawals(user_id)
    WHERE status IN ('created','pending','processing','unknown');
CREATE INDEX IF NOT EXISTS ix_withdrawals_status ON withdrawals(status);
CREATE TABLE IF NOT EXISTS webhook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    event TEXT NOT NULL, object_id TEXT NOT NULL, gateway_status TEXT, amount_cents INTEGER,
    state TEXT NOT NULL DEFAULT 'received', detail TEXT,
    received_at TEXT NOT NULL, processed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_webhook_events_state ON webhook_events(state);
CREATE TABLE IF NOT EXISTS disputes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id INTEGER NOT NULL REFERENCES transactions(id),
    origin TEXT NOT NULL DEFAULT 'user', external_id TEXT,
    opened_by INTEGER, buyer_id INTEGER NOT NULL, seller_id INTEGER NOT NULL,
    reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
    resolution TEXT, resolved_by INTEGER, note TEXT, amount_cents INTEGER,
    previous_status TEXT, notified INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_disputes_open ON disputes(status, transaction_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_disputes_external ON disputes(origin, external_id) WHERE external_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS support_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id INTEGER NOT NULL REFERENCES transactions(id),
    opened_by INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open',
    staff_id INTEGER, staff_name TEXT, assumed_at TEXT, closed_at TEXT,
    staff_channel_id INTEGER, staff_message_id INTEGER, created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_support_open ON support_requests(transaction_id) WHERE status != 'closed';
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL, channel_id INTEGER, actor_id INTEGER,
    action TEXT NOT NULL, detail TEXT, created_at TEXT NOT NULL
);
"""

# Colunas criadas depois das tabelas; bancos antigos recebem cada uma sem perder dados.
COLUMNS = {
    "transactions": {"flow_message_id": "INTEGER", "delivery_step": "INTEGER NOT NULL DEFAULT 0", "delete_at": "TEXT"},
    "disputes": {"winner_id": "INTEGER", "staff_id": "INTEGER", "staff_name": "TEXT", "assumed_at": "TEXT",
                 "staff_channel_id": "INTEGER", "staff_message_id": "INTEGER", "panel_message_id": "INTEGER"},
}


def now():
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path):
        self.path = str(path)
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            for table, columns in COLUMNS.items():
                existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        conn.close()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def tx(self):
        """Transação com trava de escrita desde o início (evita corrida entre ler e gravar saldo)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def all(self, sql, *params):
        conn = self._connect()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def one(self, sql, *params):
        rows = self.all(sql, *params)
        return rows[0] if rows else None

    def run(self, sql, *params):
        with self.tx() as conn:
            return conn.execute(sql, params).rowcount


def update(conn, table, row_id, **fields):
    """Nomes de tabela/coluna vêm sempre do código, nunca do usuário."""
    fields["updated_at"] = now()
    conn.execute(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                 (*fields.values(), row_id))


def move(conn, user_id, kind, ref_type, ref_id, *, available=0, pending=0, withdrawing=0, blocked=0,
         received=0, withdrawn=0, actor=None, note=None):
    """Único ponto que altera saldos. Falha (IntegrityError) se o mesmo lançamento já existir."""
    conn.execute("INSERT OR IGNORE INTO wallets (user_id, updated_at) VALUES (?, ?)", (user_id, now()))
    conn.execute(
        "INSERT INTO wallet_transactions (user_id, kind, ref_type, ref_id, available_delta, pending_delta,"
        " withdrawing_delta, blocked_delta, actor_id, note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (user_id, kind, ref_type, str(ref_id), available, pending, withdrawing, blocked, actor, note, now()))
    conn.execute(
        "UPDATE wallets SET available_cents = available_cents + ?, pending_cents = pending_cents + ?,"
        " withdrawing_cents = withdrawing_cents + ?, blocked_cents = blocked_cents + ?,"
        " received_cents = received_cents + ?, withdrawn_cents = withdrawn_cents + ?, updated_at = ?"
        " WHERE user_id = ?",
        (available, pending, withdrawing, blocked, received, withdrawn, now(), user_id))
