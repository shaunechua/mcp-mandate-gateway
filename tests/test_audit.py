"""Behavioral tests for the hash-chained JSONL audit log."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mandate_gateway.audit import AuditBroken, AuditLog, AuditValid


def test_audit_chain_verifies_and_detects_first_edited_line(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    assert log.verify() == AuditValid(count=0, head_hash="0" * 64)

    e1 = log.append("mandate_created", agent_wallet="0xabc", budget_cents=2000)
    e2 = log.append("payment_signed", nonce="0x123", valid_before=1_700_000_500)
    e3 = log.append("card_issued", card_opaque_id="card_1", settlement_tx="0xdead")

    assert e2.prev_hash == e1.hash
    assert e3.prev_hash == e2.hash
    assert log.verify() == AuditValid(count=3, head_hash=e3.hash)

    lines = log.path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[1])
    tampered["data"]["valid_before"] = 9_999_999_999
    lines[1] = json.dumps(tampered, sort_keys=True, separators=(",", ":"))
    log.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = log.verify()
    assert isinstance(result, AuditBroken)
    assert result.line == 2


def test_audit_refuses_secret_fields(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    with pytest.raises(ValueError):
        log.append("card_issued", card_html="<html>secret</html>")
    with pytest.raises(ValueError):
        log.append("mandate_created", nested={"agent_private_key": "0x1234"})
    assert not log.path.exists()


def test_audit_append_reads_long_utf8_crlf_tail_and_empty_file(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    log.path.write_bytes(b"")
    e1 = log.append("seed", note="日本語🚀é" * 1500)
    raw = json.loads(log.path.read_text(encoding="utf-8").splitlines()[0])
    line = json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert len(line.encode("utf-8")) > 10_000
    log.path.write_bytes((line + "\r\n").encode("utf-8"))

    e2 = log.append("after_crlf", ok=True)
    assert (e2.seq, e2.prev_hash) == (2, e1.hash)
    assert log.verify() == AuditValid(count=2, head_hash=e2.hash)


def test_audit_append_raises_on_malformed_tail(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    log.append("seed", ok=True)
    with log.path.open("ab") as handle:
        handle.write(b"{broken json\r\n   \r\n")
    before = log.path.read_bytes()

    with pytest.raises(json.JSONDecodeError):
        log.append("next", ok=True)
    assert log.path.read_bytes() == before
