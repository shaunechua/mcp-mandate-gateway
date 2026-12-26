"""Shared page-interaction helpers that pace merchant automation like a person using the site."""

from __future__ import annotations

import asyncio
import math
import random
from collections.abc import Sequence

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page

# Multiplier for every pause and typing delay. Tests set it to 0.
PACE = 1.0


async def think(min_s: float = 1.0, max_s: float = 4.0) -> None:
    await asyncio.sleep(random.uniform(min_s, max_s) * PACE)


async def type_like_user(locator: Locator, text: str) -> None:
    await locator.click()
    await locator.press("ControlOrMeta+A")
    await locator.press_sequentially(text, delay=random.uniform(60, 160) * PACE)


async def scroll_to(page: Page, locator: Locator) -> None:
    """Scroll with the mouse wheel in small steps until the element is near mid-screen."""
    box = await locator.bounding_box()
    if box is None:
        return
    viewport_height = await page.evaluate("() => window.innerHeight")
    remaining = box["y"] + box["height"] / 2 - viewport_height / 2
    while abs(remaining) > 80:
        step = math.copysign(min(abs(remaining), random.uniform(200, 450)), remaining)
        await page.mouse.wheel(0, step)
        remaining -= step
        await asyncio.sleep(random.uniform(0.08, 0.25) * PACE)


async def any_visible(page: Page, selectors: Sequence[str]) -> bool:
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if await locator.is_visible():
                return True
        except PlaywrightError:
            continue
    return False


async def click_first_visible(page: Page, selectors: Sequence[str], *, timeout_ms: int = 8000) -> bool:
    deadline = asyncio.get_running_loop().time() + (timeout_ms / 1000)
    while asyncio.get_running_loop().time() < deadline:
        for selector in selectors:
            locator = page.locator(selector).first
            try:
                visible = await locator.is_visible()
            except PlaywrightError:
                continue
            if visible:
                await scroll_to(page, locator)
                await locator.click()
                return True
        await asyncio.sleep(0.25)
    return False
