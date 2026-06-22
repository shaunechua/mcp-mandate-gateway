"""Behavioral tests for spending policy and domain boundaries."""

from __future__ import annotations

import pytest

from mandate_gateway.domain import Cents, MerchantId, Product, ProductRef, sgd_to_cents
from mandate_gateway.mandate import MandateState, MandateTerms
from mandate_gateway.policy import Approved, Denied, authorize

TREASURY = "0x71D41559B55920603298e74Dd4777eaD1f0Ae03b"
AGENT = "0x99a2B2962a6AC463FBe04664027Fdb3F68bd4Cc8"
NOW = 1_700_000_000


def _make_terms(
    *,
    merchants: frozenset[MerchantId] = frozenset({MerchantId.LAZADA}),
    per_purchase_cap: Cents = Cents(2000),
    budget: Cents = Cents(3000),
    expires_at: int = NOW + 3600,
) -> MandateTerms:
    return MandateTerms(
        treasury=TREASURY,
        agent_wallet=AGENT,
        merchants=merchants,
        per_purchase_cap=per_purchase_cap,
        budget=budget,
        expires_at=expires_at,
        nonce="0x" + "11" * 32,
    )


def _make_state(*, revoked_at: int | None = None) -> MandateState:
    return MandateState(signature="0x" + "22" * 65, revoked_at=revoked_at, created_at=NOW - 10)


def test_authorize_approved_and_card_sizing() -> None:
    terms = _make_terms(per_purchase_cap=Cents(3000), budget=Cents(3000))
    state = _make_state()

    low = authorize(
        terms,
        state,
        merchant=MerchantId.LAZADA,
        total=Cents(167),
        confirm_under=Cents(500),
        balance=Cents(3000),
        now=NOW,
    )
    assert low == Approved(card_amount=Cents(500))

    mid = authorize(
        terms,
        state,
        merchant=MerchantId.LAZADA,
        total=Cents(1230),
        confirm_under=Cents(1500),
        balance=Cents(3000),
        now=NOW,
    )
    assert mid == Approved(card_amount=Cents(1300))

    over_max = authorize(
        terms,
        state,
        merchant=MerchantId.LAZADA,
        total=Cents(3001),
        confirm_under=Cents(3500),
        balance=Cents(5000),
        now=NOW,
    )
    assert isinstance(over_max, Denied)
    assert over_max.code == "over_card_limit"


def test_authorize_denies_invalid_amount() -> None:
    terms = _make_terms()
    state = _make_state()

    zero_total = authorize(
        terms,
        state,
        merchant=MerchantId.LAZADA,
        total=Cents(0),
        confirm_under=Cents(1000),
        balance=Cents(3000),
        now=NOW,
    )
    assert isinstance(zero_total, Denied)
    assert zero_total.code == "invalid_amount"

    non_positive_ceiling = authorize(
        terms,
        state,
        merchant=MerchantId.LAZADA,
        total=Cents(500),
        confirm_under=Cents(0),
        balance=Cents(3000),
        now=NOW,
    )
    assert isinstance(non_positive_ceiling, Denied)
    assert non_positive_ceiling.code == "invalid_amount"


def test_authorize_denies_revoked() -> None:
    decision = authorize(
        _make_terms(),
        _make_state(revoked_at=NOW - 1),
        merchant=MerchantId.LAZADA,
        total=Cents(800),
        confirm_under=Cents(1000),
        balance=Cents(3000),
        now=NOW,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "revoked"


def test_authorize_denies_expired() -> None:
    decision = authorize(
        _make_terms(expires_at=NOW),
        _make_state(),
        merchant=MerchantId.LAZADA,
        total=Cents(800),
        confirm_under=Cents(1000),
        balance=Cents(3000),
        now=NOW,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "expired"


def test_authorize_denies_merchant_not_allowed() -> None:
    decision = authorize(
        _make_terms(merchants=frozenset()),
        _make_state(),
        merchant=MerchantId.LAZADA,
        total=Cents(800),
        confirm_under=Cents(1000),
        balance=Cents(3000),
        now=NOW,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "merchant_not_allowed"


def test_authorize_denies_over_ceiling_at_exact_boundary() -> None:
    decision = authorize(
        _make_terms(),
        _make_state(),
        merchant=MerchantId.LAZADA,
        total=Cents(1000),
        confirm_under=Cents(1000),
        balance=Cents(3000),
        now=NOW,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "over_ceiling"


def test_authorize_denies_card_over_ceiling_for_small_total_with_low_ceiling() -> None:
    decision = authorize(
        _make_terms(),
        _make_state(),
        merchant=MerchantId.LAZADA,
        total=Cents(167),
        confirm_under=Cents(300),
        balance=Cents(3000),
        now=NOW,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "card_over_ceiling"
    assert "$5" in decision.message
    assert "5.00" in decision.message


def test_authorize_denies_over_per_purchase_cap() -> None:
    decision = authorize(
        _make_terms(per_purchase_cap=Cents(1000), budget=Cents(3000)),
        _make_state(),
        merchant=MerchantId.LAZADA,
        total=Cents(1050),
        confirm_under=Cents(1500),
        balance=Cents(3000),
        now=NOW,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "over_per_purchase_cap"


def test_authorize_denies_insufficient_balance() -> None:
    decision = authorize(
        _make_terms(per_purchase_cap=Cents(2000), budget=Cents(3000)),
        _make_state(),
        merchant=MerchantId.LAZADA,
        total=Cents(1230),
        confirm_under=Cents(1500),
        balance=Cents(1200),
        now=NOW,
    )
    assert isinstance(decision, Denied)
    assert decision.code == "insufficient_balance"


def test_product_ref_roundtrip_and_strict_decode() -> None:
    ref = ProductRef(merchant=MerchantId.LAZADA, item_id="301150804", variant_id="527232410")
    assert ref.encode() == "lazada:301150804:527232410"
    assert ProductRef.decode("lazada:301150804:527232410") == ref
    assert ProductRef.decode("lazada:301150804") == ProductRef(MerchantId.LAZADA, "301150804")

    for bad in ("amazon:123", "lazada:abc", "lazada:123:456:789", "lazada:123\n", ""):
        with pytest.raises(ValueError):
            ProductRef.decode(bad)


def test_product_sanitizes_text_and_derives_url_from_ref() -> None:
    ref = ProductRef(MerchantId.LAZADA, "301150804", "527232410")
    raw_title = "  Roasted\u200b\x00\n\tChestnuts   " + ("x" * 200)
    product = Product(
        ref=ref,
        title=raw_title,
        price=sgd_to_cents("1.67"),
        seller="Good\u200d\x1b  Seller",
    )
    assert len(product.title) == 160
    assert product.title.startswith("Roasted Chestnuts ")
    assert "\u200b" not in product.title
    assert "\x00" not in product.title
    assert product.seller == "Good Seller"
    assert product.url == "https://www.lazada.sg/products/pdp-i301150804-s527232410.html"

    cut_at_space = Product(ref=ref, title="x" * 159 + " tail", price=Cents(100), seller="s")
    assert cut_at_space.title == "x" * 159
