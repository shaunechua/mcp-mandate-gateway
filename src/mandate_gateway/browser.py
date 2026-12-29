"""Headed persistent Playwright browser session for merchant automation and card display."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright
from playwright.async_api import Error as PlaywrightError

from mandate_gateway.domain import MerchantId

DEFAULT_BROWSER_CHANNEL = "msedge"

logger = logging.getLogger(__name__)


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
        self._reserved_pages: set[Page] = set()
        self._launch_lock = asyncio.Lock()

    def _handle_context_closed(self) -> None:
        self._context = None
        self._pages.clear()
        self._reserved_pages.clear()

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
                no_viewport=True,
            )
            context.on("close", lambda _ctx: self._handle_context_closed())
            self._context = context
            return context

    async def page_for(self, merchant: MerchantId) -> Page:
        context = await self._ensure_context()
        existing = self._pages.get(merchant)
        if existing is not None and not existing.is_closed():
            return existing

        assigned = set(self._pages.values()) | self._reserved_pages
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

    async def ask_amount(self, html: str, *, timeout_s: float) -> str | None:
        context = await self._ensure_context()
        tab = await context.new_page()
        self._reserved_pages.add(tab)
        answer: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

        def settle(value: object) -> None:
            if answer.done():
                return
            answer.set_result(None if value is None else str(value))

        def on_closed(_target: object) -> None:
            settle(None)

        tab.on("close", on_closed)
        context.on("close", on_closed)
        try:
            await tab.expose_function("gatewayAnswer", settle)
            await tab.set_content(html, wait_until="domcontentloaded")
            await tab.bring_to_front()
            return await asyncio.wait_for(answer, timeout=timeout_s)
        except TimeoutError:
            raise
        except Exception:
            if answer.done() and not answer.cancelled():
                return answer.result()
            raise
        finally:
            context.remove_listener("close", on_closed)
            self._reserved_pages.discard(tab)
            if not tab.is_closed():
                try:
                    await tab.close()
                except Exception:
                    # Raising here would discard the amount the human just confirmed.
                    logger.exception("Could not close the confirmation tab")

    async def show_card(self, card_html: str) -> None:
        for attempt in range(2):
            try:
                context = await self._ensure_context()
                tab = await context.new_page()
                self._reserved_pages.add(tab)
                tab.on("close", lambda _p, page=tab: self._reserved_pages.discard(page))
                await tab.set_content(card_html, wait_until="domcontentloaded")
                await tab.bring_to_front()
                return
            except PlaywrightError:
                if attempt == 1:
                    raise
                logger.warning("Browser context failed during show_card; relaunching browser")
                await self.close()

    async def close(self) -> None:
        async with self._launch_lock:
            context = self._context
            playwright = self._playwright
            self._context = None
            self._playwright = None
            self._pages.clear()
            self._reserved_pages.clear()
        if context is not None:
            try:
                await context.close()
            except Exception:
                # Playwright must still be stopped, or its driver process outlives the server.
                logger.exception("Could not close the browser context")
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                logger.exception("Could not stop Playwright")
