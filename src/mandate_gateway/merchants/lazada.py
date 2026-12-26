"""Lazada SG merchant adapter for search, cart addition, and checkout review."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from mandate_gateway.domain import (
    MAX_SHORT_MERCHANT_TEXT_LENGTH,
    Added,
    AddResult,
    Cents,
    CheckoutBlocked,
    CheckoutOpened,
    CheckoutResult,
    HumanActionRequired,
    MerchantId,
    Product,
    ProductDetails,
    ProductRef,
    QuantityNotAllowed,
    ShippingOption,
    StoreBadge,
    sanitize_merchant_text,
    sgd_to_cents,
)
from mandate_gateway.merchants._interact import (
    any_visible,
    click_first_visible,
    think,
    type_like_user,
)

LAZADA_BASE_URL = "https://www.lazada.sg/"
LAZADA_CART_URL = "https://cart.lazada.sg/cart"

logger = logging.getLogger(__name__)

_DIGITS_RE = re.compile(r"^[0-9]+\Z")
_PRICE_NUMBER_RE = re.compile(r"^(?:S\$|SGD|\$)?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)\Z", re.IGNORECASE)
_INLINE_PRICE_RE = re.compile(r"(?:S\$|SGD|\$)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.IGNORECASE)
_SOLD_COUNT_RE = re.compile(
    r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([KkMm])?\+?\s+sold\s*\Z", re.IGNORECASE
)
_DISCOUNT_PCT_RE = re.compile(r"^\s*-?\s*([0-9]{1,2})\s*%(?:\s*off)?\s*\Z", re.IGNORECASE)
_PDP_LINK_IDS_RE = re.compile(r"[-/]i([0-9]+)(?:-s([0-9]+))?\.html", re.IGNORECASE)
_CART_MIN_QTY_RE = re.compile(r"minimum purchase quantity for this item is ([0-9]+)", re.IGNORECASE)
_EMPTY_CART_MARKERS = ("You haven't added anything here", "Your cart is empty")

_URL_SUBSTRING_CAPTCHA_MARKERS = (
    "x5sec",
    "baxia",
    "_____tmd_____",
    "rgv587_flag",
)
_CAPTCHA_MARKERS = ("punish", *_URL_SUBSTRING_CAPTCHA_MARKERS)

_SEARCH_INPUT_SELECTOR = 'input#q, input[name="q"]'

_LOGIN_SELECTORS = (
    'input[placeholder*="Phone or Email"]',
    'input[placeholder*="Phone Number or Email"]',
    'button:has-text("Sign in/ Sign up")',
)

_CAPTCHA_SELECTORS = (
    'iframe[src*="punish"]',
    'iframe[src*="baxia"]',
    "#baxia-dialog-content",
    ".baxia-dialog",
    "#nc_1_n1z",
)

_ADD_TO_CART_SELECTORS = (
    'button:has-text("Add to Cart")',
    ".pdp-button_theme_orange",
    '[data-spm="add_to_cart"]',
)

_QTY_INPUT_SELECTORS = (
    ".next-number-picker input",
    '.pdp-mod-product-info-section input[type="text"]',
    "input.next-input-group-auto-width",
)

_QTY_PLUS_SELECTORS = (
    ".next-number-picker-handler-up",
    'button[aria-label*="Increase"]',
    '.pdp-mod-product-info-section a.next-number-picker-handler-up',
)

_CART_SUCCESS_SELECTORS = (
    'text="Added to cart"',
    'text="added to your cart"',
    'button:has-text("GO TO CART")',
    'button:has-text("Go to Cart")',
    ".cart-message-text",
)

_PDP_QUANTITY_LIMIT_JS = """(skuId) => {
    const skuInfos = window.__moduleData__?.data?.root?.fields?.skuInfos;
    const targetLimit = (skuId && skuInfos && skuInfos[skuId]?.quantity?.limit) || null;
    const defaultLimit = (skuInfos && skuInfos["0"]?.quantity?.limit) || null;
    const input = document.querySelector('.next-number-picker input');
    const pickerLimit = input
        ? { min: input.getAttribute('min'), max: input.getAttribute('max') }
        : null;
    return { targetLimit, defaultLimit, pickerLimit };
}"""

_PDP_DELIVERY_OPTIONS_JS = """(skuId) => {
    const options = window.__moduleData__?.data?.root?.fields?.deliveryOptions;
    return options?.[skuId] ?? (skuId ? null : Object.values(options ?? {})[0]) ?? null;
}"""

_CART_ROWS_JS = """rows => rows.map(row => ({
    hrefs: [...row.querySelectorAll('a[href]')].map(a => a.getAttribute('href')),
    qty: row.querySelector('.next-number-picker input')?.value ?? null,
    text: row.innerText,
}))"""

# Selectors below require a logged-in Lazada SG session and remain unverified
# until the operator login rehearsal in criterion 5.
_UNVERIFIED_CART_ITEM_SELECTORS = (
    ".cart-item",
    '[class*="cart-item-left"]',
    '[data-spm*="cart_item"]',
)

_UNVERIFIED_CHECKOUT_BUTTON_SELECTORS = (
    'button:has-text("PROCEED TO CHECKOUT")',
    'button:has-text("Proceed to Checkout")',
    ".checkout-order-total-button",
)

_UNVERIFIED_ORDER_TOTAL_SELECTORS = (
    ".checkout-order-total-fee",
    '[data-spm*="order_total"] .checkout-order-total-fee',
    '[class*="checkout-order-total"] [class*="fee"]',
    ".order-summary .total-amount",
    '[class*="summary-section"] [class*="total-price"]',
)


def parse_sgd_price(raw: Any) -> Cents | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    match = _PRICE_NUMBER_RE.match(text)
    if match is None:
        return None
    numeric = match.group(1).replace(",", "")
    try:
        dec = Decimal(numeric)
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    scaled = dec * 100
    if scaled != int(scaled):
        return None
    return Cents(int(scaled))


def parse_checkout_total_candidates(texts: Sequence[str]) -> Cents | None:
    found: set[Cents] = set()
    for raw in texts:
        text = raw.strip()
        if not text:
            continue
        direct = parse_sgd_price(text)
        if direct is not None:
            found.add(direct)
            continue
        for match in _INLINE_PRICE_RE.finditer(text):
            parsed = parse_sgd_price(match.group(1))
            if parsed is not None:
                found.add(parsed)
    if len(found) != 1:
        return None
    return next(iter(found))


def _parse_rating(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value) or not (0.0 <= value <= 5.0):
        return None
    return round(value, 2)


def _parse_review_count(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().replace(",", "")
    if not _DIGITS_RE.match(text):
        return None
    return int(text)


def _parse_sold_count(raw: Any) -> int | None:
    if not isinstance(raw, str):
        return None
    match = _SOLD_COUNT_RE.match(raw)
    if match is None:
        return None
    numeric = match.group(1).replace(",", "")
    suffix = (match.group(2) or "").lower()
    try:
        dec = Decimal(numeric)
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec < 0:
        return None
    multiplier = 1_000_000 if suffix == "m" else (1_000 if suffix == "k" else 1)
    return int(dec * multiplier)


def _parse_discount_pct(raw: Any) -> int | None:
    if not isinstance(raw, str):
        return None
    match = _DISCOUNT_PCT_RE.match(raw)
    if match is None:
        return None
    pct = int(match.group(1))
    if not (1 <= pct <= 99):
        return None
    return pct


def _str_or_none(raw: Any) -> str | None:
    return raw if isinstance(raw, str) else None


def _parse_original_price(entry: Mapping[str, Any], price: Cents) -> Cents | None:
    orig = parse_sgd_price(entry.get("originalPrice"))
    if orig is None:
        orig = parse_sgd_price(entry.get("originalPriceShow"))
    if orig is None or int(orig) <= int(price):
        return None
    return orig


def _parse_store_badge(raw_icons: Any) -> StoreBadge | None:
    if not isinstance(raw_icons, list):
        return None
    biz_types = {
        icon["bizType"].strip().lower()
        for icon in raw_icons
        if isinstance(icon, dict) and isinstance(icon.get("bizType"), str)
    }
    return next((badge for badge in StoreBadge if badge.value in biz_types), None)


def _has_variants(entry: Mapping[str, Any]) -> bool:
    skus = entry.get("skus")
    if isinstance(skus, list) and len(skus) > 1:
        return True
    thumbs = entry.get("thumbs")
    return isinstance(thumbs, list) and len(thumbs) > 1


def parse_search(
    payload: dict[str, Any],
    max_price: Cents | None = None,
) -> list[Product]:
    if not isinstance(payload, dict):
        return []
    mods = payload.get("mods")
    if not isinstance(mods, dict):
        return []
    list_items = mods.get("listItems")
    if not isinstance(list_items, list):
        return []

    products: list[Product] = []
    seen_refs: set[str] = set()

    for entry in list_items:
        if not isinstance(entry, dict):
            continue
        item_id = str(entry.get("itemId") or "").strip()
        if not _DIGITS_RE.match(item_id):
            continue

        raw_sku = entry.get("skuId")
        sku_str = str(raw_sku).strip() if raw_sku is not None else ""
        variant_id = sku_str if _DIGITS_RE.match(sku_str) else None

        price = parse_sgd_price(entry.get("price"))
        if price is None:
            price = parse_sgd_price(entry.get("priceShow"))
        if price is None:
            continue
        if max_price is not None and int(price) > int(max_price):
            continue

        ref = ProductRef(
            merchant=MerchantId.LAZADA,
            item_id=item_id,
            variant_id=variant_id,
        )
        encoded = ref.encode()
        if encoded in seen_refs:
            continue

        raw_in_stock = entry.get("inStock")
        product = Product(
            ref=ref,
            title=str(entry.get("name") or ""),
            price=price,
            seller=str(entry.get("sellerName") or ""),
            rating=_parse_rating(entry.get("ratingScore")),
            review_count=_parse_review_count(entry.get("review")),
            sold_count=_parse_sold_count(entry.get("itemSoldCntShow")),
            ships_from=_str_or_none(entry.get("location")),
            in_stock=raw_in_stock if isinstance(raw_in_stock, bool) else None,
            original_price=_parse_original_price(entry, price),
            discount_pct=_parse_discount_pct(entry.get("discount")),
            brand=_str_or_none(entry.get("brandName")),
            store_badge=_parse_store_badge(entry.get("icons")),
            has_variants=_has_variants(entry),
        )
        if not product.title:
            continue

        seen_refs.add(encoded)
        products.append(product)

    return products


def _text_has_captcha_marker(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _CAPTCHA_MARKERS)


def _url_has_captcha_marker(url: str) -> bool:
    if not url:
        return False
    parsed = urlsplit(url)
    path_lower = parsed.path.lower()
    segments = [seg for seg in path_lower.split("/") if seg]
    if "punish" in segments:
        return True
    if any(marker in path_lower for marker in _URL_SUBSTRING_CAPTCHA_MARKERS):
        return True
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower() == "q":
            continue
        combined = f"{key}={value}".lower()
        if any(marker in combined for marker in _CAPTCHA_MARKERS):
            return True
    return False


def _is_search_results_response(response: Response) -> bool:
    parts = urlsplit(response.url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    return (
        parts.netloc == "www.lazada.sg"
        and query.get("ajax") == "true"
        and "q" in query
        and not 300 <= response.status < 400
    )


def _captcha_action(step: str) -> HumanActionRequired:
    return HumanActionRequired(
        reason="captcha",
        hint=f"Complete the Lazada security check in the browser window, then retry {step}.",
    )


def _login_action(step: str) -> HumanActionRequired:
    return HumanActionRequired(
        reason="login",
        hint=f"Sign in to Lazada SG in the open browser window, then retry {step}.",
    )


async def _detect_captcha(page: Page, *, body_text: str = "") -> bool:
    if _url_has_captcha_marker(page.url) or _text_has_captcha_marker(body_text):
        return True
    return await any_visible(page, _CAPTCHA_SELECTORS)


async def _detect_login_required(page: Page) -> bool:
    url = page.url.lower()
    if "member.lazada.sg/user/login" in url or "/user/login" in url:
        return True
    return await any_visible(page, _LOGIN_SELECTORS)


async def _human_action(page: Page, step: str) -> HumanActionRequired | None:
    if await _detect_captcha(page):
        return _captcha_action(step)
    if await _detect_login_required(page):
        return _login_action(step)
    return None


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    text = str(raw).strip()
    if not _DIGITS_RE.match(text):
        return None
    value = int(text)
    return value if value >= 1 else None


def _extract_bounds(raw: Any) -> tuple[int | None, int | None] | None:
    if not isinstance(raw, Mapping):
        return None
    min_qty = _parse_positive_int(raw.get("min"))
    max_qty = _parse_positive_int(raw.get("max"))
    if min_qty is None and max_qty is None:
        return None
    if min_qty is not None and max_qty is not None and min_qty > max_qty:
        return None
    return (min_qty, max_qty)


def parse_quantity_limit(raw: Any) -> tuple[int | None, int | None]:
    if not isinstance(raw, Mapping):
        return (None, None)
    for key in ("targetLimit", "defaultLimit", "pickerLimit"):
        bounds = _extract_bounds(raw.get(key))
        if bounds is not None:
            return bounds
    return (None, None)


async def _read_pdp_quantity_limit(
    page: Page,
    sku_id: str | None,
) -> tuple[int | None, int | None]:
    raw = await page.evaluate(_PDP_QUANTITY_LIMIT_JS, sku_id)
    return parse_quantity_limit(raw)


def parse_shipping_options(raw: Any) -> tuple[ShippingOption, ...]:
    if not isinstance(raw, list):
        return ()
    options: list[ShippingOption] = []
    for entry in raw:
        if not isinstance(entry, Mapping) or entry.get("dataType") != "delivery":
            continue
        method = sanitize_merchant_text(
            str(entry.get("title") or ""), max_length=MAX_SHORT_MERCHANT_TEXT_LENGTH
        )
        fee_value = entry.get("feeValue")
        if not method or fee_value is None:
            continue
        try:
            fee = sgd_to_cents(fee_value)
        except ValueError:
            continue
        if int(fee) >= 0:
            options.append(ShippingOption(method=method, fee=fee))
    return tuple(options)


async def _read_shipping_options(
    page: Page, sku_id: str | None, *, timeout_s: float
) -> tuple[ShippingOption, ...]:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        raw = await page.evaluate(_PDP_DELIVERY_OPTIONS_JS, sku_id)
        options = parse_shipping_options(raw)
        if options or asyncio.get_running_loop().time() >= deadline:
            return options
        await asyncio.sleep(0.25)


def parse_cart_item(rows: Any, ref: ProductRef) -> tuple[int | None, int | None]:
    """Return the cart quantity of ref and the minimum Lazada says it still misses."""
    for row in rows if isinstance(rows, list) else []:
        for href in row.get("hrefs") or []:
            match = _PDP_LINK_IDS_RE.search(href or "")
            if match is None or match.group(1) != ref.item_id:
                continue
            if ref.variant_id and match.group(2) and match.group(2) != ref.variant_id:
                continue
            minimum = _CART_MIN_QTY_RE.search(str(row.get("text") or ""))
            return (
                _parse_positive_int(row.get("qty")),
                int(minimum.group(1)) if minimum is not None else None,
            )
    return (None, None)


async def _read_cart_item(page: Page, ref: ProductRef) -> tuple[int | None, int | None]:
    # Lazada shows some minimums only here, in a signed-in cart; the product page says 1.
    await page.goto(LAZADA_CART_URL, wait_until="domcontentloaded", timeout=30_000)
    rows = page.locator(".cart-item")
    await rows.first.wait_for(state="visible", timeout=10_000)
    await think(1.0, 2.0)
    return parse_cart_item(await rows.evaluate_all(_CART_ROWS_JS), ref)


async def _set_pdp_quantity(page: Page, qty: int) -> None:
    # Only the probes may fall through to the next control. Once a control has been used the
    # quantity may have changed, and trying another one could add too many items.
    for selector in _QTY_INPUT_SELECTORS:
        locator = page.locator(selector).first
        try:
            usable = await locator.is_visible() and await locator.is_editable()
        except PlaywrightError:
            continue
        if usable:
            await type_like_user(locator, str(qty))
            await locator.press("Enter")
            return

    for selector in _QTY_PLUS_SELECTORS:
        locator = page.locator(selector).first
        try:
            usable = await locator.is_visible()
        except PlaywrightError:
            continue
        if usable:
            for _ in range(qty - 1):
                await locator.click()
                await think(0.2, 0.6)
            return

    raise RuntimeError(f"Could not find Lazada quantity control to set qty={qty}")


class LazadaMerchant:
    id: MerchantId = MerchantId.LAZADA

    def __init__(
        self, *, confirm_timeout_s: float = 6.0, shipping_timeout_s: float = 6.0
    ) -> None:
        self._confirm_timeout_s = confirm_timeout_s
        self._shipping_timeout_s = shipping_timeout_s

    async def search(
        self,
        page: Page,
        query: str,
        max_price: Cents | None = None,
    ) -> list[Product] | HumanActionRequired:
        if not page.url.startswith("https://www.lazada.sg"):
            await page.goto(LAZADA_BASE_URL, wait_until="domcontentloaded", timeout=30_000)
            await think()

        if await _detect_captcha(page):
            return _captcha_action("search")

        search_box = page.locator(_SEARCH_INPUT_SELECTOR).first
        try:
            await search_box.wait_for(state="visible", timeout=10_000)
        except PlaywrightTimeoutError as exc:
            if await _detect_captcha(page):
                return _captcha_action("search")
            raise RuntimeError("Could not find the Lazada search box") from exc

        await type_like_user(search_box, query)
        await think(0.3, 1.0)
        try:
            async with page.expect_response(_is_search_results_response, timeout=20_000) as response_info:
                await search_box.press("Enter")
            response = await response_info.value
        except PlaywrightTimeoutError as exc:
            if await _detect_captcha(page):
                return _captcha_action("search")
            raise RuntimeError("Lazada search results did not load") from exc

        body_text = await response.text()
        if _url_has_captcha_marker(response.url):
            return _captcha_action("search")

        try:
            payload = json.loads(body_text)
        except json.JSONDecodeError as exc:
            if _text_has_captcha_marker(body_text):
                return _captcha_action("search")
            raise RuntimeError(
                f"Lazada search results returned non-JSON (HTTP {response.status})"
            ) from exc

        return parse_search(payload, max_price=max_price)

    async def details(
        self,
        page: Page,
        ref: ProductRef,
    ) -> ProductDetails | HumanActionRequired:
        await page.goto(ref.url(), wait_until="domcontentloaded", timeout=30_000)
        await think(0.5, 1.5)
        if await _detect_captcha(page):
            return _captcha_action("product_details")
        shipping = await _read_shipping_options(
            page, ref.variant_id, timeout_s=self._shipping_timeout_s
        )
        min_qty, max_qty = await _read_pdp_quantity_limit(page, ref.variant_id)
        return ProductDetails(ref=ref, shipping=shipping, min_qty=min_qty, max_qty=max_qty)

    async def add_to_cart(
        self,
        page: Page,
        ref: ProductRef,
        qty: int,
    ) -> AddResult:
        if ref.merchant is not MerchantId.LAZADA:
            raise ValueError(f"LazadaMerchant cannot handle {ref.merchant.value}")

        await page.goto(ref.url(), wait_until="domcontentloaded", timeout=30_000)
        await think()

        if (action := await _human_action(page, "add_to_cart")) is not None:
            return action

        min_qty, max_qty = await _read_pdp_quantity_limit(page, ref.variant_id)
        if (min_qty is not None and qty < min_qty) or (max_qty is not None and qty > max_qty):
            return QuantityNotAllowed(
                ref=ref,
                requested=qty,
                min_qty=min_qty,
                max_qty=max_qty,
            )

        if qty > 1:
            await _set_pdp_quantity(page, qty)
            await think(0.5, 1.5)

        clicked = await click_first_visible(page, _ADD_TO_CART_SELECTORS, timeout_ms=10_000)
        if not clicked:
            if (action := await _human_action(page, "add_to_cart")) is not None:
                return action
            raise RuntimeError(f"Could not find Add to Cart button on {ref.url()}")

        confirmed = False
        deadline = asyncio.get_running_loop().time() + self._confirm_timeout_s
        while not confirmed and asyncio.get_running_loop().time() < deadline:
            if (action := await _human_action(page, "add_to_cart")) is not None:
                return action
            confirmed = await any_visible(page, _CART_SUCCESS_SELECTORS)
            if not confirmed:
                await asyncio.sleep(0.3)

        if not confirmed and (action := await _human_action(page, "add_to_cart")) is not None:
            return action
        try:
            cart_qty, unmet_min_qty = await _read_cart_item(page, ref)
        except PlaywrightError as exc:
            logger.warning(
                "Cart read failed after clicking Add to Cart for %s: %s",
                ref.encode(),
                exc,
            )
            return Added(ref=ref, qty=qty, confirmed=False)
        return Added(
            ref=ref,
            qty=qty,
            confirmed=confirmed,
            cart_qty=cart_qty,
            unmet_min_qty=unmet_min_qty,
        )

    async def open_checkout(
        self,
        page: Page,
        expected: Sequence[tuple[ProductRef, int]],
    ) -> CheckoutResult:
        if not expected:
            return CheckoutBlocked(
                reason="empty_cart",
                detail="No items have been added by the agent in this session.",
            )

        await page.goto(LAZADA_CART_URL, wait_until="domcontentloaded", timeout=30_000)
        await think()

        if (action := await _human_action(page, "checkout")) is not None:
            return action

        body_preview = (await page.locator("body").inner_text(timeout=5_000))[:1000]
        if any(marker in body_preview for marker in _EMPTY_CART_MARKERS):
            if "Sign in" in body_preview or "Login" in body_preview:
                return _login_action("checkout")
            return CheckoutBlocked(
                reason="empty_cart",
                detail="Lazada cart is empty.",
            )

        selection_result = await self._select_only_expected_cart_items(page, expected)
        if selection_result is not None:
            return selection_result

        await think(0.5, 1.5)
        proceeded = await click_first_visible(
            page,
            _UNVERIFIED_CHECKOUT_BUTTON_SELECTORS,
            timeout_ms=8_000,
        )
        if not proceeded:
            return CheckoutBlocked(
                reason="unreadable_total",
                detail="Could not locate the Proceed to Checkout button on Lazada cart.",
            )

        await think(2.0, 4.0)

        if (action := await _human_action(page, "checkout")) is not None:
            return action

        total = await self._read_checkout_total(page)
        if total is None:
            return CheckoutBlocked(
                reason="unreadable_total",
                detail="Could not read a unique grand total from Lazada order summary.",
            )

        return CheckoutOpened(total=total)

    async def _select_only_expected_cart_items(
        self,
        page: Page,
        expected: Sequence[tuple[ProductRef, int]],
    ) -> CheckoutBlocked | HumanActionRequired | None:
        expected_ids = {ref.item_id for ref, _ in expected}

        row_selector: str | None = None
        for candidate in _UNVERIFIED_CART_ITEM_SELECTORS:
            if await page.locator(candidate).count() > 0:
                row_selector = candidate
                break

        if row_selector is None:
            return CheckoutBlocked(
                reason="unexpected_cart_items",
                detail="Could not inspect Lazada cart item rows to verify agent-added items.",
            )

        rows = page.locator(row_selector)
        row_count = await rows.count()
        if row_count == 0:
            return CheckoutBlocked(
                reason="empty_cart",
                detail="No cart items found on Lazada cart page.",
            )

        matched_expected: set[str] = set()
        for idx in range(row_count):
            row = rows.nth(idx)
            checkbox = row.locator('input[type="checkbox"]').first
            if await checkbox.count() == 0:
                return CheckoutBlocked(
                    reason="unexpected_cart_items",
                    detail="Cart row is missing a selectable checkbox; refusing to check out blindly.",
                )

            links = await row.locator("a[href]").evaluate_all(
                "els => els.map(e => e.getAttribute('href') || '')"
            )
            row_item_id: str | None = None
            for href in links:
                match = _PDP_LINK_IDS_RE.search(href)
                if match is not None:
                    row_item_id = match.group(1)
                    break

            if row_item_id is None:
                return CheckoutBlocked(
                    reason="unexpected_cart_items",
                    detail="Unable to identify a cart item's product ID; refusing to check out.",
                )

            should_check = row_item_id in expected_ids
            if should_check:
                matched_expected.add(row_item_id)

            is_checked = await checkbox.is_checked()
            if should_check != is_checked:
                await checkbox.click()
                await think(0.3, 0.9)

            if await checkbox.is_checked() != should_check:
                if (action := await _human_action(page, "checkout")) is not None:
                    return action
                return CheckoutBlocked(
                    reason="unexpected_cart_items",
                    detail="Failed to isolate only agent-added items in the Lazada cart.",
                )

        missing = expected_ids - matched_expected
        if missing:
            return CheckoutBlocked(
                reason="unexpected_cart_items",
                detail=f"Expected agent-added item(s) missing from cart: {', '.join(sorted(missing))}",
            )

        return None

    async def _read_checkout_total(self, page: Page) -> Cents | None:
        candidate_texts: list[str] = []
        for selector in _UNVERIFIED_ORDER_TOTAL_SELECTORS:
            locator = page.locator(selector)
            count = await locator.count()
            for idx in range(count):
                item = locator.nth(idx)
                try:
                    if await item.is_visible():
                        text = (await item.inner_text()).strip()
                        if text:
                            candidate_texts.append(text)
                except PlaywrightError:
                    # The unread text could be a second, conflicting total.
                    return None
        return parse_checkout_total_candidates(candidate_texts)
