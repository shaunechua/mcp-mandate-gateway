"""Behavioral tests for mandate signing, verification, storage, and revocation."""

from __future__ import annotations

import json
from pathlib import Path

from eth_account import Account
import pytest

from mandate_gateway.domain import Cents, MerchantId
from mandate_gateway.mandate import (
    ActiveMandateExistsError,
    MandateVerificationError,
    create_mandate,
    load_active_mandate,
    load_latest_mandate,
    load_mandate_file,
    mandate_file_path,
    mark_mandate_revoked,
)
from mandate_gateway.policy import Denied, authorize

NOW = 1_700_000_000


def test_mandate_sign_and_verify_roundtrip(tmp_path: Path) -> None:
    treasury = Account.create()
    record, revoked = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1500),
        expires_at=NOW + 3600,
        now=NOW,
    )
    assert revoked == []

    loaded = load_active_mandate(tmp_path, expected_treasury=treasury.address)
    assert loaded is not None
    assert loaded.terms == record.terms
    assert loaded.state.signature == record.state.signature
    assert loaded.state.revoked_at is None

    file_loaded = load_mandate_file(
        mandate_file_path(tmp_path, record.terms.agent_wallet),
        expected_treasury=treasury.address,
    )
    assert file_loaded.terms == record.terms


def test_mandate_edited_cap_fails_verification(tmp_path: Path) -> None:
    treasury = Account.create()
    record, _ = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1000),
        expires_at=NOW + 3600,
        now=NOW,
    )
    path = mandate_file_path(tmp_path, record.terms.agent_wallet)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["terms"]["per_purchase_cap"] = 2000
    path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(MandateVerificationError):
        load_active_mandate(tmp_path, expected_treasury=treasury.address)


def test_mandate_wrong_anchor_fails_verification(tmp_path: Path) -> None:
    treasury = Account.create()
    other_anchor = Account.create()
    create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1000),
        expires_at=NOW + 3600,
        now=NOW,
    )

    with pytest.raises(MandateVerificationError):
        load_active_mandate(tmp_path, expected_treasury=other_anchor.address)


def test_revoked_mandate_is_reported_revoked_not_tampered(tmp_path: Path) -> None:
    treasury = Account.create()
    record, _ = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1500),
        expires_at=NOW + 3600,
        now=NOW,
    )

    first = mark_mandate_revoked(tmp_path, record.terms.agent_wallet, revoked_at=NOW + 50)
    second = mark_mandate_revoked(tmp_path, record.terms.agent_wallet, revoked_at=NOW + 100)
    assert first.state.revoked_at == NOW + 50
    assert second.state.revoked_at == NOW + 50

    assert load_active_mandate(tmp_path, expected_treasury=treasury.address) is None

    latest = load_latest_mandate(tmp_path, expected_treasury=treasury.address)
    assert latest is not None
    assert latest.state.revoked_at == NOW + 50

    decision = authorize(
        latest.terms,
        latest.state,
        merchant=MerchantId.LAZADA,
        total=Cents(800),
        confirm_under=Cents(1000),
        balance=Cents(2000),
        now=NOW + 60,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "revoked"


def test_create_with_active_mandate_refuses_and_replace_keeps_old_key_file(tmp_path: Path) -> None:
    treasury = Account.create()
    first, _ = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1000),
        expires_at=NOW + 3600,
        now=NOW,
    )

    with pytest.raises(ActiveMandateExistsError):
        create_mandate(
            tmp_path,
            treasury_private_key=treasury.key.hex(),
            budget=Cents(2000),
            per_purchase_cap=Cents(1000),
            expires_at=NOW + 7200,
            now=NOW + 10,
        )

    second, revoked = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2500),
        per_purchase_cap=Cents(1500),
        expires_at=NOW + 7200,
        replace_existing=True,
        now=NOW + 10,
    )
    assert second.terms.agent_wallet != first.terms.agent_wallet
    assert [rec.terms.agent_wallet for rec in revoked] == [first.terms.agent_wallet]

    old_path = mandate_file_path(tmp_path, first.terms.agent_wallet)
    new_path = mandate_file_path(tmp_path, second.terms.agent_wallet)
    assert old_path.exists()
    assert new_path.exists()

    old_loaded = load_mandate_file(old_path, expected_treasury=treasury.address)
    assert old_loaded.state.revoked_at is not None
    assert old_loaded.state.agent_private_key == first.state.agent_private_key

    active = load_active_mandate(tmp_path, expected_treasury=treasury.address)
    assert active is not None
    assert active.terms.agent_wallet == second.terms.agent_wallet


@pytest.mark.parametrize(
    ("budget", "cap"),
    [
        (Cents(400), Cents(400)),
        (Cents(1000), Cents(400)),
        (Cents(1000), Cents(1500)),
        (Cents(5000), Cents(3100)),
    ],
)
def test_create_validates_cap_and_budget_bounds(
    tmp_path: Path,
    budget: Cents,
    cap: Cents,
) -> None:
    treasury = Account.create()
    with pytest.raises(ValueError):
        create_mandate(
            tmp_path,
            treasury_private_key=treasury.key.hex(),
            budget=budget,
            per_purchase_cap=cap,
            expires_at=NOW + 3600,
            now=NOW,
        )
