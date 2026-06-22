"""Behavioral tests for Shop checkout orchestration and MCP server startup guards."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import json
from pathlib import Path
import time
from typing import Any

from eth_account import Account
import pytest

from mandate_gateway.audit import AuditLog, AuditValid
from mandate_gateway.domain import (
    AddResult,
    Added,
    Cents,
    CheckoutOpened,
    CheckoutResult,
    MerchantId,
    Product,
    ProductRef,
    QuantityNotAllowed,
    StoreBadge,
)
from mandate_gateway.fuji import MockChain
from mandate_gateway.mandate import create_mandate
from mandate_gateway.merchants.lazada import LazadaMerchant
from mandate_gateway.server import create_server, validate_serve_environment
from mandate_gateway.shop import Shop
from mandate_gateway.straitsx import CardIssueUnknown, IssuedCard, MockCardIssuer

NOW = 1_700_000_000


class FakeBrowser:
    def __init__(self) -> None:
        self.shown_cards: list[str] = []
        self.closed = False

    async def page_for(self, merchant: MerchantId) -> object:
        return {"merchant": merchant}

    async def show_card(self, card_html: str) -> None:
        self.shown_cards.append(card_html)

    async def close(self) -> None:
        self.closed = True


class FakeChain:
    def __init__(
        self,
        *,
        balance: Cents = Cents(2000),
        used_nonces: set[str] | None = None,
    ) -> None:
        self.balance = balance
        self.used_nonces = used_nonces or set()

    def xsgd_balance(self, address: str) -> Cents:
        return self.balance

    def authorization_used(self, agent: str, nonce: str) -> bool:
        return nonce in self.used_nonces


class FakeMerchant:
    id = MerchantId.LAZADA

    def __init__(
        self,
        checkout_result: CheckoutResult,
        *,
        add_confirmed: bool = True,
        add_result: AddResult | None = None,
        search_results: list[Product] | None = None,
    ) -> None:
        self.checkout_result = checkout_result
        self.add_confirmed = add_confirmed
        self.add_result = add_result
        self.search_results = search_results or []
        self.expected_seen: list[list[tuple[ProductRef, int]]] = []

    async def search(
        self,
        page: Any,
        query: str,
        max_price: Cents | None = None,
    ) -> list[Product]:
        return list(self.search_results)

    async def add_to_cart(self, page: Any, ref: ProductRef, qty: int) -> AddResult:
        if self.add_result is not None:
            return self.add_result
        return Added(ref=ref, qty=qty, confirmed=self.add_confirmed)

    async def open_checkout(
        self,
        page: Any,
        expected: Sequence[tuple[ProductRef, int]],
    ) -> CheckoutResult:
        self.expected_seen.append(list(expected))
        return self.checkout_result


class CountingMockIssuer(MockCardIssuer):
    def __init__(self) -> None:
        super().__init__(clock=lambda: NOW)
        self.issued_cards: list[IssuedCard] = []

    async def issue_card(
        self,
        *,
        agent_private_key: str,
        card_amount: Cents,
        cardholder_name: str,
        on_signed: Any,
    ) -> IssuedCard:
        card = await super().issue_card(
            agent_private_key=agent_private_key,
            card_amount=card_amount,
            cardholder_name=cardholder_name,
            on_signed=on_signed,
        )
        self.issued_cards.append(card)
        return card


class UnknownOutcomeIssuer:
    async def issue_card(
        self,
        *,
        agent_private_key: str,
        card_amount: Cents,
        cardholder_name: str,
        on_signed: Any,
    ) -> IssuedCard:
        nonce = "0x" + "aa" * 32
        valid_before = NOW + 300
        on_signed(nonce, valid_before)
        raise CardIssueUnknown("network timeout", nonce=nonce, valid_before=valid_before)


def _setup_mandate(tmp_path: Path) -> tuple[str, str]:
    treasury = Account.create()
    record, _ = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1500),
        expires_at=NOW + 3600,
        now=NOW,
    )
    return treasury.address, record.terms.agent_wallet


def test_shop_checkout_approved_issues_one_card_shows_audits_and_hides_secrets(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    browser = FakeBrowser()
    chain = FakeChain(balance=Cents(2000))
    issuer = CountingMockIssuer()
    merchant = FakeMerchant(CheckoutOpened(total=Cents(1230)))
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=chain,
        issuer=issuer,
        merchants={MerchantId.LAZADA: merchant},
        clock=lambda: NOW,
    )

    ref = ProductRef(MerchantId.LAZADA, "301150804", "527232410")
    added = asyncio.run(shop.add_to_cart(ref, qty=2))
    assert added["status"] == "added"
    assert added["confirmed"] is True
    assert "note" not in added

    result = asyncio.run(shop.checkout(Cents(1500)))
    assert result["status"] == "ready_for_human_review"
    assert result["merchant"] == "lazada"
    assert result["total_sgd"] == "12.30"
    assert result["card_amount_sgd"] == "13.00"
    assert result["settlement_tx"] == "0x" + "0" * 64

    assert len(issuer.issued_cards) == 1
    issued = issuer.issued_cards[0]
    assert len(browser.shown_cards) == 1
    assert "DEMO MOCK CARD" in browser.shown_cards[0]

    serialized_result = json.dumps(result)
    assert "card_html" not in result
    assert "card_opaque_id" not in result
    assert issued.card_opaque_id not in serialized_result
    assert "DEMO MOCK CARD" not in serialized_result

    audit = AuditLog(tmp_path / "audit.jsonl")
    assert isinstance(audit.verify(), AuditValid)
    kinds = [entry.kind for entry in audit.read_entries()]
    assert kinds == [
        "added_to_cart",
        "checkout_approved",
        "payment_signed",
        "card_issued",
    ]
    card_entry = audit.read_entries()[-1]
    assert card_entry.data["card_opaque_id"] == issued.card_opaque_id
    assert "card_html" not in card_entry.data


def test_shop_checkout_denied_issues_nothing(tmp_path: Path) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    browser = FakeBrowser()
    chain = FakeChain(balance=Cents(2000))
    issuer = CountingMockIssuer()
    merchant = FakeMerchant(CheckoutOpened(total=Cents(1600)))
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=chain,
        issuer=issuer,
        merchants={MerchantId.LAZADA: merchant},
        clock=lambda: NOW,
    )

    result = asyncio.run(shop.checkout(Cents(1500)))
    assert result["status"] == "denied"
    assert result["code"] == "over_ceiling"
    assert issuer.issued_cards == []
    assert browser.shown_cards == []


def test_shop_checkout_blocks_on_unreconciled_payment_and_clears_after_expiry(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    browser = FakeBrowser()
    chain = FakeChain(balance=Cents(2000))
    merchant = FakeMerchant(CheckoutOpened(total=Cents(800)))

    current_time = NOW
    unknown_shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=chain,
        issuer=UnknownOutcomeIssuer(),
        merchants={MerchantId.LAZADA: merchant},
        clock=lambda: current_time,
    )
    first = asyncio.run(unknown_shop.checkout(Cents(1000)))
    assert first["status"] == "error"
    assert first["code"] == "payment_unknown"
    nonce = first["nonce"]

    retry_issuer = CountingMockIssuer()
    retry_shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=chain,
        issuer=retry_issuer,
        merchants={MerchantId.LAZADA: merchant},
        clock=lambda: current_time,
    )
    blocked_pending = asyncio.run(retry_shop.checkout(Cents(1000)))
    assert blocked_pending["status"] == "blocked"
    assert blocked_pending["reason"] == "unreconciled_payment_pending"
    assert retry_issuer.issued_cards == []

    chain.used_nonces.add(nonce)
    blocked_used = asyncio.run(retry_shop.checkout(Cents(1000)))
    assert blocked_used["status"] == "blocked"
    assert blocked_used["reason"] == "unreconciled_payment_used"
    assert retry_issuer.issued_cards == []

    chain.used_nonces.remove(nonce)
    current_time = NOW + 301
    recovered = asyncio.run(retry_shop.checkout(Cents(1000)))
    assert recovered["status"] == "ready_for_human_review"
    assert len(retry_issuer.issued_cards) == 1


def test_mock_mode_checkout_tracks_budget_and_denies_third_card(tmp_path: Path) -> None:
    treasury = Account.create()
    record, _ = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(1000),
        per_purchase_cap=Cents(1000),
        expires_at=NOW + 3600,
        now=NOW,
    )
    browser = FakeBrowser()
    chain = MockChain(tmp_path)
    issuer = CountingMockIssuer()
    merchant = FakeMerchant(CheckoutOpened(total=Cents(450)))
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury.address,
        browser=browser,
        chain=chain,
        issuer=issuer,
        merchants={MerchantId.LAZADA: merchant},
        mode="mock",
        clock=lambda: NOW,
    )

    assert chain.authorization_used(record.terms.agent_wallet, "0x" + "11" * 32) is False
    initial_status = shop.status()
    assert initial_status == {
        "status": "ok",
        "mode": "mock",
        "treasury": treasury.address,
        "mandate": {
            "status": "active",
            "agent_wallet": record.terms.agent_wallet,
            "merchants": ["lazada"],
            "budget_sgd": "10.00",
            "per_purchase_cap_sgd": "10.00",
            "expires_at": NOW + 3600,
            "revoked_at": None,
            "remaining_balance_sgd": "10.00",
        },
        "session_cart": {},
        "audit": {"valid": True, "entries": 0, "head_hash": "0" * 64},
    }

    first = asyncio.run(shop.checkout(Cents(600)))
    assert first["status"] == "ready_for_human_review"
    assert first["card_amount_sgd"] == "5.00"
    assert shop.status()["mandate"]["remaining_balance_sgd"] == "5.00"

    second = asyncio.run(shop.checkout(Cents(600)))
    assert second["status"] == "ready_for_human_review"
    assert second["card_amount_sgd"] == "5.00"
    assert shop.status()["mandate"]["remaining_balance_sgd"] == "0.00"

    third = asyncio.run(shop.checkout(Cents(600)))
    assert third["status"] == "denied"
    assert third["code"] == "insufficient_balance"
    assert len(issuer.issued_cards) == 2
    assert len(browser.shown_cards) == 2


def test_shop_search_returns_typed_product_fields(tmp_path: Path) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    product = Product(
        ref=ProductRef(MerchantId.LAZADA, "301150804", "527232410"),
        title="Yifon Roasted Chestnuts",
        price=Cents(167),
        seller="RedMart",
        rating=4.868,
        review_count=728,
        sold_count=52500,
        ships_from="Singapore",
        in_stock=True,
        original_price=Cents(200),
        discount_pct=17,
        brand="Yifon",
        store_badge=StoreBadge.REDMART,
        has_variants=False,
    )
    merchant = FakeMerchant(CheckoutOpened(total=Cents(500)), search_results=[product])
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=FakeBrowser(),
        chain=FakeChain(),
        issuer=CountingMockIssuer(),
        merchants={MerchantId.LAZADA: merchant},
        clock=lambda: NOW,
    )

    response = asyncio.run(shop.search("roasted chestnuts"))
    assert response["status"] == "ok"
    assert response["results"] == [
        {
            "product_ref": "lazada:301150804:527232410",
            "title": "Yifon Roasted Chestnuts",
            "price_sgd": "1.67",
            "price_cents": 167,
            "original_price_sgd": "2.00",
            "discount_pct": 17,
            "seller": "RedMart",
            "brand": "Yifon",
            "store_badge": "redmart",
            "rating": 4.87,
            "review_count": 728,
            "sold_count": 52500,
            "ships_from": "Singapore",
            "in_stock": True,
            "has_variants": False,
            "url": "https://www.lazada.sg/products/pdp-i301150804-s527232410.html",
        }
    ]


def test_shop_add_to_cart_reports_quantity_not_allowed_without_recording_cart_entry(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    ref = ProductRef(MerchantId.LAZADA, "301150804", "527232410")
    merchant = FakeMerchant(
        CheckoutOpened(total=Cents(500)),
        add_result=QuantityNotAllowed(ref=ref, requested=1, min_qty=2, max_qty=5),
    )
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=FakeBrowser(),
        chain=FakeChain(),
        issuer=CountingMockIssuer(),
        merchants={MerchantId.LAZADA: merchant},
        clock=lambda: NOW,
    )

    result = asyncio.run(shop.add_to_cart(ref, qty=1))
    assert result == {
        "status": "quantity_not_allowed",
        "merchant": "lazada",
        "product_ref": "lazada:301150804:527232410",
        "requested": 1,
        "min_qty": 2,
        "max_qty": 5,
    }
    assert shop.status()["session_cart"] == {}

    audit = AuditLog(tmp_path / "audit.jsonl")
    assert isinstance(audit.verify(), AuditValid)
    entries = audit.read_entries()
    assert len(entries) == 1
    assert entries[0].kind == "add_to_cart_rejected"
    assert entries[0].data["reason"] == "quantity_not_allowed"
    assert entries[0].data["min_qty"] == 2
    assert entries[0].data["max_qty"] == 5
    assert entries[0].data["requested"] == 1


def test_shop_add_to_cart_reports_unconfirmed_with_checkout_verification_note(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    merchant = FakeMerchant(CheckoutOpened(total=Cents(500)), add_confirmed=False)
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=FakeBrowser(),
        chain=FakeChain(),
        issuer=CountingMockIssuer(),
        merchants={MerchantId.LAZADA: merchant},
        clock=lambda: NOW,
    )

    ref = ProductRef(MerchantId.LAZADA, "301150804", "527232410")
    added = asyncio.run(shop.add_to_cart(ref, qty=1))
    assert added["status"] == "added"
    assert added["confirmed"] is False
    assert "checkout" in added["note"].lower()
    assert "cart" in added["note"].lower()


class AddOnlyLazada(LazadaMerchant):
    async def add_to_cart(self, page: Any, ref: ProductRef, qty: int) -> AddResult:
        return Added(ref=ref, qty=qty, confirmed=True)


def test_clear_cart_forgets_agent_added_items_so_checkout_reports_empty_cart(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=FakeBrowser(),
        chain=FakeChain(),
        issuer=issuer,
        merchants={MerchantId.LAZADA: AddOnlyLazada()},
        clock=lambda: NOW,
    )

    ref = ProductRef(MerchantId.LAZADA, "13819554517", "124824914897")
    asyncio.run(shop.add_to_cart(ref, qty=1))
    assert shop.status()["session_cart"] == {
        "lazada": [{"product_ref": "lazada:13819554517:124824914897", "qty": 1}]
    }

    cleared = shop.clear_cart()
    assert cleared["status"] == "cleared"
    assert shop.status()["session_cart"] == {}

    result = asyncio.run(shop.checkout(Cents(1000)))
    assert result["status"] == "blocked"
    assert result["reason"] == "empty_cart"
    assert issuer.issued_cards == []

    kinds = [entry.kind for entry in AuditLog(tmp_path / "audit.jsonl").read_entries()]
    assert kinds == ["added_to_cart", "cart_cleared", "checkout_blocked"]


def test_serve_environment_guard_and_mcp_tool_registration(tmp_path: Path) -> None:
    treasury = Account.create()
    with pytest.raises(RuntimeError, match="WALLET_PRIVATE_KEY"):
        validate_serve_environment(
            {
                "WALLET_PRIVATE_KEY": "0x" + "11" * 32,
                "MANDATE_GATEWAY_TREASURY": treasury.address,
            }
        )

    with pytest.raises(RuntimeError, match="MANDATE_GATEWAY_TREASURY"):
        validate_serve_environment({})

    with pytest.raises(ValueError, match="MANDATE_GATEWAY_MODE"):
        create_server(
            environ={"MANDATE_GATEWAY_TREASURY": treasury.address, "MANDATE_GATEWAY_MODE": "bogus"},
            state_dir=tmp_path,
            browser=FakeBrowser(),
        )

    create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(1000),
        per_purchase_cap=Cents(1000),
        expires_at=int(time.time()) + 3600,
    )

    mock_server = create_server(
        environ={"MANDATE_GATEWAY_TREASURY": treasury.address, "MANDATE_GATEWAY_MODE": "mock"},
        state_dir=tmp_path,
        browser=FakeBrowser(),
    )
    tools = asyncio.run(mock_server.list_tools())
    assert {tool.name for tool in tools} == {
        "search",
        "add_to_cart",
        "clear_cart",
        "checkout",
        "status",
    }

    mock_status_res = asyncio.run(mock_server.call_tool("status", {}))
    mock_status = mock_status_res.structured_content
    assert mock_status is not None
    assert mock_status["mode"] == "mock"
    assert mock_status["mandate"]["status"] == "active"
    assert mock_status["mandate"]["remaining_balance_sgd"] == "10.00"

    live_server = create_server(
        environ={"MANDATE_GATEWAY_TREASURY": treasury.address},
        state_dir=tmp_path,
        browser=FakeBrowser(),
        chain=FakeChain(balance=Cents(700)),
    )
    live_status_res = asyncio.run(live_server.call_tool("status", {}))
    live_status = live_status_res.structured_content
    assert live_status is not None
    assert live_status["mode"] == "live"
    assert live_status["mandate"]["remaining_balance_sgd"] == "7.00"
