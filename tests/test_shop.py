"""Behavioral tests for Shop orchestration and MCP server startup guards."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from eth_account import Account

from mandate_gateway.audit import AuditLog, AuditValid
from mandate_gateway.confirm_page import render_confirm_page
from mandate_gateway.domain import (
    Added,
    AddResult,
    Cents,
    MerchantId,
    Product,
    ProductDetails,
    ProductRef,
    QuantityNotAllowed,
    ShopHost,
)
from mandate_gateway.fuji import MockChain
from mandate_gateway.mandate import create_mandate, mark_mandate_revoked
from mandate_gateway.server import create_server, validate_serve_environment
from mandate_gateway.shop import Shop
from mandate_gateway.straitsx import CardIssueUnknown, IssuedCard, MockCardIssuer

NOW = 1_700_000_000


class FakeBrowser:
    def __init__(
        self,
        ask_handler: Callable[[str, float], Awaitable[str | None]] | None = None,
    ) -> None:
        self.shown_cards: list[str] = []
        self.confirm_pages: list[str] = []
        self.closed = False
        self._ask_handler = ask_handler

    async def page_for(self, merchant: MerchantId) -> object:
        return {"merchant": merchant}

    async def ask_amount(self, html: str, *, timeout_s: float) -> str | None:
        self.confirm_pages.append(html)
        if self._ask_handler is None:
            return None
        return await self._ask_handler(html, timeout_s)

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
        *,
        add_confirmed: bool = True,
        add_result: AddResult | None = None,
        search_results: list[Product] | None = None,
    ) -> None:
        self.add_confirmed = add_confirmed
        self.add_result = add_result
        self.search_results = search_results or []

    async def search(
        self,
        page: Any,
        query: str,
        max_price: Cents | None = None,
    ) -> list[Product]:
        return list(self.search_results)

    async def details(self, page: Any, ref: ProductRef) -> ProductDetails:
        return ProductDetails(ref=ref, shipping=(), min_qty=None, max_qty=None)

    async def add_to_cart(self, page: Any, ref: ProductRef, qty: int) -> AddResult:
        if self.add_result is not None:
            return self.add_result
        return Added(ref=ref, qty=qty, confirmed=self.add_confirmed)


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


def _setup_mandate(
    tmp_path: Path,
    *,
    merchants: frozenset[ShopHost] = frozenset({ShopHost("lazada.sg")}),
    expires_at: int = NOW + 3600,
) -> tuple[str, str]:
    treasury = Account.create()
    record, _ = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1500),
        expires_at=expires_at,
        merchants=merchants,
        now=NOW,
    )
    return treasury.address, record.terms.agent_wallet


def test_request_card_blocks_on_unreconciled_payment_and_clears_after_expiry(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)

    async def approve(_html: str, _timeout: float) -> str:
        return "8.00"

    browser = FakeBrowser(approve)
    chain = FakeChain(balance=Cents(2000))

    current_time = NOW
    unknown_shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=chain,
        issuer=UnknownOutcomeIssuer(),
        clock=lambda: current_time,
    )
    first = asyncio.run(unknown_shop.request_card(ShopHost("lazada.sg"), Cents(800)))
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
        clock=lambda: current_time,
    )
    blocked_pending = asyncio.run(retry_shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert blocked_pending["status"] == "blocked"
    assert blocked_pending["reason"] == "unreconciled_payment_pending"
    assert retry_issuer.issued_cards == []

    chain.used_nonces.add(nonce)
    blocked_used = asyncio.run(retry_shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert blocked_used["status"] == "blocked"
    assert blocked_used["reason"] == "unreconciled_payment_used"
    assert retry_issuer.issued_cards == []

    chain.used_nonces.remove(nonce)
    current_time = NOW + 301
    recovered = asyncio.run(retry_shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert recovered["status"] == "ready_for_human_review"
    assert len(retry_issuer.issued_cards) == 1


def test_mock_mode_request_card_tracks_budget_and_denies_third_card(tmp_path: Path) -> None:
    treasury = Account.create()
    record, _ = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(1000),
        per_purchase_cap=Cents(1000),
        expires_at=NOW + 3600,
        now=NOW,
    )

    async def approve(_html: str, _timeout: float) -> str:
        return "4.50"

    browser = FakeBrowser(approve)
    chain = MockChain(tmp_path)
    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury.address,
        browser=browser,
        chain=chain,
        issuer=issuer,
        mode="mock",
        clock=lambda: NOW,
    )

    assert chain.authorization_used(record.terms.agent_wallet, "0x" + "11" * 32) is False
    initial_status = shop.status()
    assert initial_status["mode"] == "mock"
    assert initial_status["mandate"]["remaining_balance_sgd"] == "10.00"

    first = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(450)))
    assert first["status"] == "ready_for_human_review"
    assert first["card_amount_sgd"] == "5.00"
    assert shop.status()["mandate"]["remaining_balance_sgd"] == "5.00"

    second = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(450)))
    assert second["status"] == "ready_for_human_review"
    assert second["card_amount_sgd"] == "5.00"
    assert shop.status()["mandate"]["remaining_balance_sgd"] == "0.00"

    third = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(450)))
    assert third["status"] == "denied"
    assert third["code"] == "insufficient_balance"
    assert len(issuer.issued_cards) == 2
    assert len(browser.shown_cards) == 2


def test_shop_add_to_cart_reports_quantity_not_allowed(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    ref = ProductRef(MerchantId.LAZADA, "301150804", "527232410")
    merchant = FakeMerchant(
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

    audit = AuditLog.in_state_dir(tmp_path)
    assert isinstance(audit.verify(), AuditValid)
    entries = audit.read_entries()
    assert [e.kind for e in entries] == ["mandate_created", "add_to_cart_rejected"]
    rejected = entries[-1]
    assert rejected.data["reason"] == "quantity_not_allowed"
    assert rejected.data["min_qty"] == 2
    assert rejected.data["max_qty"] == 5
    assert rejected.data["requested"] == 1


@pytest.mark.parametrize(
    ("cart_qty", "unmet_min_qty", "status", "has_note"),
    [(1, 3, "below_minimum", True), (3, None, "added", True), (1, None, "added", False)],
)
def test_shop_add_to_cart_flags_unmet_minimum_and_leftover_quantity(
    tmp_path: Path, cart_qty: int, unmet_min_qty: int | None, status: str, has_note: bool
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    ref = ProductRef(MerchantId.LAZADA, "2940064947", "20221700430")
    added = Added(ref=ref, qty=1, confirmed=True, cart_qty=cart_qty, unmet_min_qty=unmet_min_qty)
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=FakeBrowser(),
        chain=FakeChain(),
        issuer=CountingMockIssuer(),
        merchants={MerchantId.LAZADA: FakeMerchant(add_result=added)},
        clock=lambda: NOW,
    )

    result = asyncio.run(shop.add_to_cart(ref, qty=1))

    assert result["status"] == status
    assert result["cart_qty"] == cart_qty
    assert result.get("min_qty") == unmet_min_qty
    assert ("note" in result) is has_note


def test_parallel_calls_take_turns_on_the_shared_merchant_tab(tmp_path: Path) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)
    ref = ProductRef(MerchantId.LAZADA, "2940064947", "20221700430")
    events: list[str] = []

    async def use_tab(name: str) -> None:
        events.append(f"{name} start")
        await asyncio.sleep(0)
        events.append(f"{name} end")

    class SharedTabMerchant(FakeMerchant):
        async def search(self, page: Any, query: str, max_price: Cents | None = None) -> list[Product]:
            await use_tab("search")
            return []

        async def details(self, page: Any, ref: ProductRef) -> ProductDetails:
            await use_tab("details")
            return ProductDetails(ref=ref, shipping=(), min_qty=None, max_qty=None)

        async def add_to_cart(self, page: Any, ref: ProductRef, qty: int) -> AddResult:
            await use_tab("add")
            return await super().add_to_cart(page, ref, qty)

    merchant = SharedTabMerchant()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=FakeBrowser(),
        chain=FakeChain(),
        issuer=CountingMockIssuer(),
        merchants={MerchantId.LAZADA: merchant},
        clock=lambda: NOW,
    )

    async def run() -> None:
        await asyncio.gather(
            shop.search("nuts"),
            shop.product_details(ref),
            shop.product_details(ref),
            shop.add_to_cart(ref),
        )

    asyncio.run(run())

    names = ["search", "details", "details", "add"]
    assert events == [f"{name} {edge}" for name in names for edge in ("start", "end")]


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

    async def _approve(_html: str, _timeout: float) -> str:
        return "7.25"

    default_server = create_server(
        environ={"MANDATE_GATEWAY_TREASURY": treasury.address},
        state_dir=tmp_path,
        browser=FakeBrowser(_approve),
    )
    tools = asyncio.run(default_server.list_tools())
    assert {tool.name for tool in tools} == {
        "search",
        "product_details",
        "add_to_cart",
        "request_card",
        "poll_card_request",
        "cancel_card_request",
        "status",
    }

    mock_status_res = asyncio.run(default_server.call_tool("status", {}))
    mock_status = mock_status_res.structured_content
    assert mock_status is not None
    assert mock_status["mode"] == "mock"
    assert mock_status["mandate"]["status"] == "active"
    assert mock_status["mandate"]["remaining_balance_sgd"] == "10.00"

    card_res = asyncio.run(
        default_server.call_tool("request_card", {"shop": "https://www.lazada.sg/cart", "amount_sgd": 7.0})
    )
    card_data = card_res.structured_content
    assert card_data is not None
    assert card_data["status"] == "ready_for_human_review"
    assert card_data["shop"] == "lazada.sg"
    assert card_data["total_sgd"] == "7.25"
    assert card_data["card_amount_sgd"] == "8.00"

    live_server = create_server(
        environ={"MANDATE_GATEWAY_TREASURY": treasury.address, "MANDATE_GATEWAY_MODE": "live"},
        state_dir=tmp_path,
        browser=FakeBrowser(),
        chain=FakeChain(balance=Cents(700)),
    )
    live_status_res = asyncio.run(live_server.call_tool("status", {}))
    live_status = live_status_res.structured_content
    assert live_status is not None
    assert live_status["mode"] == "live"
    assert live_status["mandate"]["remaining_balance_sgd"] == "7.00"


def test_render_confirm_page_escapes_values_and_sets_bounds_and_links() -> None:
    lazada_html = render_confirm_page(
        shop=ShopHost("lazada.sg"),
        requested=Cents(800),
        per_purchase_cap=Cents(1500),
        balance=Cents(2000),
    )
    assert "lazada.sg" in lazada_html
    assert 'href="https://cart.lazada.sg/cart"' in lazada_html
    assert 'target="_blank"' in lazada_html
    assert 'rel="noopener"' in lazada_html
    assert 'step="0.01"' in lazada_html
    assert 'min="0.01"' in lazada_html
    assert 'max="15.00"' in lazada_html
    assert 'value="8.00"' in lazada_html
    assert "S$5.00" in lazada_html
    assert "window.gatewayAnswer" in lazada_html

    other_html = render_confirm_page(
        shop=ShopHost("shopee.sg"),
        requested=Cents(600),
        per_purchase_cap=Cents(1500),
        balance=Cents(1000),
    )
    assert 'href="https://shopee.sg/"' in other_html
    assert 'max="10.00"' in other_html

    escaped_html = render_confirm_page(
        shop=ShopHost('<script>alert("x")</script>'),
        requested=Cents(500),
        per_purchase_cap=Cents(1500),
        balance=Cents(2000),
    )
    assert '<script>alert("x")</script>' not in escaped_html
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in escaped_html


def test_request_card_approved_with_corrected_amount_issues_sized_card_and_hides_secrets(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)

    async def confirm_higher(_html: str, _timeout: float) -> str:
        return "12.30"

    browser = FakeBrowser(confirm_higher)
    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=FakeChain(balance=Cents(2000)),
        issuer=issuer,
        clock=lambda: NOW,
    )

    result = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert result["status"] == "ready_for_human_review"
    assert result["shop"] == "lazada.sg"
    assert result["total_sgd"] == "12.30"
    assert result["card_amount_sgd"] == "13.00"
    assert result["settlement_tx"] == "0x" + "0" * 64

    assert len(browser.confirm_pages) == 1
    assert len(issuer.issued_cards) == 1
    assert len(browser.shown_cards) == 1

    issued = issuer.issued_cards[0]
    serialized = json.dumps(result)
    assert "card_html" not in result
    assert "card_opaque_id" not in result
    assert issued.card_opaque_id not in serialized
    assert "DEMO MOCK CARD" not in serialized

    audit = AuditLog.in_state_dir(tmp_path)
    assert isinstance(audit.verify(), AuditValid)
    entries = audit.read_entries()
    assert [e.kind for e in entries] == [
        "mandate_created",
        "card_requested",
        "card_request_confirmed",
        "payment_signed",
        "card_issued",
    ]
    assert entries[2].data["requested_cents"] == 800
    assert entries[2].data["confirmed_cents"] == 1230
    assert entries[3].data["merchant"] == "lazada.sg"
    assert entries[4].data["merchant"] == "lazada.sg"
    assert entries[4].data["card_amount_cents"] == 1300
    assert entries[4].data["total_cents"] == 1230


def test_request_card_decline_and_expiry_issue_nothing(tmp_path: Path) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)

    async def decline(_html: str, _timeout: float) -> None:
        return None

    decline_issuer = CountingMockIssuer()
    decline_browser = FakeBrowser(decline)
    decline_shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=decline_browser,
        chain=FakeChain(balance=Cents(2000)),
        issuer=decline_issuer,
        clock=lambda: NOW,
    )

    declined = asyncio.run(decline_shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert declined["status"] == "declined"
    assert declined["shop"] == "lazada.sg"
    assert decline_issuer.issued_cards == []
    assert decline_browser.shown_cards == []

    async def expire(_html: str, _timeout: float) -> str | None:
        raise TimeoutError("timed out")

    expire_issuer = CountingMockIssuer()
    expire_browser = FakeBrowser(expire)
    expire_shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=expire_browser,
        chain=FakeChain(balance=Cents(2000)),
        issuer=expire_issuer,
        clock=lambda: NOW,
    )

    expired = asyncio.run(expire_shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert expired["status"] == "expired"
    assert expired["shop"] == "lazada.sg"
    assert expire_issuer.issued_cards == []
    assert expire_browser.shown_cards == []

    kinds = [entry.kind for entry in AuditLog.in_state_dir(tmp_path).read_entries()]
    assert kinds == [
        "mandate_created",
        "card_requested",
        "card_request_declined",
        "card_requested",
        "card_request_expired",
    ]


def test_request_card_shop_not_allowed_never_asks_human(tmp_path: Path) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)

    async def should_not_run(_html: str, _timeout: float) -> str:
        raise AssertionError("ask_amount should not be called for a disallowed shop")

    browser = FakeBrowser(should_not_run)
    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=FakeChain(balance=Cents(2000)),
        issuer=issuer,
        clock=lambda: NOW,
    )

    result = asyncio.run(shop.request_card(ShopHost("shopee.sg"), Cents(800)))
    assert result["status"] == "denied"
    assert result["code"] == "merchant_not_allowed"
    assert result["shop"] == "shopee.sg"
    assert browser.confirm_pages == []
    assert issuer.issued_cards == []
    kinds = [entry.kind for entry in AuditLog.in_state_dir(tmp_path).read_entries()]
    assert kinds == ["mandate_created", "card_request_denied"]


def test_request_card_denies_confirmed_amount_over_cap_and_unparseable_amount(
    tmp_path: Path,
) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)

    async def over_cap(_html: str, _timeout: float) -> str:
        return "16.00"

    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=FakeBrowser(over_cap),
        chain=FakeChain(balance=Cents(2000)),
        issuer=issuer,
        clock=lambda: NOW,
    )
    denied = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert denied["status"] == "denied"
    assert denied["code"] == "over_per_purchase_cap"
    assert denied["shop"] == "lazada.sg"
    assert issuer.issued_cards == []

    async def bogus(_html: str, _timeout: float) -> str:
        return "twelve dollars"

    bogus_shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=FakeBrowser(bogus),
        chain=FakeChain(balance=Cents(2000)),
        issuer=issuer,
        clock=lambda: NOW,
    )
    invalid = asyncio.run(bogus_shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert invalid["status"] == "denied"
    assert invalid["code"] == "invalid_amount"
    assert invalid["shop"] == "lazada.sg"
    assert issuer.issued_cards == []


def test_request_card_denies_when_mandate_revoked_while_human_deciding(tmp_path: Path) -> None:
    treasury_addr, agent_wallet = _setup_mandate(tmp_path)

    async def revoke_then_approve(_html: str, _timeout: float) -> str:
        mark_mandate_revoked(tmp_path, agent_wallet, revoked_at=NOW + 10)
        return "8.00"

    browser = FakeBrowser(revoke_then_approve)
    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=FakeChain(balance=Cents(2000)),
        issuer=issuer,
        clock=lambda: NOW + 15,
    )

    result = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert result["status"] == "denied"
    assert result["code"] == "revoked"
    assert result["shop"] == "lazada.sg"
    assert issuer.issued_cards == []
    assert browser.shown_cards == []


def test_request_card_slow_human_conflicts_without_background_minting_and_polls_by_id(
    tmp_path: Path,
) -> None:
    async def run() -> None:
        treasury_addr, _ = _setup_mandate(tmp_path)
        release = asyncio.Event()

        async def slow_human(_html: str, _timeout: float) -> str:
            await release.wait()
            return "9.25"

        browser = FakeBrowser(slow_human)
        issuer = CountingMockIssuer()
        shop = Shop(
            state_dir=tmp_path,
            treasury_address=treasury_addr,
            browser=browser,
            chain=FakeChain(balance=Cents(2000)),
            issuer=issuer,
            clock=lambda: NOW,
            confirm_poll_s=0.05,
        )

        first = await shop.request_card(ShopHost("lazada.sg"), Cents(800))
        assert first["status"] == "awaiting_confirmation"
        request_id = first["request_id"]
        assert request_id.startswith("req_")
        assert first["shop"] == "lazada.sg"
        assert first["amount_sgd"] == "8.00"
        assert len(browser.confirm_pages) == 1
        assert issuer.issued_cards == []

        conflict = await shop.request_card(ShopHost("shopee.sg"), Cents(600))
        assert conflict["status"] == "conflict"
        assert conflict["request_id"] == request_id
        assert conflict["shop"] == "lazada.sg"
        assert len(browser.confirm_pages) == 1

        wrong_id = await shop.poll_card_request("req_wrong")
        assert wrong_id["status"] == "error"
        assert wrong_id["code"] == "unknown_request_id"

        # Human approves while no tool call is awaiting: no card is minted in the background.
        release.set()
        await asyncio.sleep(0)
        assert issuer.issued_cards == []

        second = await shop.poll_card_request(request_id)
        assert second["status"] == "ready_for_human_review"
        assert second["request_id"] == request_id
        assert second["shop"] == "lazada.sg"
        assert second["total_sgd"] == "9.25"
        assert second["card_amount_sgd"] == "10.00"
        assert len(browser.confirm_pages) == 1
        assert len(issuer.issued_cards) == 1
        assert len(browser.shown_cards) == 1

        already_done = await shop.poll_card_request(request_id)
        assert already_done["status"] == "error"
        assert already_done["code"] == "unknown_request_id"

    asyncio.run(run())


def test_cancel_card_request_cancels_confirm_tab_and_unblocks_new_requests(tmp_path: Path) -> None:
    async def run() -> None:
        treasury_addr, _ = _setup_mandate(tmp_path)
        cancelled = False

        async def blocking_confirm(_html: str, _timeout: float) -> str:
            nonlocal cancelled
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled = True
                raise
            return "8.00"

        browser = FakeBrowser(blocking_confirm)
        issuer = CountingMockIssuer()
        shop = Shop(
            state_dir=tmp_path,
            treasury_address=treasury_addr,
            browser=browser,
            chain=FakeChain(balance=Cents(2000)),
            issuer=issuer,
            clock=lambda: NOW,
            confirm_poll_s=0.02,
        )

        first = await shop.request_card(ShopHost("lazada.sg"), Cents(800))
        assert first["status"] == "awaiting_confirmation"
        request_id = first["request_id"]

        wrong = await shop.cancel_card_request("req_other")
        assert wrong["status"] == "error"
        assert wrong["code"] == "unknown_request_id"

        result = await shop.cancel_card_request(request_id)
        assert result["status"] == "cancelled"
        assert result["request_id"] == request_id
        assert cancelled is True
        assert issuer.issued_cards == []

        # New request succeeds after cancellation.
        second = await shop.request_card(ShopHost("lazada.sg"), Cents(700))
        assert second["status"] == "awaiting_confirmation"
        assert second["request_id"] != request_id
        await shop.close()

    asyncio.run(run())


def test_abandoned_approval_expires_without_minting_when_never_polled(tmp_path: Path) -> None:
    async def run() -> None:
        treasury_addr, _ = _setup_mandate(tmp_path)
        current_time = NOW
        release = asyncio.Event()

        async def approve_later(_html: str, _timeout: float) -> str:
            await release.wait()
            return "8.00"

        browser = FakeBrowser(approve_later)
        issuer = CountingMockIssuer()
        shop = Shop(
            state_dir=tmp_path,
            treasury_address=treasury_addr,
            browser=browser,
            chain=FakeChain(balance=Cents(2000)),
            issuer=issuer,
            clock=lambda: current_time,
            confirm_poll_s=0.02,
        )

        first = await shop.request_card(ShopHost("lazada.sg"), Cents(800))
        assert first["status"] == "awaiting_confirmation"
        request_id = first["request_id"]

        release.set()
        await asyncio.sleep(0)
        assert issuer.issued_cards == []

        # Advance past confirmation expiry before anyone polls.
        current_time = NOW + 601
        expired = await shop.poll_card_request(request_id)
        assert expired["status"] == "expired"
        assert expired["request_id"] == request_id
        assert issuer.issued_cards == []

    asyncio.run(run())


def test_request_card_denies_when_mandate_expires_while_human_deciding(tmp_path: Path) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path, expires_at=NOW + 60)
    current_time = NOW

    async def slow_approve(_html: str, _timeout: float) -> str:
        nonlocal current_time
        current_time = NOW + 65
        return "8.00"

    browser = FakeBrowser(slow_approve)
    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=browser,
        chain=FakeChain(balance=Cents(2000)),
        issuer=issuer,
        clock=lambda: current_time,
    )

    result = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert result["status"] == "denied"
    assert result["code"] == "expired"
    assert result["total_sgd"] == "8.00"
    assert issuer.issued_cards == []
    assert browser.shown_cards == []


def test_request_card_denies_when_mandate_replaced_while_human_deciding(tmp_path: Path) -> None:
    treasury = Account.create()
    first_record, _ = create_mandate(
        tmp_path,
        treasury_private_key=treasury.key.hex(),
        budget=Cents(2000),
        per_purchase_cap=Cents(1500),
        expires_at=NOW + 3600,
        now=NOW,
    )

    async def replace_then_approve(_html: str, _timeout: float) -> str:
        create_mandate(
            tmp_path,
            treasury_private_key=treasury.key.hex(),
            budget=Cents(2000),
            per_purchase_cap=Cents(1500),
            expires_at=NOW + 7200,
            replace_existing=True,
            now=NOW + 10,
        )
        return "8.00"

    browser = FakeBrowser(replace_then_approve)
    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury.address,
        browser=browser,
        chain=FakeChain(balance=Cents(2000)),
        issuer=issuer,
        clock=lambda: NOW + 15,
    )

    result = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert result["status"] == "denied"
    assert result["code"] == "mandate_changed"
    assert result["shop"] == "lazada.sg"
    assert issuer.issued_cards == []
    assert browser.shown_cards == []
    entries = AuditLog.in_state_dir(tmp_path).read_entries()
    assert [entry.kind for entry in entries] == [
        "mandate_created",
        "card_requested",
        "mandate_revoked",
        "mandate_created",
        "card_request_denied",
    ]
    assert entries[-1].data["agent_wallet"] == first_record.terms.agent_wallet
    assert entries[-1].data["code"] == "mandate_changed"


def test_request_card_saves_fallback_card_html_when_browser_display_fails(tmp_path: Path) -> None:
    treasury_addr, _ = _setup_mandate(tmp_path)

    async def approve(_html: str, _timeout: float) -> str:
        return "8.00"

    class CrashingDisplayBrowser(FakeBrowser):
        async def show_card(self, card_html: str) -> None:
            raise RuntimeError("browser crashed")

    issuer = CountingMockIssuer()
    shop = Shop(
        state_dir=tmp_path,
        treasury_address=treasury_addr,
        browser=CrashingDisplayBrowser(approve),
        chain=FakeChain(balance=Cents(2000)),
        issuer=issuer,
        clock=lambda: NOW,
    )

    result = asyncio.run(shop.request_card(ShopHost("lazada.sg"), Cents(800)))
    assert result["status"] == "card_issued_display_failed"
    assert result["shop"] == "lazada.sg"
    assert result["card_amount_sgd"] == "8.00"
    assert len(issuer.issued_cards) == 1

    # Card secrets stay out of the MCP tool response and out of the audit log.
    serialized = json.dumps(result)
    assert issuer.issued_cards[0].card_opaque_id not in serialized
    assert "DEMO MOCK CARD" not in serialized

    saved_files = list((tmp_path / "cards").glob("card-*.html"))
    assert len(saved_files) == 1
    assert "DEMO MOCK CARD" in saved_files[0].read_text(encoding="utf-8")

    audit = AuditLog.in_state_dir(tmp_path)
    assert isinstance(audit.verify(), AuditValid)
    assert [e.kind for e in audit.read_entries()] == [
        "mandate_created",
        "card_requested",
        "card_request_confirmed",
        "payment_signed",
        "card_issued",
        "card_display_failed",
    ]
