"""StraitsX logo and colours shared by the pages the gateway shows the human."""

from __future__ import annotations

from importlib import resources

LOGO_SVG = (
    resources.files("mandate_gateway")
    .joinpath("assets", "straitsx-logo.svg")
    .read_text(encoding="utf-8")
)

BRAND_CSS = """
  :root {
    --teal: #054948; --ink: #04302e; --line: #0b5f5c; --green: #00d37e;
    --mint: #cfe9e2; --muted: #7fb3ab; --gold: #d4a63c; --coral: #e8705a;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; padding: 1.75rem clamp(1.25rem, 5vw, 4.5rem);
    display: flex; flex-direction: column;
    background: var(--teal); color: #fff;
    font: 400 1rem/1.5 "Hanken Grotesk", "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif;
  }
  header, main { width: 100%; max-width: 1120px; margin: 0 auto; }
  header { display: flex; justify-content: space-between; align-items: center; gap: 1rem; }
  .logo { width: 9.5rem; line-height: 0; }
  .kicker { color: var(--green); font-size: .75rem; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; }
  .chip { width: 2.7rem; height: 2rem; border-radius: 6px; background: var(--ink); }
"""
