"""Behavioral tests for Lazada SG search payload and checkout total parsing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from typing import Any

import pytest

from mandate_gateway.domain import Added, Cents, MerchantId, ProductRef
from mandate_gateway.merchants import _interact
from mandate_gateway.merchants.lazada import (
    LazadaHumanActionError,
    LazadaMerchant,
    parse_checkout_total_candidates,
    parse_search,
)


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_interact, "PACE", 0.0)

RECORDED_SEARCH_FIXTURE = {
    "mods": {
        "listItems": [
            {
                "name": "Organic Roasted Chestnuts\u200b 100g  Pack\nFresh",
                "price": "1.67",
                "priceShow": "$1.67",
                "itemId": "301150804",
                "skuId": "527232410",
                "itemUrl": "//www.lazada.sg/products/untrusted-injected-url.html",
                "sellerName": "  SG Snack\x00 Mart ",
            },
            {
                "name": "Premium Gift Box Chestnuts 1kg",
                "price": "24.50",
                "priceShow": "$24.50",
                "itemId": "99887766",
                "skuId": "",
                "itemUrl": "//www.lazada.sg/products/gift-box-i99887766.html",
                "sellerName": "Luxury Grocer",
            },
            {
                "name": "Fallback PriceShow Chestnuts 200g",
                "price": "",
                "priceShow": "S$4.90",
                "itemId": "11223344",
                "sellerName": "Nut House",
            },
            {
                "name": "Malformed Item Missing Digits",
                "price": "3.00",
                "itemId": "not-digits",
                "sellerName": "Bad Row",
            },
            {
                "name": "Range Price Item",
                "price": "2.00 - 5.00",
                "itemId": "44556677",
                "sellerName": "Range Seller",
            },
        ]
    }
}


def test_parse_search_filters_by_max_price_and_normalizes_products() -> None:
    products = parse_search(RECORDED_SEARCH_FIXTURE, max_price=Cents(1000))

    assert len(products) == 2

    first = products[0]
    assert first.ref == ProductRef(MerchantId.LAZADA, "301150804", "527232410")
    assert first.ref.encode() == "lazada:301150804:527232410"
    assert first.price == Cents(167)
    assert first.title == "Organic Roasted Chestnuts 100g Pack Fresh"
    assert first.seller == "SG Snack Mart"
    assert first.url == "https://www.lazada.sg/products/pdp-i301150804-s527232410.html"

    second = products[1]
    assert second.ref == ProductRef(MerchantId.LAZADA, "11223344", None)
    assert second.price == Cents(490)
    assert second.url == "https://www.lazada.sg/products/pdp-i11223344.html"


def test_parse_search_without_max_price_returns_all_valid_items() -> None:
    products = parse_search(RECORDED_SEARCH_FIXTURE)
    assert [p.ref.encode() for p in products] == [
        "lazada:301150804:527232410",
        "lazada:99887766",
        "lazada:11223344",
    ]
    assert products[1].price == Cents(2450)


def test_parse_checkout_total_candidates_fails_closed_when_absent_or_ambiguous() -> None:
    assert parse_checkout_total_candidates(["S$ 12.30", "$12.30"]) == Cents(1230)
    assert parse_checkout_total_candidates(["Total: S$1.67"]) == Cents(167)
    assert parse_checkout_total_candidates(["S$12.30", "S$14.80"]) is None
    assert parse_checkout_total_candidates(["no price here"]) is None
    assert parse_checkout_total_candidates([]) is None


class _FakeLocator:
    def __init__(self, visible: bool = False, on_click: Any = None) -> None:
        self._visible = visible
        self._on_click = on_click
        self.typed = ""

    @property
    def first(self) -> _FakeLocator:
        return self

    async def is_visible(self) -> bool:
        return self._visible

    async def wait_for(self, **_kwargs: Any) -> None:
        return None

    async def bounding_box(self) -> None:
        return None

    async def click(self) -> None:
        if self._on_click is not None:
            self._on_click()

    async def press(self, _key: str) -> None:
        return None

    async def press_sequentially(self, text: str, **_kwargs: Any) -> None:
        self.typed += text


class _FakeResponse:
    def __init__(self, *, status: int, url: str, text: str) -> None:
        self.status = status
        self.url = url
        self._text = text

    async def text(self) -> str:
        return self._text


class _FakeResponseInfo:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    @property
    async def value(self) -> _FakeResponse:
        return self._response


class _FakeSearchPage:
    def __init__(self, response: dict[str, Any], *, page_url: str = "https://www.lazada.sg/") -> None:
        self.url = page_url
        self._response = _FakeResponse(**response)
        self.search_box = _FakeLocator(visible=True)

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url

    def locator(self, selector: str) -> _FakeLocator:
        if selector == 'input#q, input[name="q"]':
            return self.search_box
        return _FakeLocator(visible=False)

    @asynccontextmanager
    async def expect_response(self, _predicate: Any, **_kwargs: Any) -> AsyncIterator[_FakeResponseInfo]:
        yield _FakeResponseInfo(self._response)


class _FakeAddToCartPage:
    def __init__(self, *, show_success_after_click: bool) -> None:
        self.url = "https://www.lazada.sg/"
        self._show_success_after_click = show_success_after_click
        self._clicked = False

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url

    def _handle_click(self) -> None:
        self._clicked = True

    def locator(self, selector: str) -> _FakeLocator:
        if selector == 'button:has-text("Add to Cart")':
            return _FakeLocator(visible=True, on_click=self._handle_click)
        if selector == 'text="Added to cart"':
            return _FakeLocator(visible=self._clicked and self._show_success_after_click)
        return _FakeLocator(visible=False)


def test_search_does_not_trip_captcha_when_product_name_contains_punish() -> None:
    fixture = {
        "mods": {
            "listItems": [
                {
                    "name": "The Punisher Graphic Tee (punish edition)",
                    "price": "19.90",
                    "priceShow": "$19.90",
                    "itemId": "555666777",
                    "skuId": "888999",
                    "sellerName": "Comics SG",
                }
            ]
        }
    }
    page = _FakeSearchPage(
        {
            "status": 200,
            "url": "https://www.lazada.sg/catalog/?ajax=true&q=punisher",
            "text": json.dumps(fixture),
        }
    )

    products = asyncio.run(LazadaMerchant().search(page, "punisher"))
    assert page.search_box.typed == "punisher"
    assert len(products) == 1
    assert products[0].ref == ProductRef(MerchantId.LAZADA, "555666777", "888999")
    assert products[0].title == "The Punisher Graphic Tee (punish edition)"
    assert products[0].price == Cents(1990)


def test_search_reports_captcha_on_marker_url_or_non_json_captcha_body() -> None:
    merchant = LazadaMerchant()

    marker_url_page = _FakeSearchPage(
        {
            "status": 200,
            "url": "https://www.lazada.sg/catalog/_____tmd_____/punish?x5secdata=abc",
            "text": json.dumps({"mods": {"listItems": []}}),
        }
    )
    with pytest.raises(LazadaHumanActionError) as exc_url:
        asyncio.run(merchant.search(marker_url_page, "chestnuts"))
    assert exc_url.value.action.reason == "captcha"

    html_captcha_page = _FakeSearchPage(
        {
            "status": 200,
            "url": "https://www.lazada.sg/catalog/?ajax=true&q=chestnuts",
            "text": "<html><body><script src='baxia.js'>punish</script></body></html>",
        }
    )
    with pytest.raises(LazadaHumanActionError) as exc_html:
        asyncio.run(merchant.search(html_captcha_page, "chestnuts"))
    assert exc_html.value.action.reason == "captcha"

    non_json_error_page = _FakeSearchPage(
        {
            "status": 502,
            "url": "https://www.lazada.sg/catalog/?ajax=true&q=chestnuts",
            "text": "<html><body>502 Bad Gateway</body></html>",
        }
    )
    with pytest.raises(RuntimeError, match="non-JSON"):
        asyncio.run(merchant.search(non_json_error_page, "chestnuts"))


def test_add_to_cart_sets_confirmed_true_on_signal_and_false_on_timeout() -> None:
    ref = ProductRef(MerchantId.LAZADA, "301150804", "527232410")
    merchant = LazadaMerchant(confirm_timeout_s=0.05)

    confirmed_page = _FakeAddToCartPage(show_success_after_click=True)
    confirmed_result = asyncio.run(merchant.add_to_cart(confirmed_page, ref, qty=1))
    assert confirmed_result == Added(ref=ref, qty=1, confirmed=True)

    timeout_page = _FakeAddToCartPage(show_success_after_click=False)
    timeout_result = asyncio.run(merchant.add_to_cart(timeout_page, ref, qty=1))
    assert timeout_result == Added(ref=ref, qty=1, confirmed=False)
