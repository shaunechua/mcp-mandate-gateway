"""Append-only hash-chained SQLite audit log."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from mandate_gateway.permissions import (
    ensure_private_dir,
    restrict_path_to_current_user,
)

DB_FILENAME = "gateway.db"
GENESIS_HASH = "0" * 64
_SQLITE_TIMEOUT_S = 30.0
_SQLITE_BUSY_TIMEOUT_MS = 30_000
_FORBIDDEN_AUDIT_KEYS = frozenset({
    "card_html",
    "private_key",
    "agent_private_key",
    "wallet_private_key",
    "pan",
    "cvv",
})

_AUDIT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audit_entries (
    seq INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    data_json TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    ts: int
    kind: str
    data: dict[str, Any]
    prev_hash: str
    hash: str


@dataclass(frozen=True)
class AuditValid:
    count: int
    head_hash: str

    def summary(self) -> dict[str, Any]:
        return {"valid": True, "entries": self.count, "head_hash": self.head_hash}


@dataclass(frozen=True)
class AuditBroken:
    line: int
    reason: str

    def summary(self) -> dict[str, Any]:
        return {"valid": False, "broken_line": self.line, "reason": self.reason}


def db_path_in(state_dir: Path) -> Path:
    return state_dir / DB_FILENAME


def reject_forbidden_keys(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in _FORBIDDEN_AUDIT_KEYS:
                raise ValueError(f"Refusing to log sensitive field {key!r} to audit log")
            reject_forbidden_keys(item)
    elif isinstance(value, list):
        for item in value:
            reject_forbidden_keys(item)


def compute_entry_hash(
    *,
    seq: int,
    ts: int,
    kind: str,
    data: dict[str, Any],
    prev_hash: str,
) -> str:
    payload = {
        "seq": seq,
        "ts": ts,
        "kind": kind,
        "data": data,
        "prev_hash": prev_hash,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def connect_sqlite(path: Path) -> sqlite3.Connection:
    existed = path.exists()
    ensure_private_dir(path.parent)
    conn = sqlite3.connect(path, timeout=_SQLITE_TIMEOUT_S, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        if not existed:
            restrict_path_to_current_user(path, is_dir=False)
            for suffix in ("-wal", "-shm"):
                sidecar = path.with_name(path.name + suffix)
                if sidecar.exists():
                    restrict_path_to_current_user(sidecar, is_dir=False)
    except Exception:
        conn.close()
        raise
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Generator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def ensure_audit_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_AUDIT_SCHEMA_SQL)


def append_audit_tx(
    conn: sqlite3.Connection,
    kind: str,
    data: dict[str, Any],
    *,
    ts: int | None = None,
) -> AuditEntry:
    if not kind:
        raise ValueError("Audit event kind must be non-empty")
    reject_forbidden_keys(data)

    row = conn.execute(
        "SELECT seq, hash FROM audit_entries ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    if row is None:
        seq = 1
        prev_hash = GENESIS_HASH
    else:
        seq = int(row["seq"]) + 1
        prev_hash = str(row["hash"])

    entry_ts = int(time.time()) if ts is None else ts
    data_json = json.dumps(data, sort_keys=True, separators=(",", ":"))
    digest = compute_entry_hash(
        seq=seq,
        ts=entry_ts,
        kind=kind,
        data=data,
        prev_hash=prev_hash,
    )
    conn.execute(
        """
        INSERT INTO audit_entries (seq, ts, kind, data_json, prev_hash, hash)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (seq, entry_ts, kind, data_json, prev_hash, digest),
    )
    return AuditEntry(
        seq=seq,
        ts=entry_ts,
        kind=kind,
        data=dict(data),
        prev_hash=prev_hash,
        hash=digest,
    )


def format_audit_jsonl(entries: list[AuditEntry]) -> str:
    if not entries:
        return ""
    return (
        "\n".join(
            json.dumps(asdict(entry), sort_keys=True, separators=(",", ":"))
            for entry in entries
        )
        + "\n"
    )


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


class AuditLog:
    def __init__(self, path: Path) -> None:
        self._path = path

    @classmethod
    def in_state_dir(cls, state_dir: Path) -> AuditLog:
        return cls(db_path_in(state_dir))

    @property
    def path(self) -> Path:
        return self._path

    def append(self, kind: str, **data: Any) -> AuditEntry:
        if not kind:
            raise ValueError("Audit event kind must be non-empty")
        reject_forbidden_keys(data)
        with closing(connect_sqlite(self._path)) as conn:
            ensure_audit_schema(conn)
            with write_tx(conn):
                return append_audit_tx(conn, kind, data)

    def read_entries(self) -> list[AuditEntry]:
        if not self._path.exists():
            return []
        with closing(connect_sqlite(self._path)) as conn:
            if not _table_exists(conn, "audit_entries"):
                return []
            rows = conn.execute(
                "SELECT seq, ts, kind, data_json, prev_hash, hash FROM audit_entries ORDER BY seq ASC"
            ).fetchall()
        entries: list[AuditEntry] = []
        for row in rows:
            data = json.loads(str(row["data_json"]))
            entries.append(
                AuditEntry(
                    seq=int(row["seq"]),
                    ts=int(row["ts"]),
                    kind=str(row["kind"]),
                    data=dict(data),
                    prev_hash=str(row["prev_hash"]),
                    hash=str(row["hash"]),
                )
            )
        return entries

    def export_jsonl(self) -> str:
        return format_audit_jsonl(self.read_entries())

    def verify(self) -> AuditValid | AuditBroken:
        if not self._path.exists():
            return AuditValid(count=0, head_hash=GENESIS_HASH)

        try:
            with closing(connect_sqlite(self._path)) as conn:
                if not _table_exists(conn, "audit_entries"):
                    return AuditValid(count=0, head_hash=GENESIS_HASH)
                rows = conn.execute(
                    "SELECT seq, ts, kind, data_json, prev_hash, hash "
                    "FROM audit_entries ORDER BY seq ASC"
                ).fetchall()
        except sqlite3.DatabaseError as exc:
            return AuditBroken(line=1, reason=f"corrupt audit database: {exc}")

        expected_prev = GENESIS_HASH
        count = 0

        for idx, row in enumerate(rows, start=1):
            seq = row["seq"]
            if seq != idx:
                return AuditBroken(
                    line=idx,
                    reason=f"sequence mismatch: expected {idx}, found {seq!r}",
                )
            if row["prev_hash"] != expected_prev:
                return AuditBroken(line=idx, reason="prev_hash chain mismatch")
            try:
                data = json.loads(str(row["data_json"]))
            except (TypeError, ValueError) as exc:
                return AuditBroken(line=idx, reason=f"invalid JSON in data: {exc}")
            if not isinstance(data, dict):
                return AuditBroken(line=idx, reason="data field is not a JSON object")

            expected_hash = compute_entry_hash(
                seq=int(seq),
                ts=int(row["ts"]),
                kind=str(row["kind"]),
                data=data,
                prev_hash=str(row["prev_hash"]),
            )
            if row["hash"] != expected_hash:
                return AuditBroken(line=idx, reason="entry hash mismatch")

            expected_prev = str(row["hash"])
            count += 1

        return AuditValid(count=count, head_hash=expected_prev)
