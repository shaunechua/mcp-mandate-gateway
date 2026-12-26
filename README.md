# Mandate Gateway

Mandate Gateway is an MCP stdio server that lets an AI agent shop within a spending limit you sign. You confirm the order total in the browser. The gateway checks the mandate and shows you a one-time card.

The gateway defaults to [mock mode](#mock-mode), which simulates the budget and card locally. Live mode uses testnet XSGD on Avalanche Fuji. Live card issuance is unavailable because the StraitsX sandbox endpoint `card.straitsx.ai` went offline after the hackathon.

## Architecture

The main flow between the four actors described in [Trust model](#trust-model):

```mermaid
sequenceDiagram
    actor Shopper
    participant Agent as Agent (MCP host)
    participant Gateway as Mandate Gateway
    participant Merchant

    Shopper->>Gateway: Sign a spending mandate (CLI)
    Shopper->>Agent: Ask it to shop
    Agent->>Gateway: search, add_to_cart
    Gateway->>Merchant: Search and add items in headed Edge
    Gateway-->>Agent: Sanitized results
    Agent->>Gateway: request_card(shop, amount)
    Gateway->>Gateway: Check the mandate
    Gateway->>Shopper: Show the confirm page in headed Edge
    Shopper->>Merchant: Open checkout and read the total
    Shopper->>Gateway: Enter the total and approve
    Gateway->>Gateway: Check the mandate again and issue a card
    Gateway->>Shopper: Show the card in a new browser tab
    Gateway-->>Agent: ready_for_human_review
    Shopper->>Merchant: Review the order
```

## Trust model

The system has four actors:

- **Shopper** holds the treasury key (`WALLET_PRIVATE_KEY` in `.env`), signs EIP-712 spending mandates through the CLI, logs into the merchant site in the headed browser window, confirms the total of each card request, types the card into the shop's checkout, and clicks **Place Order**.
- **Agent** is any MCP host model (Claude Code or Copilot CLI). It calls only `search`, `product_details`, `add_to_cart`, `clear_cart`, `request_card`, `checkout`, and `status`. It never receives private keys, card PAN, CVV, `card_html`, or `card_opaque_id`.
- **Mandate Gateway (`mandate-gateway serve`)** owns the headed Microsoft Edge profile, verifies the mandate signature against `MANDATE_GATEWAY_TREASURY`, enforces spending policy, holds the disposable agent wallet key, issues the card, displays `card_html` in a fresh blank browser tab with `set_content`, and writes a hash-chained audit log.
- **Merchant** is the shopping site. `request_card` works for any shop that the mandate lists. `search`, `product_details`, `add_to_cart`, and `checkout` support only Lazada SG (`MerchantId.LAZADA`). Product titles, seller names, and page text are treated as untrusted data and sanitized before returning to the model.

### Key separation rules

1. `mandate-gateway serve` never reads `.env` and refuses to start if `WALLET_PRIVATE_KEY` is present in its environment.
2. The CLI reads `WALLET_PRIVATE_KEY` from `.env` to sign mandates. Only `live` mode transfers XSGD.
3. State lives outside the repository under `MANDATE_GATEWAY_HOME` (default `~/.mandate-gateway`), away from the host agent's working directory.
4. Never register raw StraitsX card MCP servers (`straitsx-card-sandbox` or `straitsx-card-prod`) alongside `mandate-gateway`. Registering them lets the agent bypass the mandate and mint cards directly.

### How the mandate and the card limit spending

Both modes check the same spending limits. Mock mode deducts each card's value from a local budget. This example shows how live mode funds and spends the same budget on Fuji.

```text
Treasury wallet
   │  mandate create: the shopper signs the rules and moves S$10 XSGD into the disposable wallet
   ▼
Layer 1, the pool (the mandate): S$10 budget, S$10 per purchase, Lazada, 4 hours
   │  request_card: the shopper confirms the total and the gateway issues one card from the pool
   ▼
Layer 2, the slice (one card): for example S$8, usable once
   │  Lazada charges the card
   ▼
StraitsX approves or declines the charge
```

The two layers are checked at different times:

| Limit | Checked by | When |
|---|---|---|
| Mandate signature, expiry, and allowed shops | Gateway (`policy.authorize`) | Before the gateway issues a card |
| Per-purchase cap | Gateway | Before the gateway issues a card |
| Budget | Gateway, and the disposable wallet, which holds only the budget in XSGD | Before the gateway issues a card |
| Card amount | StraitsX | On every charge |

The gateway is not in the payment path. When the merchant charges the card, the request goes through the card network to StraitsX, so after the gateway issues a card, only the card's own limit applies. A sandbox card has one limit, its amount. For that reason the shopper confirms the real order total before `request_card` issues a card. The gateway sizes the card to that total, rounded up to whole SGD with a S$5 minimum. For example, a S$7.89 order gets a S$8 card.

The card itself is not locked to a shop. The gateway checks the shop name that the agent gives against the mandate, and the shopper decides where to type the card.

## Setup

### Prerequisites

- Python 3.12 or later and `uv`.
- Microsoft Edge installed.
- For `live` mode only: an Avalanche Fuji treasury wallet with testnet XSGD (`0xd769410dc8772695A7f55a304d2125320A65c2a5`) and testnet AVAX for gas.

### Install dependencies

```powershell
uv sync
```

### Configure the treasury wallet

Both modes need a local treasury key to sign mandates. For the demo, generate an unfunded wallet:

```powershell
uv run mandate-gateway new-wallet
```

Copy the printed `WALLET_ADDRESS` and `WALLET_PRIVATE_KEY` lines into `.env` in the repository root. Only the CLI reads this file.

In `live` mode, ERC-20 transfers and EIP-3009 sweeps require Fuji AVAX for gas. Fund the treasury address at the [Avalanche Fuji faucet](https://core.app/tools/testnet-faucet/?subnet=c&token=c).

### Register the MCP server

Copy the example config to `.mcp.json`.

```powershell
Copy-Item .mcp.json.example .mcp.json
```

The config registers `mandate-gateway serve` for Copilot CLI and Claude Code. In `.mcp.json`, set `MANDATE_GATEWAY_TREASURY` to the public `WALLET_ADDRESS` from `.env`.

`.mcp.json` is a workspace config, so each host loads the server only after you trust this repository:

- **Copilot CLI** skips `.mcp.json` until the folder is trusted. Accept the folder-trust prompt when you start a session here, or add the repository path to `trustedFolders` in `~/.copilot/config.json`. If `mandate-gateway` is missing from `/mcp list`, run `copilot mcp list` in a shell; it prints a warning when it skips an untrusted folder. Then run `/mcp reload` or start a new session.
- **Claude Code** asks you to approve project-scoped servers from `.mcp.json` the first time it loads them.

## Demo flow

### 1. Create a disposable agent mandate

```powershell
uv run mandate-gateway mandate create --budget 10 --per-purchase 10 --ttl-hours 4
```

The CLI creates an agent wallet and signs the mandate locally with your treasury key. It saves the mandate under `~/.mandate-gateway/mandates/<agent_address>.json`. In `live` mode it also transfers the budget to the wallet on Fuji. If funding fails, the mandate stays saved.

The mandate allows only `lazada.sg` by default. Pass `--shops` to allow other shops, including their subdomains:

```powershell
uv run mandate-gateway mandate create --budget 10 --per-purchase 10 --ttl-hours 4 --shops lazada.sg,shopee.sg
```

`--shops any` allows every shop. Mandates that were signed before `--shops` existed can still be revoked and swept, but they no longer allow a purchase. Create a new one with `--replace`.

Pass `--replace` to revoke an existing active mandate while keeping its key file on disk for sweeping.

### 2. Inspect status

```powershell
uv run mandate-gateway status
uv run mandate-gateway mandate show
```

`status` shows the mode, active mandate, and remaining budget. `mandate show` lists all saved mandates. In live mode, `uv run mandate-gateway probe` checks Fuji balances and requests an unsigned HTTP 402 payment challenge from StraitsX.

### 3. Shop through your MCP host

Ask your MCP host agent to shop. Example prompt:

> Find roasted chestnuts under S$10, add one pack to the cart, and request a card for it.

The server executes these steps:

1. `search(query="roasted chestnuts", max_price_sgd=10)` types the query into the merchant's search box in headed Edge, reads the results JSON the page loads itself, and returns sanitized titles, SGD prices, and `product_ref` values. All browser steps pause, type, and scroll at a human pace, so each tool call takes a few seconds.
2. `product_details(product_ref=...)` opens the product page and returns the shipping fees and quantity limits, so the agent can compare the price with shipping before it recommends an item. RedMart items don't list a fee.
3. `add_to_cart(product_ref=..., qty=1)` opens the product page, clicks **Add to Cart**, and reads the item's row in the cart. It returns the total quantity in the cart, or `below_minimum` if Lazada requires more. Lazada shows some minimums only in a signed-in cart. If you are logged out, the tool returns `human_action_required` with reason `login`. Sign in directly inside the open Edge window, then retry `add_to_cart`.
4. `request_card(shop="lazada.sg", amount_sgd=8)` checks the mandate and opens a confirm page in Edge. Use the link on that page to open the shop, go to its checkout, and read the final total with shipping. Enter that total and click **Approve**. The server checks the mandate again, mints one card between S$5 and S$30, opens it in a new tab, and returns `ready_for_human_review`. **Decline**, or closing the tab, issues nothing. If you take longer than 25 seconds, the tool returns `awaiting_confirmation` and the agent calls it again. The page stays open for 10 minutes.
5. Check the items in the shop's checkout. With a card that can pay a real merchant, type the card in and click **Place Order** yourself. Sandbox and mock cards can't pay a real merchant, so with them the demo ends at this review.

For another shop, add the item to its cart yourself and ask the agent for a card, for example "request a S$8 card for shopee.sg".

`checkout(confirm_under_sgd=10)` is the older way to pay on Lazada. It selects the agent-added items in the Lazada cart and reads the total from the page. It stays as a fallback until `request_card` passes a rehearsal on a signed-in account.

### 4. Revoke the mandate and verify the audit log

```powershell
uv run mandate-gateway mandate revoke
uv run mandate-gateway audit verify
```

`mandate revoke` records the revocation in `audit.jsonl`. In `live` mode it also returns unspent XSGD to the treasury.

## Mock mode

The CLI and MCP server default to `mock`. To use `live` mode, set `MANDATE_GATEWAY_MODE=live` in both the CLI environment and the MCP server config. `probe` requires live mode.

Mock mode starts with the amount you set with `--budget`. Each `DEMO MOCK CARD` deducts its full value, even if you never use it. No funds move on Fuji. Search and cart actions use the merchant's website.

## Verification commands

Run unit tests (offline, no live network calls):

```powershell
uv run pytest
```

Run the MCP check against Lazada in Edge with mock payments and a throwaway treasury address:

```powershell
uv run python scripts/live_mcp_check.py
```

## Limitations

- StraitsX sandbox cards are issued on Avalanche Fuji testnet and cannot pay real merchants.
- Headed browser to avoid getting flagged.
- `request_card` does not see the cart. The shopper is the only check on which items are bought.
- The Lazada cart and total selectors that `checkout` uses remain unverified until an operator logs in and rehearses it.
- The card issuer enforces only the card amount.

(Submission for StraitsX Hackathon)
