"""SQLite WAL operational state store for mandates, payments, and atomic audit writes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mandate_gateway.audit import (
    AuditEntry,
    append_audit_tx,
    connect_sqlite,
    db_path_in,
    ensure_audit_schema,
    write_tx,
)
from mandate_gateway.domain import Cents

type PaymentStatus = Literal["signed", "issued", "failed", "unknown", "cleared"]

_STATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS mandates (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_wallet TEXT NOT NULL UNIQUE,
    treasury TEXT NOT NULL,
    merchants_json TEXT NOT NULL,
    per_purchase_cap_cents INTEGER NOT NULL,
    budget_cents INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    nonce TEXT NOT NULL,
    signature TEXT NOT NULL,
    revoked_at INTEGER,
    agent_private_key TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    derivation_index INTEGER
);
CREATE INDEX IF NOT EXISTS idx_mandates_active
    ON mandates (revoked_at, seq DESC);

CREATE TABLE IF NOT EXISTS payments (
    nonce TEXT PRIMARY KEY,
    agent_wallet TEXT NOT NULL REFERENCES mandates(agent_wallet),
    merchant TEXT NOT NULL,
    card_amount_cents INTEGER NOT NULL,
    total_cents INTEGER,
    valid_before INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('signed', 'issued', 'failed', 'unknown', 'cleared')),
    card_opaque_id TEXT,
    settlement_tx TEXT,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_wallet_status
    ON payments (agent_wallet, status);
"""


class StoreError(Exception):
    """Raised when reading or mutating gateway.db fails."""


class ActiveMandateConflict(Exception):
    """Raised when inserting a mandate while another non-revoked mandate is active."""

    def __init__(self, agent_wallet: str) -> None:
        super().__init__(
            f"Active mandate already exists for {agent_wallet}; pass --replace to revoke it first"
        )
        self.agent_wallet = agent_wallet


@dataclass(frozen=True)
class MandateRow:
    agent_wallet: str
    treasury: str
    merchants: tuple[str, ...]
    per_purchase_cap: Cents
    budget: Cents
    expires_at: int
    nonce: str
    signature: str
    revoked_at: int | None
    agent_private_key: str
    created_at: int
    derivation_index: int | None = None


@dataclass(frozen=True)
class PaymentRecord:
    nonce: str
    agent_wallet: str
    merchant: str
    card_amount: Cents
    total: Cents | None
    valid_before: int
    status: PaymentStatus
    card_opaque_id: str | None
    settlement_tx: str | None
    error: str | None
    created_at: int
    updated_at: int


def _ensure_schema(conn: sqlite3.Connection) -> None:
    ensure_audit_schema(conn)
    conn.executescript(_STATE_SCHEMA_SQL)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _row_to_mandate(row: sqlite3.Row) -> MandateRow:
    try:
        merchants_raw = json.loads(str(row["merchants_json"]))
        if not isinstance(merchants_raw, list) or not all(
            isinstance(item, str) for item in merchants_raw
        ):
            raise ValueError("merchants_json must be a JSON list of strings")
        revoked_raw = row["revoked_at"]
        deriv_raw = row["derivation_index"]
        return MandateRow(
            agent_wallet=str(row["agent_wallet"]),
            treasury=str(row["treasury"]),
            merchants=tuple(merchants_raw),
            per_purchase_cap=Cents(int(row["per_purchase_cap_cents"])),
            budget=Cents(int(row["budget_cents"])),
            expires_at=int(row["expires_at"]),
            nonce=str(row["nonce"]),
            signature=str(row["signature"]),
            revoked_at=None if revoked_raw is None else int(revoked_raw),
            agent_private_key=str(row["agent_private_key"]),
            created_at=int(row["created_at"]),
            derivation_index=None if deriv_raw is None else int(deriv_raw),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise StoreError(f"Malformed mandate row in gateway.db: {exc}") from exc


def _row_to_payment(row: sqlite3.Row) -> PaymentRecord:
    total_raw = row["total_cents"]
    status = str(row["status"])
    if status not in ("signed", "issued", "failed", "unknown", "cleared"):
        raise StoreError(f"Invalid payment status in gateway.db: {status!r}")
    return PaymentRecord(
        nonce=str(row["nonce"]),
        agent_wallet=str(row["agent_wallet"]),
        merchant=str(row["merchant"]),
        card_amount=Cents(int(row["card_amount_cents"])),
        total=None if total_raw is None else Cents(int(total_raw)),
        valid_before=int(row["valid_before"]),
        status=status,
        card_opaque_id=(
            None if row["card_opaque_id"] is None else str(row["card_opaque_id"])
        ),
        settlement_tx=(
            None if row["settlement_tx"] is None else str(row["settlement_tx"])
        ),
        error=None if row["error"] is None else str(row["error"]),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
    )


class GatewayStore:
    def __init__(self, state_dir: Path) -> None:
        self._path = db_path_in(state_dir)

    @property
    def path(self) -> Path:
        return self._path

    def _open(self) -> sqlite3.Connection:
        try:
            conn = connect_sqlite(self._path)
            _ensure_schema(conn)
            return conn
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot open gateway database {self._path}: {exc}") from exc

    def _open_readonly(self) -> sqlite3.Connection | None:
        if not self._path.exists():
            return None
        try:
            return connect_sqlite(self._path)
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot read gateway database {self._path}: {exc}") from exc

    def save_mandate(
        self,
        row: MandateRow,
        *,
        replace_existing: bool = False,
        revoke_active_at: int | None = None,
        record_audit: bool = True,
    ) -> list[MandateRow]:
        try:
            with closing(self._open()) as conn, write_tx(conn):
                active_rows = conn.execute(
                    "SELECT * FROM mandates WHERE revoked_at IS NULL ORDER BY seq DESC"
                ).fetchall()
                revoked: list[MandateRow] = []
                if active_rows:
                    if not replace_existing:
                        raise ActiveMandateConflict(str(active_rows[0]["agent_wallet"]))
                    revoke_ts = row.created_at if revoke_active_at is None else revoke_active_at
                    for active in active_rows:
                        conn.execute(
                            "UPDATE mandates SET revoked_at = ? WHERE agent_wallet = ?",
                            (revoke_ts, active["agent_wallet"]),
                        )
                        updated = _row_to_mandate(
                            conn.execute(
                                "SELECT * FROM mandates WHERE agent_wallet = ?",
                                (active["agent_wallet"],),
                            ).fetchone()
                        )
                        revoked.append(updated)
                        if record_audit:
                            append_audit_tx(
                                conn,
                                "mandate_revoked",
                                {
                                    "agent_wallet": updated.agent_wallet,
                                    "reason": "replaced",
                                },
                                ts=revoke_ts,
                            )

                conn.execute(
                    """
                    INSERT INTO mandates (
                        agent_wallet, treasury, merchants_json, per_purchase_cap_cents,
                        budget_cents, expires_at, nonce, signature, revoked_at,
                        agent_private_key, created_at, derivation_index
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row.agent_wallet,
                        row.treasury,
                        json.dumps(sorted(row.merchants)),
                        int(row.per_purchase_cap),
                        int(row.budget),
                        row.expires_at,
                        row.nonce,
                        row.signature,
                        row.revoked_at,
                        row.agent_private_key,
                        row.created_at,
                        row.derivation_index,
                    ),
                )
                if record_audit:
                    created_data: dict[str, object] = {
                        "treasury": row.treasury,
                        "agent_wallet": row.agent_wallet,
                        "merchants": sorted(row.merchants),
                        "budget_cents": int(row.budget),
                        "per_purchase_cap_cents": int(row.per_purchase_cap),
                        "expires_at": row.expires_at,
                    }
                    if row.derivation_index is not None:
                        created_data["derivation_index"] = row.derivation_index
                    append_audit_tx(
                        conn,
                        "mandate_created",
                        created_data,
                        ts=row.created_at,
                    )
                return revoked
        except sqlite3.IntegrityError as exc:
            raise FileExistsError(f"Mandate already exists for {row.agent_wallet}") from exc
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot save mandate {row.agent_wallet}: {exc}") from exc

    def list_mandates(self) -> list[MandateRow]:
        conn = self._open_readonly()
        if conn is None:
            return []
        try:
            with closing(conn):
                if not _table_exists(conn, "mandates"):
                    return []
                rows = conn.execute("SELECT * FROM mandates ORDER BY seq DESC").fetchall()
                return [_row_to_mandate(row) for row in rows]
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot read mandates from {self._path}: {exc}") from exc

    def latest_mandate(self) -> MandateRow | None:
        conn = self._open_readonly()
        if conn is None:
            return None
        try:
            with closing(conn):
                if not _table_exists(conn, "mandates"):
                    return None
                active = conn.execute(
                    "SELECT * FROM mandates WHERE revoked_at IS NULL ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                if active is not None:
                    return _row_to_mandate(active)
                latest = conn.execute(
                    "SELECT * FROM mandates ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                return None if latest is None else _row_to_mandate(latest)
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot read latest mandate from {self._path}: {exc}") from exc

    def get_mandate(self, agent_wallet: str) -> MandateRow | None:
        conn = self._open_readonly()
        if conn is None:
            return None
        try:
            with closing(conn):
                if not _table_exists(conn, "mandates"):
                    return None
                row = conn.execute(
                    "SELECT * FROM mandates WHERE lower(agent_wallet) = lower(?)",
                    (agent_wallet,),
                ).fetchone()
                return None if row is None else _row_to_mandate(row)
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot read mandate {agent_wallet}: {exc}") from exc

    def next_derivation_index(self, treasury: str) -> int:
        conn = self._open_readonly()
        if conn is None:
            return 0
        try:
            with closing(conn):
                if not _table_exists(conn, "mandates"):
                    return 0
                row = conn.execute(
                    "SELECT MAX(derivation_index) AS max_idx FROM mandates "
                    "WHERE lower(treasury) = lower(?) AND derivation_index IS NOT NULL",
                    (treasury,),
                ).fetchone()
                if row is None or row["max_idx"] is None:
                    return 0
                return int(row["max_idx"]) + 1
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot read derivation index from {self._path}: {exc}") from exc

    def revoke_mandate(
        self,
        agent_wallet: str,
        *,
        revoked_at: int,
        record_audit: bool = True,
    ) -> tuple[MandateRow, bool]:
        try:
            with closing(self._open()) as conn, write_tx(conn):
                row = conn.execute(
                    "SELECT * FROM mandates WHERE lower(agent_wallet) = lower(?)",
                    (agent_wallet,),
                ).fetchone()
                if row is None:
                    raise StoreError(f"Mandate not found for {agent_wallet}")
                existing = _row_to_mandate(row)
                if existing.revoked_at is not None:
                    return existing, False
                conn.execute(
                    "UPDATE mandates SET revoked_at = ? WHERE agent_wallet = ?",
                    (revoked_at, existing.agent_wallet),
                )
                updated_row = conn.execute(
                    "SELECT * FROM mandates WHERE agent_wallet = ?",
                    (existing.agent_wallet,),
                ).fetchone()
                updated = _row_to_mandate(updated_row)
                if record_audit:
                    append_audit_tx(
                        conn,
                        "mandate_revoked",
                        {
                            "agent_wallet": updated.agent_wallet,
                            "revoked_at": updated.revoked_at,
                        },
                        ts=revoked_at,
                    )
                return updated, True
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot revoke mandate {agent_wallet}: {exc}") from exc

    def record_payment_signed(
        self,
        *,
        agent_wallet: str,
        merchant: str,
        nonce: str,
        valid_before: int,
        card_amount: Cents,
        now: int,
    ) -> AuditEntry:
        try:
            with closing(self._open()) as conn, write_tx(conn):
                conn.execute(
                    """
                    INSERT INTO payments (
                        nonce, agent_wallet, merchant, card_amount_cents, total_cents,
                        valid_before, status, card_opaque_id, settlement_tx, error,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, NULL, ?, 'signed', NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        nonce,
                        agent_wallet,
                        merchant,
                        int(card_amount),
                        valid_before,
                        now,
                        now,
                    ),
                )
                return append_audit_tx(
                    conn,
                    "payment_signed",
                    {
                        "agent_wallet": agent_wallet,
                        "merchant": merchant,
                        "nonce": nonce,
                        "valid_before": valid_before,
                        "card_amount_cents": int(card_amount),
                    },
                    ts=now,
                )
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot record signed payment {nonce}: {exc}") from exc

    def record_payment_failed(
        self,
        *,
        agent_wallet: str,
        nonce: str,
        error: str,
        now: int,
    ) -> AuditEntry:
        try:
            with closing(self._open()) as conn, write_tx(conn):
                conn.execute(
                    """
                    UPDATE payments
                    SET status = 'failed', error = ?, updated_at = ?
                    WHERE nonce = ? AND lower(agent_wallet) = lower(?)
                    """,
                    (error, now, nonce, agent_wallet),
                )
                return append_audit_tx(
                    conn,
                    "payment_failed",
                    {
                        "agent_wallet": agent_wallet,
                        "nonce": nonce,
                        "error": error,
                    },
                    ts=now,
                )
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot record failed payment {nonce}: {exc}") from exc

    def record_payment_unknown(
        self,
        *,
        agent_wallet: str,
        nonce: str,
        valid_before: int,
        error: str,
        now: int,
    ) -> AuditEntry:
        try:
            with closing(self._open()) as conn, write_tx(conn):
                conn.execute(
                    """
                    UPDATE payments
                    SET status = 'unknown', error = ?, updated_at = ?
                    WHERE nonce = ? AND lower(agent_wallet) = lower(?)
                    """,
                    (error, now, nonce, agent_wallet),
                )
                return append_audit_tx(
                    conn,
                    "payment_unknown",
                    {
                        "agent_wallet": agent_wallet,
                        "nonce": nonce,
                        "valid_before": valid_before,
                        "error": error,
                    },
                    ts=now,
                )
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot record unknown payment {nonce}: {exc}") from exc

    def record_payment_issued(
        self,
        *,
        agent_wallet: str,
        merchant: str,
        nonce: str,
        card_opaque_id: str,
        settlement_tx: str,
        card_amount: Cents,
        total: Cents,
        now: int,
    ) -> AuditEntry:
        try:
            with closing(self._open()) as conn, write_tx(conn):
                cursor = conn.execute(
                    """
                    UPDATE payments
                    SET status = 'issued',
                        card_opaque_id = ?,
                        settlement_tx = ?,
                        total_cents = ?,
                        error = NULL,
                        updated_at = ?
                    WHERE nonce = ? AND lower(agent_wallet) = lower(?)
                    """,
                    (
                        card_opaque_id,
                        settlement_tx,
                        int(total),
                        now,
                        nonce,
                        agent_wallet,
                    ),
                )
                if cursor.rowcount == 0:
                    conn.execute(
                        """
                        INSERT INTO payments (
                            nonce, agent_wallet, merchant, card_amount_cents, total_cents,
                            valid_before, status, card_opaque_id, settlement_tx, error,
                            created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'issued', ?, ?, NULL, ?, ?)
                        """,
                        (
                            nonce,
                            agent_wallet,
                            merchant,
                            int(card_amount),
                            int(total),
                            now,
                            card_opaque_id,
                            settlement_tx,
                            now,
                            now,
                        ),
                    )
                return append_audit_tx(
                    conn,
                    "card_issued",
                    {
                        "agent_wallet": agent_wallet,
                        "merchant": merchant,
                        "nonce": nonce,
                        "card_opaque_id": card_opaque_id,
                        "settlement_tx": settlement_tx,
                        "card_amount_cents": int(card_amount),
                        "total_cents": int(total),
                    },
                    ts=now,
                )
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot record issued card for {nonce}: {exc}") from exc

    def get_payment(self, nonce: str) -> PaymentRecord | None:
        conn = self._open_readonly()
        if conn is None:
            return None
        try:
            with closing(conn):
                if not _table_exists(conn, "payments"):
                    return None
                row = conn.execute(
                    "SELECT * FROM payments WHERE nonce = ?",
                    (nonce,),
                ).fetchone()
                return None if row is None else _row_to_payment(row)
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot read payment {nonce} from {self._path}: {exc}") from exc

    def record_payment_cleared(
        self,
        *,
        agent_wallet: str,
        nonce: str,
        reason: str,
        now: int,
    ) -> AuditEntry:
        try:
            with closing(self._open()) as conn, write_tx(conn):
                cursor = conn.execute(
                    """
                    UPDATE payments
                    SET status = 'cleared', error = ?, updated_at = ?
                    WHERE nonce = ?
                      AND lower(agent_wallet) = lower(?)
                      AND status IN ('signed', 'unknown')
                    """,
                    (reason, now, nonce, agent_wallet),
                )
                if cursor.rowcount == 0:
                    raise StoreError(
                        f"Payment {nonce} for {agent_wallet} is not unsettled or does not exist"
                    )
                return append_audit_tx(
                    conn,
                    "payment_cleared",
                    {
                        "agent_wallet": agent_wallet,
                        "nonce": nonce,
                        "reason": reason,
                    },
                    ts=now,
                )
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot clear payment {nonce}: {exc}") from exc

    def unsettled_payments(self, agent_wallet: str | None = None) -> list[PaymentRecord]:
        conn = self._open_readonly()
        if conn is None:
            return []
        try:
            with closing(conn):
                if not _table_exists(conn, "payments"):
                    return []
                if agent_wallet is None:
                    rows = conn.execute(
                        """
                        SELECT * FROM payments
                        WHERE status IN ('signed', 'unknown')
                        ORDER BY created_at ASC, nonce ASC
                        """
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM payments
                        WHERE lower(agent_wallet) = lower(?)
                          AND status IN ('signed', 'unknown')
                        ORDER BY created_at ASC, nonce ASC
                        """,
                        (agent_wallet,),
                    ).fetchall()
                return [_row_to_payment(row) for row in rows]
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot read unsettled payments from {self._path}: {exc}") from exc

    def mock_balance(self, agent_wallet: str) -> Cents:
        conn = self._open_readonly()
        if conn is None:
            return Cents(0)
        try:
            with closing(conn):
                if not _table_exists(conn, "mandates"):
                    return Cents(0)
                mandate = conn.execute(
                    "SELECT agent_wallet, budget_cents FROM mandates WHERE lower(agent_wallet) = lower(?)",
                    (agent_wallet,),
                ).fetchone()
                if mandate is None:
                    return Cents(0)
                spent = 0
                if _table_exists(conn, "payments"):
                    spent_row = conn.execute(
                        """
                        SELECT COALESCE(SUM(card_amount_cents), 0) AS spent
                        FROM payments
                        WHERE lower(agent_wallet) = lower(?) AND status = 'issued'
                        """,
                        (agent_wallet,),
                    ).fetchone()
                    if spent_row is not None:
                        spent = int(spent_row["spent"])
                return Cents(max(0, int(mandate["budget_cents"]) - spent))
        except sqlite3.DatabaseError as exc:
            raise StoreError(f"Cannot compute mock balance from {self._path}: {exc}") from exc
