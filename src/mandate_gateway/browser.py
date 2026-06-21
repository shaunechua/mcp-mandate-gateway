"""Headed persistent Playwright browser session for merchant automation and card display."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from mandate_gateway.domain import MerchantId

DEFAULT_BROWSER_CHANNEL = "msedge"


class BrowserSession:
    def __init__(
        self,
        state_dir: Path,
        *,
        channel: str | None = None,
    ) -> None:
        self._profile_dir = state_dir / "browser-profile"
        resolved = channel or os.environ.get("MANDATE_GATEWAY_BROWSER") or DEFAULT_BROWSER_CHANNEL
        self._channel = resolved.strip()
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._pages: dict[MerchantId, Page] = {}
        self._launch_lock = asyncio.Lock()

    def _handle_context_closed(self) -> None:
        self._context = None
        self._pages.clear()

    async def _ensure_context(self) -> BrowserContext:
        async with self._launch_lock:
            if self._context is not None:
                return self._context
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            self._profile_dir.mkdir(parents=True, exist_ok=True)
            context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                channel=self._channel,
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
                ignore_default_args=["--enable-automation"],
                viewport={"width": 1280, "height": 900},
            )
            context.on("close", lambda _ctx: self._handle_context_closed())
            self._context = context
            return context

    async def page_for(self, merchant: MerchantId) -> Page:
        context = await self._ensure_context()
        existing = self._pages.get(merchant)
        if existing is not None and not existing.is_closed():
            return existing

        assigned = set(self._pages.values())
        reusable = next(
            (
                candidate
                for candidate in context.pages
                if not candidate.is_closed()
                and candidate not in assigned
                and candidate.url in ("about:blank", "")
            ),
            None,
        )
        page = reusable if reusable is not None else await context.new_page()
        self._pages[merchant] = page
        return page

    async def show_card(self, card_html: str) -> None:
        context = await self._ensure_context()
        tab = await context.new_page()
        await tab.set_content(card_html, wait_until="domcontentloaded")
        await tab.bring_to_front()

    async def close(self) -> None:
        async with self._launch_lock:
            context = self._context
            playwright = self._playwright
            self._context = None
            self._playwright = None
            self._pages.clear()
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                pass
