"""Lazada SG merchant adapter for search, cart addition, and checkout review."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import Page, Response
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from mandate_gateway.domain import (
    AddResult,
    Added,
    Cents,
    CheckoutBlocked,
    CheckoutOpened,
    CheckoutResult,
    HumanActionRequired,
    MerchantId,
    Product,
    ProductRef,
)
from mandate_gateway.merchants._interact import (
    any_visible,
    click_first_visible,
    think,
    type_like_user,
)

LAZADA_BASE_URL = "https://www.lazada.sg/"
LAZADA_CART_URL = "https://cart.lazada.sg/cart"

_DIGITS_RE = re.compile(r"^[0-9]+\Z")
_PRICE_NUMBER_RE = re.compile(r"^(?:S\$|SGD|\$)?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)\Z", re.IGNORECASE)
_INLINE_PRICE_RE = re.compile(r"(?:S\$|SGD|\$)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.IGNORECASE)
_PDP_LINK_IDS_RE = re.compile(r"-i([0-9]+)(?:-s([0-9]+))?\.html", re.IGNORECASE)

_CAPTCHA_MARKERS = (
    "punish",
    "x5sec",
    "baxia",
    "_____tmd_____",
    "rgv587_flag",
)

_URL_SUBSTRING_CAPTCHA_MARKERS = (
    "x5sec",
    "baxia",
    "_____tmd_____",
    "rgv587_flag",
)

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


class LazadaHumanActionError(Exception):
    def __init__(self, action: HumanActionRequired) -> None:
        super().__init__(action.hint)
        self.action = action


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

        product = Product(
            ref=ref,
            title=str(entry.get("name") or ""),
            price=price,
            seller=str(entry.get("sellerName") or ""),
            url=str(entry.get("itemUrl") or ""),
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


async def _set_pdp_quantity(page: Page, qty: int) -> None:
    if qty <= 1:
        return
    for selector in _QTY_INPUT_SELECTORS:
        locator = page.locator(selector).first
        try:
            if await locator.is_visible():
                is_editable = await locator.is_editable()
                if is_editable:
                    await type_like_user(locator, str(qty))
                    await locator.press("Enter")
                    return
        except Exception:
            continue

    for selector in _QTY_PLUS_SELECTORS:
        locator = page.locator(selector).first
        try:
            if await locator.is_visible():
                for _ in range(qty - 1):
                    await locator.click()
                    await think(0.2, 0.6)
                return
        except Exception:
            continue

    raise RuntimeError(f"Could not find Lazada quantity control to set qty={qty}")


class LazadaMerchant:
    id: MerchantId = MerchantId.LAZADA

    def __init__(self, *, confirm_timeout_s: float = 6.0) -> None:
        self._confirm_timeout_s = confirm_timeout_s

    async def search(
        self,
        page: Page,
        query: str,
        max_price: Cents | None = None,
    ) -> list[Product]:
        if not page.url.startswith("https://www.lazada.sg"):
            await page.goto(LAZADA_BASE_URL, wait_until="domcontentloaded", timeout=30_000)
            await think()

        if await _detect_captcha(page):
            raise LazadaHumanActionError(_captcha_action("search"))

        search_box = page.locator(_SEARCH_INPUT_SELECTOR).first
        try:
            await search_box.wait_for(state="visible", timeout=10_000)
        except PlaywrightTimeoutError as exc:
            if await _detect_captcha(page):
                raise LazadaHumanActionError(_captcha_action("search")) from exc
            raise RuntimeError("Could not find the Lazada search box") from exc

        await type_like_user(search_box, query)
        await think(0.3, 1.0)
        try:
            async with page.expect_response(_is_search_results_response, timeout=20_000) as response_info:
                await search_box.press("Enter")
            response = await response_info.value
        except PlaywrightTimeoutError as exc:
            if await _detect_captcha(page):
                raise LazadaHumanActionError(_captcha_action("search")) from exc
            raise RuntimeError("Lazada search results did not load") from exc

        body_text = await response.text()
        if _url_has_captcha_marker(response.url):
            raise LazadaHumanActionError(_captcha_action("search"))

        try:
            payload = json.loads(body_text)
        except json.JSONDecodeError as exc:
            if _text_has_captcha_marker(body_text):
                raise LazadaHumanActionError(_captcha_action("search")) from exc
            raise RuntimeError(
                f"Lazada search results returned non-JSON (HTTP {response.status})"
            ) from exc

        return parse_search(payload, max_price=max_price)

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

        if qty > 1:
            await _set_pdp_quantity(page, qty)
            await think(0.5, 1.5)

        clicked = await click_first_visible(page, _ADD_TO_CART_SELECTORS, timeout_ms=10_000)
        if not clicked:
            if (action := await _human_action(page, "add_to_cart")) is not None:
                return action
            raise RuntimeError(f"Could not find Add to Cart button on {ref.url()}")

        deadline = asyncio.get_running_loop().time() + self._confirm_timeout_s
        while asyncio.get_running_loop().time() < deadline:
            if (action := await _human_action(page, "add_to_cart")) is not None:
                return action
            if await any_visible(page, _CART_SUCCESS_SELECTORS):
                return Added(ref=ref, qty=qty, confirmed=True)
            await asyncio.sleep(0.3)

        if (action := await _human_action(page, "add_to_cart")) is not None:
            return action
        return Added(ref=ref, qty=qty, confirmed=False)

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
        if "You haven't added anything here" in body_preview:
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
    ) -> CheckoutBlocked | None:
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
                except Exception:
                    continue
        if not candidate_texts:
            return None
        return parse_checkout_total_candidates(candidate_texts)
