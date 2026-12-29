"""Behavioral tests for mandate signing, verification, storage, and revocation."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

from mandate_gateway.audit import db_path_in
from mandate_gateway.domain import ANY_SHOP, Cents, MerchantId, ShopHost
from mandate_gateway.mandate import (
    ActiveMandateExistsError,
    MandateRecord,
    MandateState,
    MandateTerms,
    MandateVerificationError,
    build_mandate_typed_data,
    create_mandate,
    derive_agent_account,
    list_mandates,
    load_latest_mandate,
    mark_mandate_revoked,
    save_new_mandate,
)
from mandate_gateway.policy import Denied, authorize

NOW = 1_700_000_000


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
    with closing(sqlite3.connect(db_path_in(tmp_path))) as conn:
        conn.execute(
            "UPDATE mandates SET per_purchase_cap_cents = 2000 WHERE agent_wallet = ?",
            (record.terms.agent_wallet,),
        )
        conn.commit()

    with pytest.raises(MandateVerificationError):
        load_latest_mandate(tmp_path, expected_treasury=treasury.address)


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
        load_latest_mandate(tmp_path, expected_treasury=other_anchor.address)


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

    latest = load_latest_mandate(tmp_path, expected_treasury=treasury.address)
    assert latest is not None
    assert latest.state.revoked_at == NOW + 50

    decision = authorize(
        latest.terms,
        latest.state,
        shop=MerchantId.LAZADA.shop,
        total=Cents(800),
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

    stored = {rec.terms.agent_wallet: rec for rec in list_mandates(tmp_path)}
    assert first.terms.agent_wallet in stored
    assert second.terms.agent_wallet in stored

    old_loaded = stored[first.terms.agent_wallet]
    assert old_loaded.state.revoked_at is not None
    assert old_loaded.state.agent_private_key == first.state.agent_private_key

    active = load_latest_mandate(tmp_path, expected_treasury=treasury.address)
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


def test_legacy_lazada_mandate_file_loads_verifies_revokes_and_matches_no_shop(
    tmp_path: Path,
) -> None:
    treasury = Account.create()
    agent = Account.create()
    terms = MandateTerms(
        treasury=treasury.address,
        agent_wallet=agent.address,
        merchants=frozenset({ShopHost("lazada")}),
        per_purchase_cap=Cents(1500),
        budget=Cents(2000),
        expires_at=NOW + 3600,
        nonce="0x" + "ab" * 32,
    )
    signable = encode_typed_data(full_message=build_mandate_typed_data(terms))
    signature = "0x" + treasury.sign_message(signable).signature.hex()
    record = MandateRecord(
        terms=terms,
        state=MandateState(
            signature=signature,
            revoked_at=None,
            agent_private_key="0x" + agent.key.hex(),
            created_at=NOW,
        ),
    )
    save_new_mandate(tmp_path, record)

    loaded = load_latest_mandate(tmp_path, expected_treasury=treasury.address)
    assert loaded is not None
    assert loaded.terms.merchants == frozenset({ShopHost("lazada")})
    assert not loaded.terms.allows(ShopHost("lazada.sg"))
    assert not loaded.terms.allows(ShopHost("cart.lazada"))

    decision = authorize(
        loaded.terms,
        loaded.state,
        shop=ShopHost("lazada.sg"),
        total=Cents(800),
        balance=Cents(2000),
        now=NOW + 10,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "merchant_not_allowed"

    revoked = mark_mandate_revoked(tmp_path, agent.address, revoked_at=NOW + 20)
    assert revoked.state.revoked_at == NOW + 20
    reloaded = load_latest_mandate(tmp_path, expected_treasury=treasury.address)
    assert reloaded is not None
    assert reloaded.state.revoked_at == NOW + 20


@pytest.mark.parametrize(
    "bad_shop",
    [
        ShopHost("lazada"),
        ShopHost("www.lazada.sg"),
    ],
)
def test_create_mandate_rejects_unnormalized_or_invalid_shop_entries(
    tmp_path: Path,
    bad_shop: ShopHost,
) -> None:
    treasury = Account.create()
    with pytest.raises(ValueError):
        create_mandate(
            tmp_path,
            treasury_private_key=treasury.key.hex(),
            budget=Cents(2000),
            per_purchase_cap=Cents(1500),
            expires_at=NOW + 3600,
            merchants=frozenset({bad_shop}),
            now=NOW,
        )


def test_create_mandate_accepts_any_shop_and_defaults_to_lazada_sg(tmp_path: Path) -> None:
    treasury = Account.create()
    default_rec, _ = create_mandate(
        tmp_path / "default",
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1500),
        expires_at=NOW + 3600,
        now=NOW,
    )
    assert default_rec.terms.merchants == frozenset({ShopHost("lazada.sg")})

    create_mandate(
        tmp_path / "any",
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1500),
        expires_at=NOW + 3600,
        merchants=frozenset({ANY_SHOP}),
        now=NOW,
    )
    loaded = load_latest_mandate(tmp_path / "any", expected_treasury=treasury.address)
    assert loaded is not None
    assert loaded.terms.merchants == frozenset({ANY_SHOP})
    assert loaded.terms.allows(ShopHost("shopee.sg"))


def test_disposable_wallets_derive_deterministically_with_monotonic_indices(tmp_path: Path) -> None:
    treasury = Account.create()
    key = treasury.key.hex()

    first, _ = create_mandate(
        tmp_path,
        treasury_private_key=key,
        budget=Cents(1000),
        per_purchase_cap=Cents(1000),
        expires_at=NOW + 3600,
        now=NOW,
    )
    second, _ = create_mandate(
        tmp_path,
        treasury_private_key=key,
        budget=Cents(1000),
        per_purchase_cap=Cents(1000),
        expires_at=NOW + 7200,
        replace_existing=True,
        now=NOW + 1,
    )

    assert first.state.derivation_index == 0
    assert second.state.derivation_index == 1
    assert first.terms.agent_wallet == derive_agent_account(key, 0).address
    assert second.terms.agent_wallet == derive_agent_account(key, 1).address
    assert first.state.agent_private_key == "0x" + derive_agent_account(key, 0).key.hex()
    assert second.state.agent_private_key == "0x" + derive_agent_account(key, 1).key.hex()
    assert derive_agent_account(key, 0).address != derive_agent_account(Account.create().key.hex(), 0).address

    with pytest.raises(ValueError):
        derive_agent_account(key, -1)
