"""Pure HTML renderer for the human payment confirmation tab."""

from __future__ import annotations

import html

from mandate_gateway.domain import Cents, MIN_CARD_CENTS, ShopHost, format_sgd


def _shop_checkout_url(shop: ShopHost) -> str:
    if shop == ShopHost("lazada.sg"):
        return "https://cart.lazada.sg/cart"
    return f"https://{shop}/"


def render_confirm_page(
    *,
    shop: ShopHost,
    requested: Cents,
    per_purchase_cap: Cents,
    balance: Cents,
) -> str:
    max_cents = Cents(min(int(per_purchase_cap), int(balance)))
    safe_shop = html.escape(shop, quote=True)
    safe_url = html.escape(_shop_checkout_url(shop), quote=True)
    safe_requested = html.escape(format_sgd(requested), quote=True)
    safe_cap = html.escape(format_sgd(per_purchase_cap), quote=True)
    safe_balance = html.escape(format_sgd(balance), quote=True)
    safe_max = html.escape(format_sgd(max_cents), quote=True)
    safe_min_card = html.escape(format_sgd(MIN_CARD_CENTS), quote=True)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Confirm card for {safe_shop}</title>
<style>
  body {{
    font-family: system-ui, -apple-system, sans-serif;
    background: #0f172a;
    color: #f8fafc;
    margin: 0;
    padding: 2rem;
    line-height: 1.5;
  }}
  .panel {{
    max-width: 520px;
    margin: 0 auto;
    background: #1e293b;
    border: 1px solid #334155;
    border-radius: 12px;
    padding: 1.75rem;
  }}
  .shop-badge {{
    display: inline-block;
    background: #0ea5e9;
    color: #082f49;
    font-weight: 700;
    font-size: 1.35rem;
    padding: 0.35rem 0.75rem;
    border-radius: 8px;
    margin: 0.25rem 0 1rem;
    word-break: break-all;
  }}
  h1 {{ margin: 0 0 0.25rem; font-size: 1.1rem; color: #94a3b8; font-weight: 600; }}
  .stats {{
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 0.75rem;
    margin: 1rem 0 1.25rem;
  }}
  .stat {{
    background: #0f172a;
    border: 1px solid #334155;
    border-radius: 8px;
    padding: 0.75rem;
  }}
  .stat-label {{ font-size: 0.75rem; color: #94a3b8; display: block; }}
  .stat-value {{ font-size: 1.05rem; font-weight: 700; }}
  .instructions {{
    background: #0f172a;
    border-left: 4px solid #f59e0b;
    padding: 0.75rem 1rem;
    border-radius: 4px;
    margin: 1rem 0;
    font-size: 0.95rem;
  }}
  .note {{ color: #cbd5e1; font-size: 0.875rem; margin: 0.75rem 0 1.25rem; }}
  .shop-link {{
    display: inline-block;
    color: #38bdf8;
    font-weight: 600;
    margin-bottom: 1.25rem;
  }}
  label {{ display: block; font-weight: 600; margin-bottom: 0.4rem; }}
  input[type="number"] {{
    width: 100%;
    box-sizing: border-box;
    padding: 0.65rem 0.75rem;
    font-size: 1.15rem;
    border-radius: 8px;
    border: 1px solid #475569;
    background: #0f172a;
    color: #f8fafc;
    margin-bottom: 1.25rem;
  }}
  .actions {{ display: flex; gap: 0.75rem; }}
  button {{
    flex: 1;
    padding: 0.75rem 1rem;
    font-size: 1rem;
    font-weight: 700;
    border-radius: 8px;
    border: none;
    cursor: pointer;
  }}
  #approve {{ background: #22c55e; color: #052e16; }}
  #decline {{ background: #475569; color: #f8fafc; }}
</style>
</head>
<body>
<main class="panel">
  <h1>Confirm One-Time Card Request</h1>
  <div class="shop-badge">{safe_shop}</div>

  <div class="stats">
    <div class="stat">
      <span class="stat-label">Agent requested</span>
      <span class="stat-value">S${safe_requested}</span>
    </div>
    <div class="stat">
      <span class="stat-label">Per-purchase cap</span>
      <span class="stat-value">S${safe_cap}</span>
    </div>
    <div class="stat">
      <span class="stat-label">Wallet balance</span>
      <span class="stat-value">S${safe_balance}</span>
    </div>
  </div>

  <p class="instructions">
    Open <strong>{safe_shop}</strong>'s checkout, read the final total including shipping,
    and enter that exact SGD amount below before approving.
  </p>

  <a id="shop-link" class="shop-link" href="{safe_url}" target="_blank" rel="noopener">
    Open {safe_shop} in a new tab
  </a>

  <p class="note">
    The issued card is rounded up to whole SGD with a S${safe_min_card} minimum.
  </p>

  <form id="confirm-form">
    <label for="amount">Final checkout total (SGD)</label>
    <input
      id="amount"
      name="amount"
      type="number"
      step="0.01"
      min="0.01"
      max="{safe_max}"
      value="{safe_requested}"
      required
      autofocus
    >
    <div class="actions">
      <button id="approve" type="submit">Approve</button>
      <button id="decline" type="button">Decline</button>
    </div>
  </form>
</main>
<script>
const form = document.getElementById("confirm-form");
const amountInput = document.getElementById("amount");
const approveBtn = document.getElementById("approve");
const declineBtn = document.getElementById("decline");
let answered = false;

function submitAnswer(value) {{
  if (answered) return;
  answered = true;
  approveBtn.disabled = true;
  declineBtn.disabled = true;
  window.gatewayAnswer(value);
}}

form.addEventListener("submit", (event) => {{
  event.preventDefault();
  submitAnswer(amountInput.value);
}});

declineBtn.addEventListener("click", () => {{
  submitAnswer(null);
}});
</script>
</body>
</html>
"""
