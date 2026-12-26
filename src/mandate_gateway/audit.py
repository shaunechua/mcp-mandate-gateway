"""Append-only hash-chained JSONL audit log."""

from __future__ import annotations

import hashlib
import io
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

GENESIS_HASH = "0" * 64
_TAIL_CHUNK_SIZE = 4096
_FORBIDDEN_AUDIT_KEYS = frozenset({
    "card_html",
    "private_key",
    "agent_private_key",
    "wallet_private_key",
    "pan",
    "cvv",
})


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


def _reject_forbidden_keys(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in _FORBIDDEN_AUDIT_KEYS:
                raise ValueError(f"Refusing to log sensitive field {key!r} to audit log")
            _reject_forbidden_keys(item)
    elif isinstance(value, list):
        for item in value:
            _reject_forbidden_keys(item)


def _compute_entry_hash(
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


def _read_last_nonblank_line(path: Path) -> str | None:
    with path.open("rb") as handle:
        pos = handle.seek(0, io.SEEK_END)
        buf = b""
        while pos > 0:
            read_size = min(_TAIL_CHUNK_SIZE, pos)
            pos -= read_size
            handle.seek(pos)
            buf = handle.read(read_size) + buf
            trimmed = buf.rstrip(b" \t\r\n")
            if not trimmed:
                buf = b""
                continue
            _, sep, tail = trimmed.rpartition(b"\n")
            if sep or pos == 0:
                return tail.decode("utf-8")
            buf = trimmed
    return None


class AuditLog:
    def __init__(self, path: Path) -> None:
        self._path = path

    @classmethod
    def in_state_dir(cls, state_dir: Path) -> AuditLog:
        return cls(state_dir / "audit.jsonl")

    @property
    def path(self) -> Path:
        return self._path

    def append(self, kind: str, **data: Any) -> AuditEntry:
        if not kind:
            raise ValueError("Audit event kind must be non-empty")
        _reject_forbidden_keys(data)

        prev_hash = GENESIS_HASH
        seq = 1
        if self._path.exists():
            last_line = _read_last_nonblank_line(self._path)
            if last_line is not None:
                last = json.loads(last_line)
                seq = int(last["seq"]) + 1
                prev_hash = str(last["hash"])

        ts = int(time.time())
        digest = _compute_entry_hash(
            seq=seq,
            ts=ts,
            kind=kind,
            data=data,
            prev_hash=prev_hash,
        )
        entry = AuditEntry(
            seq=seq,
            ts=ts,
            kind=kind,
            data=data,
            prev_hash=prev_hash,
            hash=digest,
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(asdict(entry), sort_keys=True, separators=(",", ":")) + "\n")
            handle.flush()
        return entry

    def read_entries(self) -> list[AuditEntry]:
        if not self._path.exists():
            return []
        entries: list[AuditEntry] = []
        for raw_line in self._path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            item = json.loads(raw_line)
            entries.append(
                AuditEntry(
                    seq=int(item["seq"]),
                    ts=int(item["ts"]),
                    kind=str(item["kind"]),
                    data=dict(item["data"]),
                    prev_hash=str(item["prev_hash"]),
                    hash=str(item["hash"]),
                )
            )
        return entries

    def verify(self) -> AuditValid | AuditBroken:
        if not self._path.exists():
            return AuditValid(count=0, head_hash=GENESIS_HASH)

        lines = self._path.read_text(encoding="utf-8").splitlines()
        expected_prev = GENESIS_HASH
        count = 0

        for idx, raw_line in enumerate(lines, start=1):
            if not raw_line.strip():
                return AuditBroken(line=idx, reason="blank line in audit chain")
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError as exc:
                return AuditBroken(line=idx, reason=f"invalid JSON: {exc.msg}")
            if not isinstance(record, dict):
                return AuditBroken(line=idx, reason="entry is not a JSON object")

            required = ("seq", "ts", "kind", "data", "prev_hash", "hash")
            if any(field not in record for field in required):
                return AuditBroken(line=idx, reason="missing required audit fields")

            if record["seq"] != idx:
                return AuditBroken(
                    line=idx,
                    reason=f"sequence mismatch: expected {idx}, found {record['seq']!r}",
                )
            if record["prev_hash"] != expected_prev:
                return AuditBroken(line=idx, reason="prev_hash chain mismatch")
            if not isinstance(record["data"], dict):
                return AuditBroken(line=idx, reason="data field is not a JSON object")

            expected_hash = _compute_entry_hash(
                seq=int(record["seq"]),
                ts=int(record["ts"]),
                kind=str(record["kind"]),
                data=record["data"],
                prev_hash=str(record["prev_hash"]),
            )
            if record["hash"] != expected_hash:
                return AuditBroken(line=idx, reason="entry hash mismatch")

            expected_prev = str(record["hash"])
            count += 1

        return AuditValid(count=count, head_hash=expected_prev)
