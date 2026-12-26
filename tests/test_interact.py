"""Behavioral tests for shared merchant page-interaction helpers."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Error as PlaywrightError

from mandate_gateway.merchants import _interact


class _FakeMouse:
    def __init__(self) -> None:
        self.deltas: list[float] = []

    async def wheel(self, _dx: float, dy: float) -> None:
        self.deltas.append(dy)


class _FakePage:
    def __init__(self, inner_height: int) -> None:
        self.mouse = _FakeMouse()
        self._inner_height = inner_height

    async def evaluate(self, _script: str) -> int:
        return self._inner_height


class _FakeLocator:
    def __init__(self, y: float, height: float) -> None:
        self._box = {"x": 0.0, "y": y, "width": 100.0, "height": height}

    async def bounding_box(self) -> dict[str, float]:
        return self._box


@pytest.mark.parametrize(("element_y", "expected_direction"), [(2400, 1), (-1500, -1)])
def test_scroll_to_wheels_in_small_steps_until_element_is_mid_screen(
    monkeypatch: pytest.MonkeyPatch, element_y: float, expected_direction: int
) -> None:
    monkeypatch.setattr(_interact, "PACE", 0.0)
    page = _FakePage(inner_height=900)

    asyncio.run(_interact.scroll_to(page, _FakeLocator(y=element_y, height=100)))

    distance_to_center = element_y + 50 - 450
    assert len(page.mouse.deltas) > 1
    assert all(abs(d) <= 450 and d * expected_direction > 0 for d in page.mouse.deltas)
    assert abs(distance_to_center - sum(page.mouse.deltas)) <= 80


def test_click_first_visible_stops_retrying_after_click_fails() -> None:
    page = Mock()
    button = page.locator.return_value.first
    button.is_visible = AsyncMock(return_value=True)
    button.bounding_box = AsyncMock(return_value=None)
    button.click = AsyncMock(side_effect=[PlaywrightError("detached"), None])

    with pytest.raises(PlaywrightError):
        asyncio.run(_interact.click_first_visible(page, ("a", "b"), timeout_ms=200))
    button.click.assert_awaited_once()
