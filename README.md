# Mandate Gateway

**Update:** The sandbox card-issuing endpoint, `card.straitsx.ai`, was taken offline after the hackathon ended, so live mode no longer works. You can still try the full flow in [mock mode](#mock-mode). mock is now the default mode.

Mandate Gateway is an MCP stdio server that lets an AI agent shop under a human-signed spending mandate and pay on any shop that the mandate allows. It funds a disposable Avalanche Fuji agent wallet with XSGD. When the agent asks for a card, the shopper confirms the real order total in the browser, the gateway mints one StraitsX one-time sandbox card for it, and the shopper places the order.

## Architecture

The main flow between the four actors described in [Trust model](#trust-model):

```mermaid
sequenceDiagram
    actor Shopper
    participant Agent as Agent (MCP host)
    participant Gateway as Mandate Gateway
    participant Merchant

    Shopper->>Gateway: Sign and fund a spending mandate (CLI)
    Shopper->>Agent: Ask it to shop
    Agent->>Gateway: search, add_to_cart
    Gateway->>Merchant: Search and add items in headed Edge
    Gateway-->>Agent: Sanitized results
    Agent->>Gateway: request_card(shop, amount)
    Gateway->>Gateway: Check the mandate
    Gateway->>Shopper: Show the confirm page in headed Edge
    Shopper->>Merchant: Open checkout and read the total
    Shopper->>Gateway: Enter the total and approve
    Gateway->>Gateway: Check the mandate again and issue a StraitsX card
    Gateway->>Shopper: Show the card in a new browser tab
    Gateway-->>Agent: ready_for_human_review
    Shopper->>Merchant: Type in the card and click Place Order
```

## Trust model

The system has four actors:

- **Shopper** holds the treasury key (`WALLET_PRIVATE_KEY` in `.env`), signs EIP-712 spending mandates through the CLI, logs into the merchant site in the headed browser window, confirms the total of each card request, types the card into the shop's checkout, and clicks **Place Order**.
- **Agent** is any MCP host model (Claude Code or Copilot CLI). It calls only `search`, `product_details`, `add_to_cart`, `clear_cart`, `request_card`, `checkout`, and `status`. It never receives private keys, card PAN, CVV, `card_html`, or `card_opaque_id`.
- **Mandate Gateway (`mandate-gateway serve`)** owns the headed Microsoft Edge profile, verifies the mandate signature against `MANDATE_GATEWAY_TREASURY`, enforces spending policy, holds the disposable agent wallet key, issues the card, displays `card_html` in a fresh blank browser tab with `set_content`, and writes a hash-chained audit log.
- **Merchant** is the shopping site. `request_card` works for any shop that the mandate lists. `search`, `product_details`, `add_to_cart`, and `checkout` support only Lazada SG (`MerchantId.LAZADA`). Product titles, seller names, and page text are treated as untrusted data and sanitized before returning to the model.

### Key separation rules

1. `mandate-gateway serve` never reads `.env` and refuses to start if `WALLET_PRIVATE_KEY` is present in its environment.
2. Only human CLI commands (`mandate create` and `mandate revoke`) read `WALLET_PRIVATE_KEY` from `.env` to sign mandates, fund disposable wallets, or sweep unused XSGD back to the treasury.
3. State lives outside the repository under `MANDATE_GATEWAY_HOME` (default `~/.mandate-gateway`), away from the host agent's working directory.
4. Never register raw StraitsX card MCP servers (`straitsx-card-sandbox` or `straitsx-card-prod`) alongside `mandate-gateway`. Registering them lets the agent bypass the mandate and mint cards directly.

### How the mandate and the card limit spending

Spending has two layers. The mandate is a pool of money with rules. Each StraitsX card is one slice that the gateway issues from that pool. The values below come from the demo command `mandate create --budget 10 --per-purchase 10 --ttl-hours 4`.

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
- An Avalanche Fuji treasury wallet with testnet XSGD (`0xd769410dc8772695A7f55a304d2125320A65c2a5`) and testnet AVAX for gas.

### Install dependencies

```powershell
uv sync
```

### Configure the treasury wallet

Create `.env` in the repository root with your treasury key. Only CLI commands read `.env`. The `serve` command never opens it.

```dotenv
WALLET_ADDRESS=0x71D41559B55920603298e74Dd4777eaD1f0Ae03b
WALLET_PRIVATE_KEY=0x...
```

To generate a fresh wallet, run the following command.

```powershell
uv run mandate-gateway new-wallet
```

If your treasury wallet has `0` Fuji AVAX, on-chain ERC-20 `transfer` and EIP-3009 `sweep` transactions fail with a gas error. Fund the treasury address with testnet AVAX from the Avalanche Fuji faucet at `https://core.app/tools/testnet-faucet/?subnet=c&token=c`.

### Register the MCP server

Copy the example config to `.mcp.json`.

```powershell
Copy-Item .mcp.json.example .mcp.json
```

The config registers only `mandate-gateway serve` for Copilot CLI and Claude Code, and passes only the public treasury address through `MANDATE_GATEWAY_TREASURY`. Set that value to your treasury address, and set `MANDATE_GATEWAY_MODE` to `live` or `mock` (see [Mock mode](#mock-mode)).

`.mcp.json` is a workspace config, so each host loads the server only after you trust this repository:

- **Copilot CLI** skips `.mcp.json` until the folder is trusted. Accept the folder-trust prompt when you start a session here, or add the repository path to `trustedFolders` in `~/.copilot/config.json`. If `mandate-gateway` is missing from `/mcp list`, run `copilot mcp list` in a shell; it prints a warning when it skips an untrusted folder. Then run `/mcp reload` or start a new session.
- **Claude Code** asks you to approve project-scoped servers from `.mcp.json` the first time it loads them.

## Demo flow

### 1. Create and fund a disposable agent mandate

```powershell
uv run mandate-gateway mandate create --budget 10 --per-purchase 10 --ttl-hours 4
```

The command generates a new agent EOA, signs the EIP-712 mandate with the treasury key, saves it under `~/.mandate-gateway/mandates/<agent_address>.json`, and transfers the XSGD budget from the treasury. If funding fails for lack of Fuji AVAX, the mandate stays saved and the CLI prints the agent address so you can fund it after adding AVAX.

The mandate allows only `lazada.sg` by default. Pass `--shops` to allow other shops, including their subdomains:

```powershell
uv run mandate-gateway mandate create --budget 10 --per-purchase 10 --ttl-hours 4 --shops lazada.sg,shopee.sg
```

`--shops any` allows every shop. Mandates that were signed before `--shops` existed can still be revoked and swept, but they no longer allow a purchase. Create a new one with `--replace`.

Pass `--replace` to revoke an existing active mandate while keeping its key file on disk for sweeping.

### 2. Inspect status or probe connectivity

```powershell
uv run mandate-gateway status
uv run mandate-gateway mandate show
uv run mandate-gateway probe
```

`probe` sends an unsigned POST to StraitsX `issue_card`, prints the decoded HTTP 402 `PAYMENT-REQUIRED` challenge when reachable, and prints Fuji XSGD and AVAX balances without signing anything.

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

`mandate revoke` marks the mandate revoked first, records the revocation in `audit.jsonl`, and sweeps remaining XSGD back to the treasury through an agent-signed EIP-3009 authorization. Running `mandate revoke` again safely retries the sweep if gas was missing on the first attempt.

## Mock mode

When `card.straitsx.ai` is unreachable or when you want to rehearse the full browser checkout flow without Fuji AVAX or on-chain XSGD, set `MANDATE_GATEWAY_MODE=mock` in the MCP server environment (the default is `live`).

In `mock` mode, `mandate-gateway serve` uses both `MockCardIssuer` and `MockChain`. `MockChain` computes each agent wallet's remaining balance from its signed mandate budget minus `card_amount_cents` of its `card_issued` audit entries, so `request_card` and `checkout` run the exact same policy checks as `live` mode without moving funds. The `status` tool and CLI command report the active `mode`, and issued mock cards display a browser tab with a `DEMO MOCK CARD` banner.

## Verification commands

Run unit tests (offline, no live network calls):

```powershell
uv run pytest
```

Run static type checks on `src`:

```powershell
uv run mypy
```

Run the live merchant MCP stdio check (launches headed Edge through `mandate-gateway serve` with a throwaway treasury address):

```powershell
uv run python scripts/live_mcp_check.py
```

## Known limits

- StraitsX sandbox cards are issued on Avalanche Fuji testnet and cannot pay real merchants.
- Live card issuance requires outbound TCP 443 access to `card.straitsx.ai`.
- Headed browser to avoid getting flagged.
- `request_card` does not see the cart. The shopper is the only check on which items are bought.
- The Lazada cart and total selectors that `checkout` uses remain unverified until an operator logs in and rehearses it.
- The card issuer enforces only the card amount.

(Submission for StraitsX Hackathon)
