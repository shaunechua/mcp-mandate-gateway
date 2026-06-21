"""Behavioral tests for Lazada SG search payload and checkout total parsing."""

from __future__ import annotations

from mandate_gateway.domain import Cents, MerchantId, ProductRef
from mandate_gateway.merchants.lazada import (
    parse_checkout_total_candidates,
    parse_search,
)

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
