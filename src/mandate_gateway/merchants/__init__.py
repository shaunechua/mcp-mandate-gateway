"""Merchant automation protocol and registry."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from playwright.async_api import Page

from mandate_gateway.domain import (
    AddResult,
    Cents,
    CheckoutResult,
    HumanActionRequired,
    MerchantId,
    Product,
    ProductDetails,
    ProductRef,
)
from mandate_gateway.merchants.lazada import LazadaMerchant


class Merchant(Protocol):
    id: MerchantId

    async def search(
        self,
        page: Page,
        query: str,
        max_price: Cents | None = None,
    ) -> list[Product] | HumanActionRequired: ...

    async def details(
        self,
        page: Page,
        ref: ProductRef,
    ) -> ProductDetails | HumanActionRequired: ...

    async def add_to_cart(
        self,
        page: Page,
        ref: ProductRef,
        qty: int,
    ) -> AddResult: ...

    async def open_checkout(
        self,
        page: Page,
        expected: Sequence[tuple[ProductRef, int]],
    ) -> CheckoutResult: ...


MERCHANTS: dict[MerchantId, Merchant] = {
    MerchantId.LAZADA: LazadaMerchant(),
}
