"""Core domain types and pure boundary parsers for Mandate Gateway."""

from __future__ import annotations

import math
import os
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Literal, NewType
from urllib.parse import urlsplit

Cents = NewType("Cents", int)
ShopHost = NewType("ShopHost", str)
ANY_SHOP = ShopHost("any")
type GatewayMode = Literal["live", "mock"]
DEFAULT_GATEWAY_MODE: GatewayMode = "mock"

XSGD_UNITS_PER_CENT = 10_000
MIN_CARD_CENTS = Cents(500)
MAX_CARD_CENTS = Cents(3000)
MAX_MERCHANT_TEXT_LENGTH = 160
MAX_SHORT_MERCHANT_TEXT_LENGTH = 60

_PRODUCT_REF_RE = re.compile(
    r"^(?P<merchant>[a-z]+):(?P<item_id>[0-9]+)(?::(?P<variant_id>[0-9]+))?\Z"
)
_DIGITS_RE = re.compile(r"^[0-9]+\Z")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_DNS_TLD_RE = re.compile(r"^[a-z]{2,63}\Z")
_WHITESPACE_RE = re.compile(r"\s+")
_ZERO_WIDTH_CODEPOINTS = frozenset({
    "\u200b",
    "\u200c",
    "\u200d",
    "\u200e",
    "\u200f",
    "\u2060",
    "\ufeff",
})


class MerchantId(StrEnum):
    LAZADA = "lazada"

    @property
    def shop(self) -> ShopHost:
        if self is MerchantId.LAZADA:
            return ShopHost("lazada.sg")
        raise ValueError(f"No shop host configured for merchant: {self!r}")


def parse_shop_host(raw: str) -> ShopHost:
    if not isinstance(raw, str):
        raise ValueError("Shop host must be a string")
    if any(ch in raw for ch in "\r\n\t\v\f"):
        raise ValueError(f"Invalid shop host: {raw!r}")
    text = raw.strip(" ")
    if not text:
        raise ValueError("Shop host must be non-empty")

    if text.lower().startswith(("http://", "https://")):
        parsed = urlsplit(text)
        host = parsed.netloc
        if not host or "@" in host or ":" in host:
            raise ValueError(f"Invalid shop URL host: {raw!r}")
    else:
        host = text

    host = host.lower().removeprefix("www.")
    if not host or len(host) > 253 or "." not in host:
        raise ValueError(f"Invalid shop host: {raw!r}")

    labels = host.split(".")
    if not all(_DNS_LABEL_RE.match(label) for label in labels[:-1]):
        raise ValueError(f"Invalid shop host: {raw!r}")
    if not _DNS_TLD_RE.match(labels[-1]):
        raise ValueError(f"Invalid shop host TLD: {raw!r}")
    return ShopHost(host)


def is_same_or_subdomain(shop: ShopHost, parent: ShopHost) -> bool:
    return shop == parent or shop.endswith(f".{parent}")


class StoreBadge(StrEnum):
    LAZMALL = "lazmall"
    REDMART = "redmart"
    CHOICE = "choice"
    LAZPICK = "lazpick"
    TAOFASHION = "taofashion"


def resolve_state_dir(override: Path | None = None) -> Path:
    if override is not None:
        return override.expanduser().resolve()
    env_home = os.environ.get("MANDATE_GATEWAY_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".mandate-gateway").resolve()


def resolve_gateway_mode(
    override: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> GatewayMode:
    env = os.environ if environ is None else environ
    raw = override if override is not None else env.get("MANDATE_GATEWAY_MODE")
    selected = (raw or DEFAULT_GATEWAY_MODE).strip().lower()
    if selected == "live":
        return "live"
    if selected == "mock":
        return "mock"
    raise ValueError(
        f"Unknown MANDATE_GATEWAY_MODE value: {selected!r} (expected 'live' or 'mock')"
    )


def cents_to_xsgd_units(amount: Cents) -> int:
    return int(amount) * XSGD_UNITS_PER_CENT


def xsgd_units_to_cents(units: int) -> Cents:
    return Cents(units // XSGD_UNITS_PER_CENT)


def sgd_to_cents(value: str | int | float | Decimal) -> Cents:
    if isinstance(value, bool):
        raise ValueError("SGD amount cannot be a boolean")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f"Invalid SGD amount: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"SGD amount must be finite: {value!r}")
    scaled = dec * 100
    if scaled != int(scaled):
        raise ValueError(f"SGD amount cannot have fractional cents: {value!r}")
    return Cents(int(scaled))


def format_sgd(cents: Cents) -> str:
    raw = int(cents)
    sign = "-" if raw < 0 else ""
    whole, frac = divmod(abs(raw), 100)
    return f"{sign}{whole}.{frac:02d}"


def sanitize_merchant_text(raw: str, *, max_length: int = MAX_MERCHANT_TEXT_LENGTH) -> str:
    parts: list[str] = []
    for ch in raw:
        if ch in ("\n", "\r", "\t", "\v", "\f"):
            parts.append(" ")
            continue
        if ch in _ZERO_WIDTH_CODEPOINTS:
            continue
        if unicodedata.category(ch).startswith("C"):
            continue
        parts.append(ch)
    collapsed = _WHITESPACE_RE.sub(" ", "".join(parts)).strip()
    return collapsed[:max_length].rstrip()


@dataclass(frozen=True)
class ProductRef:
    merchant: MerchantId
    item_id: str
    variant_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.merchant, MerchantId):
            raise ValueError(f"Unsupported merchant: {self.merchant!r}")
        if not _DIGITS_RE.match(self.item_id):
            raise ValueError(f"Invalid item_id: {self.item_id!r}")
        if self.variant_id is not None and not _DIGITS_RE.match(self.variant_id):
            raise ValueError(f"Invalid variant_id: {self.variant_id!r}")

    def encode(self) -> str:
        if self.variant_id is not None:
            return f"{self.merchant.value}:{self.item_id}:{self.variant_id}"
        return f"{self.merchant.value}:{self.item_id}"

    @classmethod
    def decode(cls, raw: str) -> ProductRef:
        if not isinstance(raw, str):
            raise ValueError("product_ref must be a string")
        match = _PRODUCT_REF_RE.match(raw)
        if match is None:
            raise ValueError(f"Invalid product_ref format: {raw!r}")
        merchant_raw = match.group("merchant")
        try:
            merchant = MerchantId(merchant_raw)
        except ValueError as exc:
            raise ValueError(f"Unsupported merchant in product_ref: {merchant_raw!r}") from exc
        return cls(
            merchant=merchant,
            item_id=match.group("item_id"),
            variant_id=match.group("variant_id"),
        )

    def url(self) -> str:
        if self.merchant is MerchantId.LAZADA:
            if self.variant_id is not None:
                return f"https://www.lazada.sg/products/pdp-i{self.item_id}-s{self.variant_id}.html"
            return f"https://www.lazada.sg/products/pdp-i{self.item_id}.html"
        raise ValueError(f"No URL builder for merchant: {self.merchant!r}")


@dataclass(frozen=True)
class Product:
    ref: ProductRef
    title: str
    price: Cents
    seller: str
    rating: float | None = None
    review_count: int | None = None
    sold_count: int | None = None
    ships_from: str | None = None
    in_stock: bool | None = None
    original_price: Cents | None = None
    discount_pct: int | None = None
    brand: str | None = None
    store_badge: StoreBadge | None = None
    has_variants: bool = False

    def __post_init__(self) -> None:
        if int(self.price) < 0:
            raise ValueError(f"Product price cannot be negative: {self.price!r}")
        if self.rating is not None and (
            isinstance(self.rating, bool)
            or not math.isfinite(self.rating)
            or not (0.0 <= self.rating <= 5.0)
        ):
            raise ValueError(f"Product rating must be between 0 and 5: {self.rating!r}")
        if self.review_count is not None and (
            isinstance(self.review_count, bool) or self.review_count < 0
        ):
            raise ValueError(f"Product review_count cannot be negative: {self.review_count!r}")
        if self.sold_count is not None and (
            isinstance(self.sold_count, bool) or self.sold_count < 0
        ):
            raise ValueError(f"Product sold_count cannot be negative: {self.sold_count!r}")
        if self.in_stock is not None and not isinstance(self.in_stock, bool):
            raise ValueError(f"Product in_stock must be a bool: {self.in_stock!r}")
        if self.original_price is not None and int(self.original_price) <= int(self.price):
            raise ValueError(
                f"Product original_price must exceed price: {self.original_price!r} <= {self.price!r}"
            )
        if self.discount_pct is not None and (
            isinstance(self.discount_pct, bool) or not (1 <= self.discount_pct <= 99)
        ):
            raise ValueError(
                f"Product discount_pct must be between 1 and 99: {self.discount_pct!r}"
            )
        if self.store_badge is not None and not isinstance(self.store_badge, StoreBadge):
            raise ValueError(f"Unsupported store_badge: {self.store_badge!r}")
        if not isinstance(self.has_variants, bool):
            raise ValueError(f"Product has_variants must be a bool: {self.has_variants!r}")

        object.__setattr__(self, "title", sanitize_merchant_text(self.title))
        object.__setattr__(self, "seller", sanitize_merchant_text(self.seller))
        if self.rating is not None:
            object.__setattr__(self, "rating", round(float(self.rating), 2))
        if self.ships_from is not None:
            cleaned_ships = sanitize_merchant_text(
                self.ships_from, max_length=MAX_SHORT_MERCHANT_TEXT_LENGTH
            )
            object.__setattr__(self, "ships_from", cleaned_ships or None)
        if self.brand is not None:
            cleaned_brand = sanitize_merchant_text(
                self.brand, max_length=MAX_SHORT_MERCHANT_TEXT_LENGTH
            )
            object.__setattr__(
                self,
                "brand",
                None
                if (not cleaned_brand or cleaned_brand.lower() == "no brand")
                else cleaned_brand,
            )

    @property
    def url(self) -> str:
        return self.ref.url()


@dataclass(frozen=True)
class ShippingOption:
    method: str
    fee: Cents


@dataclass(frozen=True)
class ProductDetails:
    ref: ProductRef
    shipping: tuple[ShippingOption, ...]
    min_qty: int | None
    max_qty: int | None


@dataclass(frozen=True)
class Added:
    ref: ProductRef
    qty: int
    confirmed: bool
    cart_qty: int | None = None
    unmet_min_qty: int | None = None


@dataclass(frozen=True)
class QuantityNotAllowed:
    ref: ProductRef
    requested: int
    min_qty: int | None
    max_qty: int | None

    def __post_init__(self) -> None:
        if self.min_qty is None and self.max_qty is None:
            raise ValueError("QuantityNotAllowed requires at least one of min_qty or max_qty")
        below_min = self.min_qty is not None and self.requested < self.min_qty
        above_max = self.max_qty is not None and self.requested > self.max_qty
        if not (below_min or above_max):
            raise ValueError(
                f"Requested qty {self.requested} is within [{self.min_qty}, {self.max_qty}]"
            )


@dataclass(frozen=True)
class HumanActionRequired:
    reason: Literal["login", "captcha"]
    hint: str


@dataclass(frozen=True)
class CheckoutOpened:
    total: Cents


@dataclass(frozen=True)
class CheckoutBlocked:
    reason: Literal["empty_cart", "unexpected_cart_items", "unreadable_total"]
    detail: str


type AddResult = Added | QuantityNotAllowed | HumanActionRequired
type CheckoutResult = CheckoutOpened | HumanActionRequired | CheckoutBlocked
