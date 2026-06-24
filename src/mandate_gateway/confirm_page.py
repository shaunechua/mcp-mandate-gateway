"""Pure HTML renderer for the human payment confirmation tab."""

from __future__ import annotations

import html

from mandate_gateway.brand import BRAND_CSS, LOGO_SVG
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
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Confirm card for {safe_shop}</title>
<style>{BRAND_CSS}
  main {{
    flex: 1; padding: 1.25rem 0;
    display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: clamp(2rem, 6vw, 5.5rem); align-items: center;
  }}
  h1 {{
    margin: 0; font-size: clamp(2.1rem, 4.2vw, 3.4rem); line-height: 1.12; letter-spacing: -.02em;
    font-family: "Red Hat Display", "Hanken Grotesk", "Segoe UI Variable Display", "Segoe UI", sans-serif;
  }}
  h1 span {{ display: block; color: var(--green); overflow-wrap: anywhere; }}
  .rule {{ width: 4.5rem; height: 3px; margin: 1.5rem 0 1.25rem; background: var(--gold); }}
  .lead {{ margin: 0; max-width: 27rem; color: var(--mint); }}

  .cards {{ position: relative; width: min(100%, 21rem); aspect-ratio: 1.62; margin: 4.25rem 0 0; }}
  .cards div {{ position: absolute; inset: 0; border-radius: 16px; background: var(--green); }}
  .cards .back {{ opacity: .13; transform: translate(4.2rem, -2.7rem); }}
  .cards .mid {{ opacity: .3; transform: translate(2.1rem, -1.35rem); }}
  .cards .front {{
    display: flex; flex-direction: column; justify-content: space-between;
    padding: 1.25rem 1.4rem; color: var(--ink); box-shadow: 0 18px 40px rgba(0, 0, 0, .28);
  }}
  .card-amount {{ font-size: 2.35rem; font-weight: 800; line-height: 1; letter-spacing: -.02em; }}
  .card-foot {{ display: flex; justify-content: space-between; gap: 1rem; font-size: .8rem; font-weight: 700; }}
  .card-foot span:first-child {{ flex: none; }}
  .card-foot span:last-child {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}

  .cards .front.bad {{ background: var(--muted); }}

  .panel {{ padding: 1.6rem 2rem; border-radius: 20px; background: var(--ink); }}
  .step {{ display: grid; grid-template-columns: 2.5rem 1fr; }}
  .step + .step {{ margin-top: 1.25rem; padding-top: 1.25rem; border-top: 1px solid var(--line); }}
  .num {{ color: var(--green); font-size: 1.1rem; font-weight: 700; }}
  .step strong, .step label {{ display: block; font-size: 1.1rem; font-weight: 700; }}
  .step p {{ margin: .2rem 0 .9rem; color: var(--mint); font-size: .92rem; }}

  .pill {{
    display: inline-block; padding: .7rem 1.35rem; border: 1px solid transparent; border-radius: 9999px;
    font: inherit; font-weight: 700; text-decoration: none; cursor: pointer;
  }}
  .outline {{ border-color: var(--green); background: transparent; color: var(--green); }}
  .outline:hover {{ background: rgba(0, 211, 126, .12); }}
  .solid {{ flex: 1; background: var(--green); color: var(--ink); }}
  .solid:hover {{ background: #2bfda8; }}
  .quiet {{ border-color: var(--line); background: transparent; color: var(--mint); }}
  .quiet:hover {{ border-color: var(--muted); }}
  .pill:disabled {{ opacity: .45; cursor: not-allowed; }}
  .pill:focus-visible {{ outline: 3px solid var(--gold); outline-offset: 3px; }}

  .amount {{
    display: flex; align-items: center; padding: 0 1.1rem;
    border: 2px solid var(--line); border-radius: 14px; background: var(--teal);
    font-size: 1.75rem; font-weight: 700;
  }}
  .amount:focus-within {{ border-color: var(--green); }}
  .amount span {{ color: var(--muted); }}
  .amount input {{
    flex: 1; min-width: 0; padding: .7rem .5rem; border: 0; outline: 0;
    background: transparent; color: #fff; font: inherit; appearance: textfield;
  }}
  .amount input::-webkit-inner-spin-button {{ appearance: none; }}
  #hint {{ min-height: 1.4em; margin: .6rem 0 0; color: var(--muted); font-size: .86rem; }}
  #hint.bad {{ color: var(--coral); font-weight: 700; }}
  .actions {{ display: flex; gap: .75rem; margin-top: 1.1rem; }}

  .limits {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: .75rem; margin: 1.1rem 0 0; }}
  .limits div {{ padding: .65rem .9rem; border-radius: 12px; background: var(--teal); }}
  .limits dt {{ color: var(--muted); font-size: .76rem; }}
  .limits dd {{ margin: 0; font-size: 1.05rem; font-weight: 700; }}

  @media (max-width: 860px) {{
    main {{ grid-template-columns: minmax(0, 1fr); padding: 2rem 0; }}
    .cards {{ display: none; }}
  }}
  @media (max-width: 480px) {{
    .panel {{ padding: 1.35rem; }}
    .actions {{ flex-direction: column-reverse; }}
  }}
</style>
</head>
<body>
<header>
  <span class="logo">{LOGO_SVG}</span>
  <span class="kicker">Your approval needed</span>
</header>
<main>
  <section>
    <h1>One-time card for <span>{safe_shop}</span></h1>
    <div class="rule"></div>
    <p class="lead">Your agent asked for this card. Approve the real total to issue.</p>
    <div class="cards" aria-hidden="true">
      <div class="back"></div>
      <div class="mid"></div>
      <div class="front" id="card">
        <span class="chip"></span>
        <span class="card-amount" id="card-amount"></span>
        <span class="card-foot"><span>One-time card</span><span>{safe_shop}</span></span>
      </div>
    </div>
  </section>

  <form id="confirm-form" class="panel">
    <div class="step">
      <span class="num">01</span>
      <div>
        <strong>Find the final total</strong>
        <p>Go to the shop's checkout and read the total, including shipping.</p>
        <a class="pill outline" href="{safe_url}" target="_blank" rel="noopener">Open {safe_shop} in a new tab</a>
      </div>
    </div>
    <div class="step">
      <span class="num">02</span>
      <div>
        <label for="amount">Enter that total</label>
        <p>We filled in your agent's estimate. Replace it with the real total.</p>
        <div class="amount">
          <span>S$</span>
          <input id="amount" name="amount" type="number" inputmode="decimal" step="0.01" min="0.01"
            max="{safe_max}" value="{safe_requested}" aria-describedby="hint" required autofocus>
        </div>
        <p id="hint" aria-live="polite">Cards are whole dollars, S${safe_min_card} or more.</p>
      </div>
    </div>
    <div class="actions">
      <button id="decline" class="pill quiet" type="button">Decline</button>
      <button id="approve" class="pill solid" type="submit">Approve</button>
    </div>
    <dl class="limits">
      <div><dt>Agent's estimate</dt><dd>S${safe_requested}</dd></div>
      <div><dt>Limit per purchase</dt><dd>S${safe_cap}</dd></div>
      <div><dt>Wallet balance</dt><dd>S${safe_balance}</dd></div>
    </dl>
  </form>
</main>
<script>
const MIN_CARD = {int(MIN_CARD_CENTS)};
const MAX_CARD = {int(max_cents)};
const form = document.getElementById("confirm-form");
const amountInput = document.getElementById("amount");
const card = document.getElementById("card");
const cardAmount = document.getElementById("card-amount");
const hint = document.getElementById("hint");
const approveBtn = document.getElementById("approve");
const declineBtn = document.getElementById("decline");
const defaultHint = hint.textContent;
let answered = false;

const sgd = (cents) => "S$" + (cents / 100).toFixed(2);

function preview() {{
  const cents = Math.round(Number(amountInput.value) * 100);
  const size = Math.max(MIN_CARD, Math.ceil(cents / 100) * 100);
  const tooMuch = cents > 0 && size > MAX_CARD;
  cardAmount.textContent = cents > 0 ? sgd(size) : "S$\u2013";
  approveBtn.textContent = cents > 0 && !tooMuch ? "Approve " + sgd(size) + " card" : "Approve";
  approveBtn.disabled = !(cents > 0) || tooMuch;
  hint.textContent = tooMuch
    ? "This needs a " + sgd(size) + " card, but you can spend at most " + sgd(MAX_CARD) + "."
    : defaultHint;
  hint.classList.toggle("bad", tooMuch);
  card.classList.toggle("bad", tooMuch);
}}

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
amountInput.addEventListener("input", preview);
declineBtn.addEventListener("click", () => submitAnswer(null));
preview();
</script>
</body>
</html>
"""
