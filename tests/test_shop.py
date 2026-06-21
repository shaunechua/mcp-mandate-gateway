"""Behavioral tests for Shop checkout orchestration and MCP server startup guards."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import json
from pathlib import Path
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
)
from mandate_gateway.mandate import create_mandate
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

    def __init__(self, checkout_result: CheckoutResult) -> None:
        self.checkout_result = checkout_result
        self.expected_seen: list[list[tuple[ProductRef, int]]] = []

    async def search(
        self,
        page: Any,
        query: str,
        max_price: Cents | None = None,
    ) -> list[Product]:
        return []

    async def add_to_cart(self, page: Any, ref: ProductRef, qty: int) -> AddResult:
        return Added(ref=ref, qty=qty)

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

    result = asyncio.run(shop.checkout(Cents(1500)))
    assert result["status"] == "ready_for_human_review"
    assert result["merchant"] == "lazada"
    assert result["total_sgd"] == "12.30"
    assert result["card_amount_sgd"] == "13.00"
    assert result["settlement_tx"] == "0x" + "0" * 64

    assert len(issuer.issued_cards) == 1
    issued = issuer.issued_cards[0]
    assert len(browser.shown_cards) == 1
    assert "DEMO MOCK CARD, NOT ISSUED BY STRAITSX" in browser.shown_cards[0]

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


def test_serve_environment_guard_and_mcp_tool_registration(tmp_path: Path) -> None:
    treasury = Account.create().address
    with pytest.raises(RuntimeError, match="WALLET_PRIVATE_KEY"):
        validate_serve_environment(
            {
                "WALLET_PRIVATE_KEY": "0x" + "11" * 32,
                "MANDATE_GATEWAY_TREASURY": treasury,
            }
        )

    with pytest.raises(RuntimeError, match="MANDATE_GATEWAY_TREASURY"):
        validate_serve_environment({})

    server = create_server(
        environ={"MANDATE_GATEWAY_TREASURY": treasury, "MANDATE_GATEWAY_ISSUER": "mock"},
        state_dir=tmp_path,
        browser=FakeBrowser(),
        chain=FakeChain(),
    )
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == {"search", "add_to_cart", "checkout", "status"}
