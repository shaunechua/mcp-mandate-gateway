"""Behavioral tests for Lazada SG search payload and checkout total parsing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import Error as PlaywrightError

from mandate_gateway.domain import (
    Added,
    Cents,
    CheckoutBlocked,
    CheckoutOpened,
    HumanActionRequired,
    MerchantId,
    ProductDetails,
    ProductRef,
    QuantityNotAllowed,
    ShippingOption,
    StoreBadge,
)
from mandate_gateway.merchants import _interact
from mandate_gateway.merchants.lazada import (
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


def test_parse_search_extracts_typed_product_metadata_and_drops_unknown_values() -> None:
    payload = {
        "mods": {
            "listItems": [
                {
                    "itemId": "301150804",
                    "skuId": "527232410",
                    "name": "Yifon Roasted Chestnuts 100g",
                    "price": "1.67",
                    "originalPrice": "2.50",
                    "originalPriceShow": "$2.50",
                    "discount": "33% Off",
                    "ratingScore": "4.868131868131868",
                    "review": "728",
                    "itemSoldCntShow": "52.5K sold",
                    "location": "Singapore\u200b",
                    "inStock": True,
                    "brandName": "Yifon",
                    "icons": [{"bizType": "Redmart", "group": "3"}],
                    "skus": [{"id": "301150804_SGAMZ-527232410"}],
                    "thumbs": [],
                },
                {
                    "itemId": "400000001",
                    "skuId": "400000002",
                    "name": "Generic Unrated Case",
                    "price": "5.00",
                    "originalPriceShow": "",
                    "ratingScore": "",
                    "review": "",
                    "location": "China",
                    "inStock": False,
                    "brandName": "No Brand",
                    "icons": [
                        {"bizType": "coins"},
                        {"bizType": "campaign"},
                        {"bizType": "untrusted_injected_badge"},
                    ],
                    "skus": [{"id": "400000001_SGAMZ-400000002"}],
                    "thumbs": [{"skuId": "1"}, {"skuId": "2"}],
                },
                {
                    "itemId": "500000001",
                    "skuId": "500000002",
                    "name": "Flagship Headphones",
                    "price": "99.00",
                    "originalPrice": "99.00",
                    "itemSoldCntShow": "1.2M sold",
                    "icons": [{"bizType": "lazPick"}, {"bizType": "lazMall"}],
                    "skus": [{"id": "a"}, {"id": "b"}],
                },
                {
                    "itemId": "600000001",
                    "skuId": "600000002",
                    "name": "Choice Cable",
                    "price": "3.00",
                    "itemSoldCntShow": "120 sold",
                    "icons": [{"bizType": "choice"}],
                },
            ]
        }
    }

    products = parse_search(payload)
    assert len(products) == 4

    first = products[0]
    assert first.rating == 4.87
    assert first.review_count == 728
    assert first.sold_count == 52500
    assert first.ships_from == "Singapore"
    assert first.in_stock is True
    assert first.original_price == Cents(250)
    assert first.discount_pct == 33
    assert first.brand == "Yifon"
    assert first.store_badge is StoreBadge.REDMART
    assert first.has_variants is False

    second = products[1]
    assert second.rating is None
    assert second.review_count is None
    assert second.sold_count is None
    assert second.ships_from == "China"
    assert second.in_stock is False
    assert second.original_price is None
    assert second.discount_pct is None
    assert second.brand is None
    assert second.store_badge is None
    assert second.has_variants is True

    third = products[2]
    assert third.original_price is None
    assert third.sold_count == 1_200_000
    assert third.store_badge is StoreBadge.LAZMALL
    assert third.has_variants is True

    fourth = products[3]
    assert fourth.sold_count == 120
    assert fourth.store_badge is StoreBadge.CHOICE
    assert fourth.has_variants is False


def test_parse_checkout_total_candidates_fails_closed_when_absent_or_ambiguous() -> None:
    assert parse_checkout_total_candidates(["S$ 12.30", "$12.30"]) == Cents(1230)
    assert parse_checkout_total_candidates(["Total: S$1.67"]) == Cents(167)
    assert parse_checkout_total_candidates(["S$12.30", "S$14.80"]) is None
    assert parse_checkout_total_candidates(["no price here"]) is None
    assert parse_checkout_total_candidates([]) is None


class _FakeLocator:
    def __init__(
        self, visible: bool = False, on_click: Any = None, rows: list[dict[str, Any]] | None = None
    ) -> None:
        self._visible = visible
        self._on_click = on_click
        self._rows = rows or []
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

    async def evaluate_all(self, _script: str) -> list[dict[str, Any]]:
        return self._rows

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
    def __init__(
        self,
        *,
        show_success_after_click: bool,
        qty_limit_payload: dict[str, Any] | None = None,
        cart_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.url = "https://www.lazada.sg/"
        self._show_success_after_click = show_success_after_click
        self._qty_limit_payload = qty_limit_payload
        self._cart_rows = cart_rows
        self.clicked = False
        self.evaluated_sku_id: str | None = None

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url

    async def evaluate(self, _script: str, sku_id: str | None = None) -> Any:
        self.evaluated_sku_id = sku_id
        return self._qty_limit_payload

    def _handle_click(self) -> None:
        self.clicked = True

    def locator(self, selector: str) -> _FakeLocator:
        if selector == 'button:has-text("Add to Cart")':
            return _FakeLocator(visible=True, on_click=self._handle_click)
        if selector == 'text="Added to cart"':
            return _FakeLocator(visible=self.clicked and self._show_success_after_click)
        if selector == ".cart-item" and "cart.lazada.sg" in self.url:
            return _FakeLocator(visible=True, rows=self._cart_rows)
        return _FakeLocator(visible=False)


class _FakeText:
    def __init__(self, texts: list[str]) -> None:
        self._texts = texts

    @property
    def first(self) -> _FakeText:
        return self

    async def count(self) -> int:
        return len(self._texts)

    def nth(self, idx: int) -> _FakeText:
        return _FakeText([self._texts[idx]])

    async def is_visible(self) -> bool:
        return bool(self._texts)

    async def inner_text(self, **_kwargs: Any) -> str:
        return self._texts[0]


class _FakeCartRow:
    """One cart row; answers both its checkbox and its product-link queries."""

    def __init__(self, href: str, price_cents: int, *, checked: bool) -> None:
        self.href = href
        self.price_cents = price_cents
        self.checked = checked
        self.blocked_by_captcha: Any = None

    @property
    def first(self) -> _FakeCartRow:
        return self

    def locator(self, _selector: str) -> _FakeCartRow:
        return self

    async def count(self) -> int:
        return 1

    async def is_checked(self) -> bool:
        return self.checked

    async def click(self) -> None:
        if self.blocked_by_captcha is not None:
            self.blocked_by_captcha()
            return
        self.checked = not self.checked

    async def evaluate_all(self, _script: str) -> list[str]:
        return [self.href]


class _FakeCartRows:
    def __init__(self, rows: list[_FakeCartRow]) -> None:
        self._rows = rows

    async def count(self) -> int:
        return len(self._rows)

    def nth(self, idx: int) -> _FakeCartRow:
        return self._rows[idx]


class _FakeCartPage:
    """Lazada cart whose order total, like the real one, sums only the checked rows."""

    def __init__(
        self,
        body_text: str,
        rows: list[_FakeCartRow],
        *,
        captcha_on_toggle: bool = False,
    ) -> None:
        self.url = "https://www.lazada.sg/"
        self._body_text = body_text
        self._rows = rows
        self._total: str | None = None
        self._captcha_shown = False
        if captcha_on_toggle:
            for row in rows:
                row.blocked_by_captcha = self._show_captcha

    def _show_captcha(self) -> None:
        self._captcha_shown = True

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url

    def _proceed(self) -> None:
        cents = sum(row.price_cents for row in self._rows if row.checked)
        self._total = f"S${cents / 100:.2f}"

    def locator(self, selector: str) -> Any:
        if selector == "body":
            return _FakeText([self._body_text])
        if selector == ".cart-item":
            return _FakeCartRows(self._rows)
        if selector == 'button:has-text("PROCEED TO CHECKOUT")':
            return _FakeLocator(visible=True, on_click=self._proceed)
        if selector == ".checkout-order-total-fee" and self._total is not None:
            return _FakeText([self._total])
        if selector == 'iframe[src*="punish"]' and self._captcha_shown:
            return _FakeLocator(visible=True)
        return _FakeText([])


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
    url_result = asyncio.run(merchant.search(marker_url_page, "chestnuts"))
    assert isinstance(url_result, HumanActionRequired)
    assert url_result.reason == "captcha"

    html_captcha_page = _FakeSearchPage(
        {
            "status": 200,
            "url": "https://www.lazada.sg/catalog/?ajax=true&q=chestnuts",
            "text": "<html><body><script src='baxia.js'>punish</script></body></html>",
        }
    )
    html_result = asyncio.run(merchant.search(html_captcha_page, "chestnuts"))
    assert isinstance(html_result, HumanActionRequired)
    assert html_result.reason == "captcha"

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


def test_add_to_cart_enforces_pdp_quantity_limits_with_fallbacks_and_skips_when_absent() -> None:
    ref = ProductRef(MerchantId.LAZADA, "301150804", "527232410")
    merchant = LazadaMerchant(confirm_timeout_s=0.05)

    below_min_page = _FakeAddToCartPage(
        show_success_after_click=True,
        qty_limit_payload={"targetLimit": {"min": 2, "max": 5}, "defaultLimit": None, "pickerLimit": None},
    )
    below_min = asyncio.run(merchant.add_to_cart(below_min_page, ref, qty=1))
    assert below_min == QuantityNotAllowed(ref=ref, requested=1, min_qty=2, max_qty=5)
    assert below_min_page.clicked is False
    assert below_min_page.evaluated_sku_id == "527232410"

    default_fallback_page = _FakeAddToCartPage(
        show_success_after_click=True,
        qty_limit_payload={"targetLimit": None, "defaultLimit": {"min": 1, "max": 3}, "pickerLimit": None},
    )
    above_max = asyncio.run(merchant.add_to_cart(default_fallback_page, ref, qty=4))
    assert above_max == QuantityNotAllowed(ref=ref, requested=4, min_qty=1, max_qty=3)
    assert default_fallback_page.clicked is False

    picker_fallback_page = _FakeAddToCartPage(
        show_success_after_click=True,
        qty_limit_payload={"targetLimit": None, "defaultLimit": None, "pickerLimit": {"min": "2", "max": "5"}},
    )
    picker_rejected = asyncio.run(merchant.add_to_cart(picker_fallback_page, ref, qty=1))
    assert picker_rejected == QuantityNotAllowed(ref=ref, requested=1, min_qty=2, max_qty=5)
    assert picker_fallback_page.clicked is False

    redmart_page = _FakeAddToCartPage(
        show_success_after_click=True,
        qty_limit_payload={"targetLimit": None, "defaultLimit": None, "pickerLimit": None},
    )
    redmart_added = asyncio.run(merchant.add_to_cart(redmart_page, ref, qty=1))
    assert redmart_added == Added(ref=ref, qty=1, confirmed=True)
    assert redmart_page.clicked is True

    in_range_page = _FakeAddToCartPage(
        show_success_after_click=True,
        qty_limit_payload={"targetLimit": {"min": 1, "max": 5}, "defaultLimit": None, "pickerLimit": None},
    )
    in_range_added = asyncio.run(merchant.add_to_cart(in_range_page, ref, qty=1))
    assert in_range_added == Added(ref=ref, qty=1, confirmed=True)
    assert in_range_page.clicked is True


PEANUTS = ProductRef(MerchantId.LAZADA, "2940064947", "20221700430")
OTHER_ROW = {
    "hrefs": ["https://www.lazada.sg//products/i22222222-s33333333.html"],
    "qty": "9",
    "text": "Other item\nMinimum purchase quantity for this item is 9. Please add more to cart.",
}


@pytest.mark.parametrize(
    ("qty_in_cart", "message", "expected_min"),
    [
        ("1", "\nMinimum purchase quantity for this item is 3. Please add more to cart.", 3),
        ("3", "", None),
    ],
)
def test_add_to_cart_reports_quantity_and_minimum_from_the_items_own_cart_row(
    qty_in_cart: str, message: str, expected_min: int | None
) -> None:
    page = _FakeAddToCartPage(
        show_success_after_click=True,
        qty_limit_payload={"targetLimit": {"min": 1, "max": 50}},
        cart_rows=[
            OTHER_ROW,
            {
                "hrefs": ["https://www.lazada.sg//products/i2940064947-s20221700430.html?urlFlag=true"],
                "qty": qty_in_cart,
                "text": f"Kacang Kapri Tari Bali 300g\nNo Brand{message}\n$4.50",
            },
        ],
    )

    result = asyncio.run(LazadaMerchant().add_to_cart(page, PEANUTS, qty=1))

    assert result == Added(
        ref=PEANUTS, qty=1, confirmed=True, cart_qty=int(qty_in_cart), unmet_min_qty=expected_min
    )


class _FakeDetailsPage(_FakeAddToCartPage):
    def __init__(self, delivery_options: Any) -> None:
        super().__init__(
            show_success_after_click=False,
            qty_limit_payload={"targetLimit": {"min": 1, "max": 50}},
        )
        self._delivery_options = delivery_options

    async def evaluate(self, script: str, sku_id: str | None = None) -> Any:
        if "deliveryOptions" in script:
            return self._delivery_options
        return await super().evaluate(script, sku_id)


@pytest.mark.parametrize(
    ("delivery_options", "expected"),
    [
        (
            [
                {"dataType": "delivery", "title": "Standard", "fee": "$1.99", "feeValue": 1.99},
                {"dataType": "service", "title": "Ships from Overseas", "feeValue": 0},
                {"dataType": "delivery", "title": "Collection Point", "fee": "Free", "feeValue": 0},
                {"dataType": "delivery", "title": "No fee listed"},
            ],
            (ShippingOption("Standard", Cents(199)), ShippingOption("Collection Point", Cents(0))),
        ),
        (None, ()),
    ],
)
def test_details_returns_delivery_fees_and_quantity_limits(
    delivery_options: Any, expected: tuple[ShippingOption, ...]
) -> None:
    merchant = LazadaMerchant(shipping_timeout_s=0)

    result = asyncio.run(merchant.details(_FakeDetailsPage(delivery_options), PEANUTS))

    assert result == ProductDetails(ref=PEANUTS, shipping=expected, min_qty=1, max_qty=50)


NUTS = ProductRef(MerchantId.LAZADA, "13819554517", "124824914897")


def test_open_checkout_selects_only_agent_added_rows_from_lazada_cart_links() -> None:
    page = _FakeCartPage(
        "Cart (2)",
        [
            _FakeCartRow(
                "https://www.lazada.sg//products/i13819554517-s124824914897.html?urlFlag=true",
                690,
                checked=False,
            ),
            _FakeCartRow(
                "https://www.lazada.sg//products/i22222222-s33333333.html?urlFlag=true",
                1250,
                checked=True,
            ),
        ],
    )
    result = asyncio.run(LazadaMerchant().open_checkout(page, [(NUTS, 1)]))
    assert result == CheckoutOpened(total=Cents(690))

    unidentified = _FakeCartPage(
        "Cart (1)",
        [_FakeCartRow("https://www.lazada.sg/shop/nut-store/", 690, checked=True)],
    )
    blocked = asyncio.run(LazadaMerchant().open_checkout(unidentified, [(NUTS, 1)]))
    assert isinstance(blocked, CheckoutBlocked)
    assert blocked.reason == "unexpected_cart_items"


def test_open_checkout_asks_for_human_when_cart_toggle_triggers_captcha() -> None:
    page = _FakeCartPage(
        "Cart (1)",
        [
            _FakeCartRow(
                "https://www.lazada.sg//products/i13819554517-s124824914897.html?urlFlag=true",
                215,
                checked=False,
            )
        ],
        captcha_on_toggle=True,
    )
    result = asyncio.run(LazadaMerchant().open_checkout(page, [(NUTS, 1)]))
    assert isinstance(result, HumanActionRequired)
    assert result.reason == "captcha"


def test_open_checkout_reports_empty_cart_when_lazada_cart_is_empty() -> None:
    page = _FakeCartPage("Cart\nYour cart is empty\nContinue Shopping", [])
    result = asyncio.run(LazadaMerchant().open_checkout(page, [(NUTS, 1)]))
    assert isinstance(result, CheckoutBlocked)
    assert result.reason == "empty_cart"


class _FlakyQuantityPage(_FakeAddToCartPage):
    """Product page whose quantity control stops responding after it has been used."""

    def __init__(self, broken_selector: str) -> None:
        super().__init__(show_success_after_click=True)
        self._broken_selector = broken_selector
        self.control_clicks = 0
        self.fallback_clicks = 0

    def _click_control(self) -> None:
        self.control_clicks += 1
        if self.control_clicks == 2:
            raise PlaywrightError("element detached")

    def _click_fallback(self) -> None:
        self.fallback_clicks += 1

    def locator(self, selector: str) -> Any:
        if selector == self._broken_selector:
            return _FlakyControl(visible=True, on_click=self._click_control)
        if selector == 'button[aria-label*="Increase"]':
            return _FakeLocator(visible=True, on_click=self._click_fallback)
        return super().locator(selector)


class _FlakyControl(_FakeLocator):
    async def is_editable(self) -> bool:
        return True

    async def press(self, key: str) -> None:
        if key == "Enter":
            raise PlaywrightError("element detached")


@pytest.mark.parametrize(
    "broken_selector", [".next-number-picker input", ".next-number-picker-handler-up"]
)
def test_add_to_cart_stops_when_a_used_quantity_control_fails(broken_selector: str) -> None:
    page = _FlakyQuantityPage(broken_selector)

    with pytest.raises(PlaywrightError):
        asyncio.run(LazadaMerchant(confirm_timeout_s=0.05).add_to_cart(page, PEANUTS, qty=3))

    assert page.fallback_clicks == 0
    assert page.clicked is False


class _UnreadableText(_FakeText):
    def nth(self, idx: int) -> _UnreadableText:
        return self

    async def inner_text(self, **_kwargs: Any) -> str:
        raise PlaywrightError("element detached")


class _PartlyUnreadableTotalPage(_FakeCartPage):
    def locator(self, selector: str) -> Any:
        if selector == ".order-summary .total-amount" and self._total is not None:
            return _UnreadableText(["S$9.90"])
        return super().locator(selector)


def test_open_checkout_blocks_when_a_visible_total_cannot_be_read() -> None:
    href = "https://www.lazada.sg//products/i13819554517-s124824914897.html"
    page = _PartlyUnreadableTotalPage("Cart (1)", [_FakeCartRow(href, 690, checked=True)])

    result = asyncio.run(LazadaMerchant().open_checkout(page, [(NUTS, 1)]))

    assert isinstance(result, CheckoutBlocked)
    assert result.reason == "unreadable_total"


@pytest.mark.parametrize("failing", ["deliveryOptions", "skuInfos"])
def test_details_propagates_browser_read_failures(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    page = _FakeDetailsPage(None)
    evaluate = page.evaluate

    async def fail_on(script: str, sku_id: str | None = None) -> Any:
        if failing in script:
            raise PlaywrightError("read failed")
        return await evaluate(script, sku_id)

    monkeypatch.setattr(page, "evaluate", fail_on)
    with pytest.raises(PlaywrightError):
        asyncio.run(LazadaMerchant(shipping_timeout_s=0).details(page, PEANUTS))


def test_add_to_cart_propagates_quantity_limit_read_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _FakeAddToCartPage(show_success_after_click=True)
    monkeypatch.setattr(page, "evaluate", AsyncMock(side_effect=PlaywrightError("detached")))
    with pytest.raises(PlaywrightError):
        asyncio.run(LazadaMerchant(confirm_timeout_s=0.05).add_to_cart(page, PEANUTS, qty=1))
    assert page.clicked is False


def test_add_to_cart_returns_unconfirmed_when_cart_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _FakeAddToCartPage(show_success_after_click=True)
    goto = page.goto

    async def fail_cart(url: str, **kwargs: Any) -> None:
        if "cart.lazada.sg" in url:
            raise PlaywrightError("cart failed")
        await goto(url, **kwargs)

    monkeypatch.setattr(page, "goto", fail_cart)
    result = asyncio.run(LazadaMerchant(confirm_timeout_s=0.05).add_to_cart(page, PEANUTS, qty=1))
    assert page.clicked is True
    assert result == Added(ref=PEANUTS, qty=1, confirmed=False)
