# Mandate Gateway

Mandate Gateway is an MCP stdio server that lets an AI agent shop within a spending limit you sign (a **mandate**). You confirm the order total in the browser, and the gateway checks the mandate and displays a one-time payment card.

The gateway defaults to [mock mode](#mock-mode), which tracks the budget locally and displays a simulated card. Live mode uses testnet XSGD stablecoins on the Avalanche Fuji testnet. Live card issuance is currently unavailable because the StraitsX sandbox endpoint (`card.straitsx.ai`) is offline.

<img src="assets/image.png" alt="Card approval confirmation page in Edge" width="600">

## Architecture

The diagram shows the flow between the four actors in [Trust model](#trust-model):

```mermaid
sequenceDiagram
    actor Shopper
    participant Agent as Agent (MCP host)
    participant Gateway as Mandate Gateway
    participant Merchant

    Shopper->>Gateway: Sign a spending mandate (CLI)
    Shopper->>Agent: Ask it to shop
    Agent->>Gateway: search, product_details, add_to_cart
    Gateway->>Merchant: Search and add items in a visible Edge window
    Gateway-->>Agent: Sanitized results
    Agent->>Gateway: request_card(shop, amount)
    Gateway->>Gateway: Check the mandate
    Gateway->>Shopper: Show the confirm page in Edge
    Shopper->>Merchant: Open checkout and read the total
    Shopper->>Gateway: Enter the total and approve
    Gateway->>Gateway: Check the mandate again and issue a card
    Gateway->>Shopper: Show the card in a new browser tab
    Gateway-->>Agent: ready_for_human_review
    Shopper->>Merchant: Review the order
```

## Trust model

Four actors participate in each shopping session:

- **Shopper** holds the treasury key (`WALLET_PRIVATE_KEY` in `.env`), signs EIP-712 spending mandates through the CLI, logs into the merchant site in the visible browser window, confirms the total of each card request, and handles checkout manually.
- **Agent** is an MCP host model (such as Claude Code or Copilot CLI). Through Mandate Gateway, it can call only `search`, `product_details`, `add_to_cart`, `request_card`, `poll_card_request`, `cancel_card_request`, and `status`, and never receives private keys, card numbers, CVV, card HTML, or card IDs (see [Design and security trade-offs](#design-and-security-trade-offs) for the local host boundary).
- **Mandate Gateway (`mandate-gateway serve`)** owns the browser profile, verifies the mandate signature against `MANDATE_GATEWAY_TREASURY`, enforces spending policy, checks unsettled payments before issuing another card, holds the disposable agent wallet key, issues the card, opens the card HTML in a blank browser tab with no external URL, and writes a hash-chained audit log.
- **Merchant** is the shopping site. `request_card` works for any shop that the mandate lists. `search`, `product_details`, and `add_to_cart` support only Lazada SG. Merchant text fields such as product titles, seller names, and shipping methods are sanitized before returning to the model.

### Key separation rules

1. `mandate-gateway serve` does not read `.env` and refuses to start if `WALLET_PRIVATE_KEY` is set in its environment.
2. The CLI reads `WALLET_PRIVATE_KEY` from `.env` to sign mandates, and in `live` mode to fund and sweep disposable wallets on Fuji.
3. State lives outside the repository under `MANDATE_GATEWAY_HOME` (default `~/.mandate-gateway`), away from the host agent's working directory.
4. Never register StraitsX's own card MCP servers (`straitsx-card-sandbox` or `straitsx-card-prod`) alongside `mandate-gateway`. Registering them lets the agent bypass the mandate and mint cards directly.

### Spending limits

Both `mock` and `live` modes enforce the same two spending layers. Mock mode deducts each card from a local budget; this example shows how live mode funds and spends a S$10 budget on Fuji:

```text
Treasury wallet
   │  mandate create: the shopper signs the rules and moves S$10 XSGD into the disposable wallet
   ▼
Layer 1, the mandate (pool): S$10 budget, S$10 per purchase, Lazada, 4 hours
   │  request_card: the shopper confirms the total and the gateway issues one card from the pool
   ▼
Layer 2, one card (slice): for example S$8, usable once
   │  Lazada charges the card
   ▼
StraitsX approves or rejects the charge
```

Each layer is checked at a different stage:

| Layer and limit | Checked by | When |
|---|---|---|
| Mandate: signature, expiry, and allowed shops | Gateway | Before issuing a card |
| Mandate: per-purchase cap | Gateway | Before issuing a card |
| Mandate: remaining budget | Gateway (and the disposable wallet's on-chain XSGD balance in `live` mode) | Before issuing a card |
| Card: single-use card amount (S$5 to S$30) | StraitsX | On every charge |

The gateway is not in the payment path. When a merchant charges the card, the request goes through the card network to StraitsX, where only the card's own limit applies. Because a StraitsX sandbox card enforces only its amount (whole SGD between S$5 and S$30), the shopper confirms the real order total before `request_card` issues a card. The gateway sizes the card to that total, rounded up to whole SGD with a S$5 minimum (for example, a S$7.89 order gets a S$8 card).

The card itself is not locked to a shop. The gateway checks the shop name that the agent requests against the mandate, and the shopper decides where to enter the card.

## Setup

### Prerequisites

- Python 3.12 or later and `uv`.
- Microsoft Edge installed (or set `MANDATE_GATEWAY_BROWSER` to another Chromium channel such as `chrome`).
- For `live` mode only: an Avalanche Fuji treasury wallet with testnet XSGD (token contract `0xd769410dc8772695A7f55a304d2125320A65c2a5`) and testnet AVAX for gas.

### Install dependencies

```bash
uv sync
```

### Configure the treasury wallet

Both `mock` and `live` modes need a local treasury key to sign mandates. For the demo, generate an unfunded wallet:

```bash
uv run mandate-gateway new-wallet
```

The command prints `WALLET_ADDRESS` and `WALLET_PRIVATE_KEY` without saving them. Paste both lines into a `.env` file in the repository root. Only the CLI reads `.env`.

In `live` mode, ERC-20 transfers and EIP-3009 sweeps require Fuji AVAX for gas. Fund the treasury address at the [Avalanche Fuji faucet](https://core.app/tools/testnet-faucet/?subnet=c&token=c).

### Register the MCP server

Copy the example MCP config to `.mcp.json`:

```bash
cp .mcp.json.example .mcp.json
```

The config registers `mandate-gateway serve` for Copilot CLI and Claude Code. In `.mcp.json`, set `MANDATE_GATEWAY_TREASURY` to the public `WALLET_ADDRESS` from `.env`.

Because `.mcp.json` is a workspace config, each host loads the server only after you trust this repository:

- **Copilot CLI** skips `.mcp.json` until the folder is trusted. Accept the folder-trust prompt when you start a session in this repository, or add the repository path to `trustedFolders` in `~/.copilot/config.json`. After trusting the folder, run `/mcp reload` or start a new session. If `mandate-gateway` is missing from `/mcp list`, run `copilot mcp list` in a shell to check for untrusted-folder warnings.
- **Claude Code** asks you to approve project-scoped servers from `.mcp.json` the first time it loads them.

## Demo flow

### 1. Create a disposable agent mandate

```bash
uv run mandate-gateway mandate create --budget 10 --per-purchase 10 --ttl-hours 4
```

The CLI derives a disposable agent wallet deterministically from your treasury key, signs the mandate locally, and stores it in `~/.mandate-gateway/gateway.db`. In `live` mode it sweeps unspent XSGD from revoked wallets before creating and funding the new wallet on Fuji. If funding fails, the mandate stays saved. If a Fuji transaction returns an unknown outcome, check the transaction hash on a Fuji block explorer before retrying.

The mandate allows only `lazada.sg` by default. Pass `--shops` to allow other shops and their subdomains, or `--shops any` to allow every shop:

```bash
uv run mandate-gateway mandate create --budget 10 --per-purchase 10 --ttl-hours 4 --shops lazada.sg,shopee.sg
```

Pass `--replace` to revoke an existing active mandate while retaining its record so unspent XSGD is swept back to the treasury. If `~/.mandate-gateway/gateway.db` is ever deleted, run `MANDATE_GATEWAY_MODE=live uv run mandate-gateway mandate recover` to scan derived wallet indices on Fuji and sweep any stranded XSGD back to your treasury.

### 2. Inspect status

```bash
uv run mandate-gateway status
uv run mandate-gateway mandate show
```

`status` shows the mode, active mandate, remaining budget, and audit chain status. `mandate show` lists all saved mandates. In `live` mode, `uv run mandate-gateway probe` checks Fuji balances and fetches an unsigned HTTP 402 payment quote from StraitsX.

### 3. Shop through your MCP host

Ask your MCP host agent to shop. Example prompt:

> Find roasted chestnuts under S$10, add one pack to the cart, and request a card for it.

The gateway handles the session through these tools:

1. `search(query="roasted chestnuts", max_price_sgd=10)` searches Lazada in the visible Edge window and returns sanitized titles, SGD prices, and `product_ref` identifiers (such as `lazada:301150804:527232410`). Browser steps run at a human pace, so each tool call takes a few seconds.
2. `product_details(product_ref=...)` opens the product page and returns shipping fees and quantity limits so the agent can compare the price with shipping before recommending an item. RedMart items do not list a fee.
3. `add_to_cart(product_ref=..., qty=1)` opens the product page, checks quantity limits, clicks **Add to Cart**, and reads the item's row in the cart. It returns `added` (with the total cart quantity), `below_minimum` if Lazada requires a higher quantity, or `quantity_not_allowed` if the listing rejects that quantity. If the cart read fails after clicking **Add to Cart**, it returns `confirmed: false` so you can check the cart in Edge before requesting a card. If Lazada asks for a login or captcha, the tool returns `human_action_required`; sign in or complete the check in Edge, then retry `add_to_cart`.
4. `request_card(shop="lazada.sg", amount_sgd=8)` checks the mandate and opens a confirm page in Edge pre-filled with the agent's estimate (`8`). Use the link on that page to open the shop, go to checkout, and read the final total with shipping. Enter that total and click **Approve**. The gateway verifies that the mandate has not changed, expired, or been revoked, checks that it covers the confirmed total, mints one card (S$5 to S$30), opens the card in a new tab, and returns `ready_for_human_review`. Clicking **Decline** or closing the tab issues nothing. If you take longer than 25 seconds, the tool returns `awaiting_confirmation` with a `request_id`; the agent calls `poll_card_request(request_id)` to keep waiting (up to 10 minutes) or `cancel_card_request(request_id)` to close the tab. Card issuance runs only inside an active `request_card` or `poll_card_request` call, so an abandoned confirmation never mints a card in the background.
5. Review the items in the shop's checkout. Mock and testnet sandbox cards cannot pay real merchants, so the demo ends at this review.

For another shop, add the item to its cart yourself and ask the agent for a card, for example "request a S$8 card for shopee.sg".

### 4. Revoke the mandate and inspect the audit log

```bash
uv run mandate-gateway mandate revoke
uv run mandate-gateway audit verify
uv run mandate-gateway audit export
```

`mandate revoke` records the revocation in `~/.mandate-gateway/gateway.db`. In `live` mode it also sweeps unspent XSGD from revoked wallets back to the treasury. `audit export` prints the audit log as JSONL to stdout.

If a live payment times out and later settles on-chain without delivering a card, future card requests are blocked until you inspect the pending nonce and clear it:

```bash
MANDATE_GATEWAY_MODE=live uv run mandate-gateway payment pending
MANDATE_GATEWAY_MODE=live uv run mandate-gateway payment resolve <nonce> --reason "verified on Fuji"
```

## Mock mode

Both the CLI and MCP server default to `mock` mode. To switch to `live` mode, set `MANDATE_GATEWAY_MODE=live` in your shell environment for CLI commands and in `.mcp.json` under `env`:

```bash
MANDATE_GATEWAY_MODE=live uv run mandate-gateway status
```

`probe` and `mandate recover` require `live` mode.

In `mock` mode, the gateway computes remaining balance from the mandate budget minus issued payments in `~/.mandate-gateway/gateway.db`, and displays a simulated card (`DEMO MOCK CARD`) in Edge. Each issued mock card deducts its full amount even if you never use it. No funds move on Fuji, while search and cart actions still use the live merchant site.

## Verification commands

Run offline unit tests, linting, and type checking:

```bash
uv run pytest
uv run ruff check
uv run pyrefly check
```

Run the MCP check against Lazada in Edge using mock payments and a freshly generated temporary treasury address:

```bash
uv run python scripts/live_mcp_check.py
```

## Design and security trade-offs

Mandate Gateway runs locally over stdio MCP with a visible Edge window. Setup needs no remote server, and the shopper handles sign-in, total confirmation, and card review directly in the browser.

### Same-user filesystem boundary

Storing state in `~/.mandate-gateway` keeps keys out of the repository, and the MCP tools never return private keys or card HTML. That boundary holds when the host exposes only MCP tools. If the host is a coding agent with shell or file tools running as the same OS user, it can still read or modify `~/.mandate-gateway` and `.env`.

Hardening this boundary is not built into the current stdio server. Locally, it would require isolating the agent in a container or an MCP-only client with no host filesystem access and connecting over localhost HTTP MCP; in production, it would mean moving key storage and card issuance to a separate service.

### Disposable wallet keys on disk

Each mandate derives a deterministic externally owned account (EOA) from `WALLET_PRIVATE_KEY` and a sequential index via HKDF-SHA256, and stores `agent_private_key` in `~/.mandate-gateway/gateway.db`. Separating spending funds from the treasury wallet caps on-chain exposure at the mandate budget.

Because keys are derived deterministically, deleting `gateway.db` does not strand XSGD on Fuji: `mandate-gateway mandate recover` recalculates derived addresses and sweeps any remaining XSGD back to the treasury. Confidentiality remains a local risk: any process that can read `gateway.db` can spend the remaining XSGD in a funded disposable wallet directly.

### Local SQLite database and hash-chained audit log

Mandates, EIP-3009 payment nonces, mock balances, and the hash-chained audit table live together in `~/.mandate-gateway/gateway.db` (SQLite WAL mode) so state updates and audit entries commit atomically across CLI and server processes. Live mode relies on the `payments` table for crash recovery: before sending a signed EIP-3009 transfer to StraitsX, the gateway records the nonce, and after a crash or timeout it checks on Fuji whether that nonce was used before allowing another card.

Because the SHA-256 hash chain lives on local disk with no external anchor, a process with write access can delete `gateway.db` (which verifies as zero entries) or rewrite rows and recompute every hash. In `live` mode, tampering cannot raise the on-chain XSGD budget or alter the signed mandate, though it can erase history and clear unsettled-payment blocks. In `mock` mode, editing the `payments` table resets the local balance. Tamper-evident history would require shipping audit events to an external append-only store.

## Limitations

- StraitsX sandbox cards are issued on Avalanche Fuji testnet and cannot pay real merchants.
- The gateway opens a visible browser window rather than running headless, to reduce bot detection.
- `request_card` does not see the cart. The shopper is the only check on which items are bought.

(Submission for StraitsX Hackathon)
