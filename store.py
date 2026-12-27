"""The SQLite tables, and the one function that records a result from Nuvei."""

from __future__ import annotations

import os
import sqlite3
import uuid
from decimal import Decimal
from typing import NamedTuple

sqlite3.register_adapter(Decimal, str)
sqlite3.register_converter("DECIMAL_TEXT", lambda value: Decimal(value.decode()))

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    client_unique_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    amount DECIMAL_TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'created',
    message TEXT NOT NULL DEFAULT '',
    nuvei_transaction_id TEXT NOT NULL DEFAULT '',
    auth_code TEXT NOT NULL DEFAULT '',
    test_card TEXT NOT NULL,
    customer_ip TEXT NOT NULL,
    customer_id TEXT NOT NULL DEFAULT '',
    saved_card_id TEXT NOT NULL DEFAULT '',
    session_token TEXT NOT NULL DEFAULT '',
    three_d_version TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders (id),
    client_unique_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    amount DECIMAL_TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'sent',
    message TEXT NOT NULL DEFAULT '',
    nuvei_transaction_id TEXT NOT NULL DEFAULT ''
);
-- One settle, void or refund at a time, so a double click cannot send two.
CREATE UNIQUE INDEX IF NOT EXISTS one_open_action ON actions (order_id)
    WHERE status IN ('sent', 'unknown', 'pending');
CREATE TABLE IF NOT EXISTS disputes (
    id INTEGER PRIMARY KEY,
    body_hash TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    client_unique_id TEXT,
    transaction_id TEXT,
    amount DECIMAL_TEXT,
    currency TEXT,
    status TEXT,
    reason TEXT,
    due_date TEXT
);
"""
# Sent to Nuvei, with no final result yet.
WAITING = ("sent", "unknown", "pending")
STATUS_FOR = {"DECLINED": "declined", "ERROR": "failed", "PENDING": "pending"}
STATUS_WHEN_APPROVED = {"Sale": "paid", "Auth": "authorized"}


class Result(NamedTuple):
    """What Nuvei says about one payment, settle, void or refund."""

    kind: str
    status: str
    transaction_id: str
    auth_code: str = ""
    saved_card_id: str = ""
    message: str = ""


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(os.environ.get("DATABASE_PATH", "db.sqlite3"), detect_types=sqlite3.PARSE_DECLTYPES)
    db.row_factory = sqlite3.Row
    return db


def new_id() -> str:
    return f"order-{uuid.uuid4().hex}"


def create_order(db: sqlite3.Connection, **values: object) -> sqlite3.Row:
    values["client_unique_id"] = new_id()
    columns = ", ".join(values)
    marks = ", ".join("?" * len(values))
    with db:
        cursor = db.execute(f"INSERT INTO orders ({columns}) VALUES ({marks})", tuple(values.values()))
    return get_order(db, cursor.lastrowid)


def get_order(db: sqlite3.Connection, order_id: int | None) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def get_actions(db: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return db.execute("SELECT * FROM actions WHERE order_id = ? ORDER BY id", (order_id,)).fetchall()


def find(db: sqlite3.Connection, client_unique_id: str) -> tuple[str, sqlite3.Row | None]:
    """Return the table and the row of the call that was sent with *client_unique_id*."""
    for table in ("orders", "actions"):
        row = db.execute(f"SELECT * FROM {table} WHERE client_unique_id = ?", (client_unique_id,)).fetchone()
        if row:
            return table, row
    return "", None


def update_order(db: sqlite3.Connection, order_id: int, **values: object) -> None:
    columns = ", ".join(f"{name} = ?" for name in values)
    with db:
        db.execute(f"UPDATE orders SET {columns} WHERE id = ?", (*values.values(), order_id))


def claim(db: sqlite3.Connection, order_id: int, status: str) -> bool:
    """Move an order from *status* to "sent". Only one request can, so a reloaded page cannot pay twice."""
    with db:
        return (
            db.execute("UPDATE orders SET status = 'sent' WHERE id = ? AND status = ?", (order_id, status)).rowcount
            == 1
        )


def create_action(db: sqlite3.Connection, order: sqlite3.Row, kind: str, amount: Decimal) -> str | None:
    """Return the ID to send to Nuvei, or None if another action on this order has no result yet."""
    client_unique_id = new_id()
    try:
        with db:
            db.execute(
                "INSERT INTO actions (order_id, client_unique_id, kind, amount, currency) VALUES (?, ?, ?, ?, ?)",
                (order["id"], client_unique_id, kind, amount, order["currency"]),
            )
    except sqlite3.IntegrityError:
        return None
    return client_unique_id


def refunded(db: sqlite3.Connection, order_id: int) -> Decimal:
    rows = db.execute(
        "SELECT amount FROM actions WHERE order_id = ? AND kind = 'Credit' AND status = 'approved'", (order_id,)
    )
    return sum((row["amount"] for row in rows), Decimal(0))


def record_error(db: sqlite3.Connection, client_unique_id: str, status: str, message: str) -> None:
    """Save why a call failed, unless a webhook has already reported its result."""
    table, _ = find(db, client_unique_id)
    with db:
        db.execute(
            f"UPDATE {table} SET status = ?, message = ? WHERE client_unique_id = ? AND status IN ('created', 'sent')",
            (status, message, client_unique_id),
        )


def record_result(db: sqlite3.Connection, client_unique_id: str, result: Result) -> bool:
    """Save a result once. The API answer, the webhook and a lookup can all report the same one."""
    table, row = find(db, client_unique_id)
    approved = result.status == "APPROVED"
    # Nuvei also reports the 3D Secure step as approved, with the kind "Auth3D". No money has moved then.
    if row is None or (approved and result.kind != row["kind"]):
        return False
    status = STATUS_WHEN_APPROVED.get(row["kind"], "approved") if approved else STATUS_FOR.get(result.status)
    if status is None:
        return False
    with db:
        changed = db.execute(
            f"UPDATE {table} SET status = ?, message = ?, nuvei_transaction_id = ? "
            "WHERE id = ? AND status IN ('sent', 'unknown', 'pending', 'challenge')",
            (status, result.message, result.transaction_id, row["id"]),
        ).rowcount
        if not changed:
            return False
        if table == "orders":
            db.execute(
                "UPDATE orders SET auth_code = ?, saved_card_id = ? WHERE id = ?",
                (result.auth_code, result.saved_card_id if row["customer_id"] else "", row["id"]),
            )
        elif approved:
            _update_order_after(db, row, result)
    return True


def _update_order_after(db: sqlite3.Connection, action: sqlite3.Row, result: Result) -> None:
    order_id = action["order_id"]
    if action["kind"] == "Settle":
        # A refund has to name the settle, not the authorization.
        db.execute(
            "UPDATE orders SET status = 'paid', nuvei_transaction_id = ?, auth_code = ? WHERE id = ?",
            (result.transaction_id, result.auth_code, order_id),
        )
    elif action["kind"] == "Void":
        db.execute("UPDATE orders SET status = 'voided' WHERE id = ?", (order_id,))
    else:
        order = get_order(db, order_id)
        status = "refunded" if refunded(db, order_id) >= order["amount"] else "partially refunded"
        db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))


def save_dispute(db: sqlite3.Connection, body_hash: str, **values: object) -> None:
    """Save a dispute event once, however often Nuvei sends it."""
    values["body_hash"] = body_hash
    columns = ", ".join(values)
    marks = ", ".join("?" * len(values))
    with db:
        db.execute(f"INSERT OR IGNORE INTO disputes ({columns}) VALUES ({marks})", tuple(values.values()))
