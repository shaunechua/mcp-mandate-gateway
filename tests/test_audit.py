"""Behavioral tests for the hash-chained SQLite audit log."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from mandate_gateway import permissions
from mandate_gateway.audit import AuditBroken, AuditLog, AuditValid


def test_audit_chain_verifies_and_detects_edited_or_deleted_row(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "gateway.db")
    assert log.verify() == AuditValid(count=0, head_hash="0" * 64)

    e1 = log.append("mandate_created", agent_wallet="0xabc", budget_cents=2000)
    e2 = log.append("payment_signed", nonce="0x123", valid_before=1_700_000_500)
    e3 = log.append("card_issued", card_opaque_id="card_1", settlement_tx="0xdead")

    assert e2.prev_hash == e1.hash
    assert e3.prev_hash == e2.hash
    assert log.verify() == AuditValid(count=3, head_hash=e3.hash)

    exported = log.export_jsonl().splitlines()
    assert len(exported) == 3
    assert json.loads(exported[1])["data"]["valid_before"] == 1_700_000_500

    with closing(sqlite3.connect(log.path)) as conn:
        tampered = json.dumps({"nonce": "0x123", "valid_before": 9_999_999_999}, sort_keys=True)
        conn.execute("UPDATE audit_entries SET data_json = ? WHERE seq = 2", (tampered,))
        conn.commit()

    result = log.verify()
    assert isinstance(result, AuditBroken)
    assert result.line == 2

    # Deleting a row creates a sequence gap that verify() catches.
    with closing(sqlite3.connect(log.path)) as conn:
        conn.execute("DELETE FROM audit_entries WHERE seq = 2")
        conn.commit()

    gap_result = log.verify()
    assert isinstance(gap_result, AuditBroken)
    assert gap_result.line == 2


def test_audit_refuses_secret_fields(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "gateway.db")
    with pytest.raises(ValueError):
        log.append("card_issued", card_html="<html>secret</html>")
    with pytest.raises(ValueError):
        log.append("mandate_created", nested={"agent_private_key": "0x1234"})
    assert not log.path.exists()


def test_audit_concurrent_appends_preserve_valid_chain(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "gateway.db")

    def worker(idx: int) -> int:
        entry = log.append("concurrent_event", idx=idx)
        return entry.seq

    with ThreadPoolExecutor(max_workers=8) as pool:
        seqs = list(pool.map(worker, range(24)))

    assert sorted(seqs) == list(range(1, 25))
    result = log.verify()
    assert isinstance(result, AuditValid)
    assert result.count == 24


def test_audit_verify_reports_corrupt_database(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "gateway.db")
    log.path.write_bytes(b"not a sqlite database")

    result = log.verify()
    assert isinstance(result, AuditBroken)
    assert result.line == 1


def test_database_permissions_restrict_access_to_current_user(tmp_path: Path) -> None:
    state_dir = tmp_path / "private-state"
    log = AuditLog.in_state_dir(state_dir)
    log.append("perm_check", ok=True)

    if sys.platform == "win32":
        sid = permissions._current_user_sid()
        db_sddl = permissions.read_windows_dacl_sddl(log.path)
        dir_sddl = permissions.read_windows_dacl_sddl(state_dir)
        assert db_sddl.startswith("D:P") and db_sddl.endswith(f"(A;;FA;;;{sid})")
        assert db_sddl.count("(") == 1
        assert dir_sddl.startswith("D:P") and dir_sddl.endswith(f"(A;OICI;FA;;;{sid})")
        assert dir_sddl.count("(") == 1
    else:
        assert stat.S_IMODE(os.stat(state_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(log.path).st_mode) == 0o600
