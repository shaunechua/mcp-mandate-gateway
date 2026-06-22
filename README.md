# Mandate Gateway

Mandate Gateway is an MCP stdio server that lets an AI agent search, add to cart, and prepare checkout on a merchant site under a human-signed spending mandate. It funds a disposable Avalanche Fuji agent wallet with XSGD, mints one StraitsX one-time sandbox card when checkout passes policy checks, and stops for final human review in the browser.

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
    Agent->>Gateway: checkout
    Gateway->>Merchant: Open checkout and read the total
    Gateway->>Gateway: Check policy and issue a StraitsX card
    Gateway->>Merchant: Show the card in a new browser tab
    Gateway-->>Agent: ready_for_human_review
    Shopper->>Merchant: Review the order and click Place Order
```

## Trust model

The system has four actors:

- **Shopper** holds the treasury key (`WALLET_PRIVATE_KEY` in `.env`), signs EIP-712 spending mandates through the CLI, logs into the merchant site in the headed browser window, and clicks **Place Order**.
- **Agent** is any MCP host model (Claude Code or Copilot CLI). It calls only `search`, `add_to_cart`, `checkout`, and `status`. It never receives private keys, card PAN, CVV, `card_html`, or `card_opaque_id`.
- **Mandate Gateway (`mandate-gateway serve`)** owns the headed Microsoft Edge profile, verifies the mandate signature against `MANDATE_GATEWAY_TREASURY`, enforces spending policy, holds the disposable agent wallet key, issues the card, displays `card_html` in a fresh blank browser tab with `set_content`, and writes a hash-chained audit log.
- **Merchant** is the shopping site. Lazada SG (`MerchantId.LAZADA`) is the only supported merchant for now. Product titles, seller names, and page text are treated as untrusted data and sanitized before returning to the model.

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
   │  checkout: the gateway issues one card from the pool
   ▼
Layer 2, the slice (one card): for example S$8, usable once
   │  Lazada charges the card
   ▼
StraitsX approves or declines the charge
```

The two layers are checked at different times:

| Limit | Checked by | When |
|---|---|---|
| Mandate signature, expiry, and allowed merchants | Gateway (`policy.authorize`) | Before the gateway issues a card |
| Per-purchase cap | Gateway | Before the gateway issues a card |
| Budget | Gateway, and the disposable wallet, which holds only the budget in XSGD | Before the gateway issues a card |
| Card amount | StraitsX | On every charge |

The gateway is not in the payment path. When the merchant charges the card, the request goes through the card network to StraitsX, so after the gateway issues a card, only the card's own limit applies. A sandbox card has one limit, its amount. For that reason `checkout` reads the order total from the merchant's checkout page and sizes the card to it, rounded up to whole SGD with a S$5 minimum. For example, a S$7.89 order gets a S$8 card.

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

> Find roasted chestnuts under S$10, add one pack to the cart, and prepare checkout under S$10.

The server executes these steps:

1. `search(query="roasted chestnuts", max_price_sgd=10)` types the query into the merchant's search box in headed Edge, reads the results JSON the page loads itself, and returns sanitized titles, SGD prices, and `product_ref` values. All browser steps pause, type, and scroll at a human pace, so each tool call takes a few seconds.
2. `add_to_cart(product_ref=..., qty=1)` opens the product page and clicks **Add to Cart**. If you are logged out, the tool returns `human_action_required` with reason `login`. Sign in directly inside the open Edge window, then retry `add_to_cart`.
3. `checkout(confirm_under_sgd=10)` verifies the mandate, checks Fuji for unreconciled payments, selects only agent-added items in the merchant cart, and reads the grand total. When the policy check passes (whole-SGD card sizing between S$5 and S$30), the server mints one card, opens a fresh browser tab with `card_html`, and returns `ready_for_human_review`.
4. Review the open checkout page and the card tab in Edge. With a card that can pay a real merchant, click **Place Order** yourself to complete the purchase. Sandbox and mock cards can't pay a real merchant, so with them the demo ends at this review.

### 4. Revoke the mandate and verify the audit log

```powershell
uv run mandate-gateway mandate revoke
uv run mandate-gateway audit verify
```

`mandate revoke` marks the mandate revoked first, records the revocation in `audit.jsonl`, and sweeps remaining XSGD back to the treasury through an agent-signed EIP-3009 authorization. Running `mandate revoke` again safely retries the sweep if gas was missing on the first attempt.

## Mock mode

When `card.straitsx.ai` is unreachable or when you want to rehearse the full browser checkout flow without Fuji AVAX or on-chain XSGD, set `MANDATE_GATEWAY_MODE=mock` in the MCP server environment (the default is `live`).

In `mock` mode, `mandate-gateway serve` uses both `MockCardIssuer` and `MockChain`. `MockChain` computes each agent wallet's remaining balance from its signed mandate budget minus `card_amount_cents` of its `card_issued` audit entries, so checkout runs the exact same policy checks as `live` mode without moving funds. The `status` tool and CLI command report the active `mode`, and issued mock cards display a browser tab with a `DEMO MOCK CARD` banner.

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
- Post-login merchant cart item selection and checkout order-summary total selectors remain unverified until an operator logs in and rehearses checkout.
- The card issuer enforces only the card amount, so the gateway reads the checkout total and the shopper reviews the order.
