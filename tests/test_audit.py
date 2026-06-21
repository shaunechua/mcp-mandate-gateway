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
