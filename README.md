# Mandate Gateway

Mandate Gateway is an MCP stdio server that lets an AI agent search, add to cart, and prepare checkout on Lazada SG under a human-signed spending mandate. It funds a disposable Avalanche Fuji agent wallet with XSGD, mints one StraitsX one-time sandbox card when checkout passes policy checks, and stops for final human review in the browser.

## Architecture

The sequence below follows one purchase from mandate creation to revocation. The agent only sees tool results; private keys and card details stay inside the gateway and the browser.

```mermaid
sequenceDiagram
    autonumber
    actor Shopper
    participant CLI as mandate-gateway CLI
    participant Agent as MCP host agent
    participant GW as mandate-gateway serve
    participant Edge as Edge + Lazada SG
    participant SX as StraitsX card API
    participant Fuji as Avalanche Fuji

    Shopper->>CLI: mandate create --budget --per-purchase --ttl-hours
    CLI->>CLI: Generate agent wallet, sign EIP-712 mandate with treasury key
    CLI->>Fuji: Transfer XSGD budget from treasury to agent wallet

    Shopper->>Agent: Shopping request with a price limit
    Agent->>GW: search(query, max_price_sgd)
    GW->>Edge: Type query, read the results JSON the page loads
    GW-->>Agent: Sanitized titles, SGD prices, product_ref values
    Agent->>GW: add_to_cart(product_ref, qty)
    GW->>Edge: Open product page, click Add to Cart
    GW-->>Agent: Added, or human_action_required (login)

    Agent->>GW: checkout(confirm_under_sgd)
    GW->>GW: Verify mandate signature against MANDATE_GATEWAY_TREASURY
    GW->>GW: Reconcile unsettled payments from the audit log
    GW->>Edge: Select agent-added cart items, open checkout, read grand total
    GW->>Fuji: Read agent wallet XSGD balance
    GW->>GW: Policy check (expiry, merchant, caps, confirm_under, balance)
    alt Policy denies
        GW-->>Agent: denied with a reason code
    else Policy approves
        GW->>SX: POST issue_card
        SX-->>GW: HTTP 402 with PAYMENT-REQUIRED challenge
        GW->>GW: Sign EIP-3009 transfer with agent wallet key
        GW->>SX: POST issue_card with PAYMENT-SIGNATURE
        SX->>Fuji: Settle XSGD payment
        SX-->>GW: card_html, settlement_tx
        GW->>Edge: Show card_html in a new blank tab
        GW-->>Agent: ready_for_human_review (no card details)
        Shopper->>Edge: Review order and card, click Place Order
    end
    Note over GW: Each decision and payment step is appended to the hash-chained audit.jsonl

    Shopper->>CLI: mandate revoke
    CLI->>Fuji: Sweep remaining XSGD back to treasury (EIP-3009)
```

In `mock` mode, `serve` replaces the StraitsX card issuance and the Fuji balance read with local mocks (see [Mock mode](#mock-mode)).

## Trust model

The system has four actors:

- **Shopper** holds the treasury key (`WALLET_PRIVATE_KEY` in `.env`), signs EIP-712 spending mandates through the CLI, logs into Lazada SG in the headed browser window, and clicks **Place Order**.
- **Agent** is any MCP host model (Claude Code or Copilot CLI). It calls only `search`, `add_to_cart`, `checkout`, and `status`. It never receives private keys, card PAN, CVV, `card_html`, or `card_opaque_id`.
- **Mandate Gateway (`mandate-gateway serve`)** owns the headed Microsoft Edge profile, verifies the mandate signature against `MANDATE_GATEWAY_TREASURY`, enforces spending policy, holds the disposable agent wallet key, issues the card, displays `card_html` in a fresh blank browser tab with `set_content`, and writes a hash-chained audit log.
- **Lazada SG** is the only supported merchant (`MerchantId.LAZADA`) for now. Product titles, seller names, and page text are treated as untrusted data and sanitized before returning to the model.

### Key separation rules

1. `mandate-gateway serve` never reads `.env` and refuses to start if `WALLET_PRIVATE_KEY` is present in its environment.
2. Only human CLI commands (`mandate create` and `mandate revoke`) read `WALLET_PRIVATE_KEY` from `.env` to sign mandates, fund disposable wallets, or sweep unused XSGD back to the treasury.
3. State lives outside the repository under `MANDATE_GATEWAY_HOME` (default `~/.mandate-gateway`), away from the host agent's working directory.
4. Never register raw StraitsX card MCP servers (`straitsx-card-sandbox` or `straitsx-card-prod`) alongside `mandate-gateway`. Registering them lets the agent bypass the mandate and mint cards directly.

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

`.mcp.json` registers only `mandate-gateway serve` for Copilot CLI and Claude Code, and passes only the public treasury address through `MANDATE_GATEWAY_TREASURY`. Update that value if you use a different treasury address.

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

Ask your MCP host agent to shop on Lazada SG. Example prompt:

> Find roasted chestnuts on Lazada SG under S$10, add one pack to the cart, and prepare checkout under S$10.

The server executes these steps:

1. `search(query="roasted chestnuts", max_price_sgd=10)` types the query into Lazada SG's search box in headed Edge, reads the results JSON the page loads itself, and returns sanitized titles, SGD prices, and `product_ref` values such as `lazada:301150804:527232410`. All browser steps pause, type, and scroll at a human pace, so each tool call takes a few seconds.
2. `add_to_cart(product_ref=..., qty=1)` opens the product page and clicks **Add to Cart**. If you are logged out, the tool returns `human_action_required` with reason `login`. Sign in directly inside the open Edge window, then retry `add_to_cart`.
3. `checkout(confirm_under_sgd=10)` verifies the mandate, checks Fuji for unreconciled payments, selects only agent-added items in the Lazada cart, and reads the grand total. When the policy check passes (whole-SGD card sizing between S$5 and S$30), the server mints one card, opens a fresh browser tab with `card_html`, and returns `ready_for_human_review`.
4. Review the open Lazada checkout page and the card tab in Edge. Click **Place Order** yourself to complete the purchase.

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

Run the live Lazada SG MCP stdio check (launches headed Edge through `mandate-gateway serve` with a throwaway treasury address):

```powershell
uv run python scripts/live_mcp_check.py
```

## Known limits

- StraitsX sandbox cards are issued on Avalanche Fuji testnet and cannot pay real merchants.
- Only Lazada SG (`MerchantId.LAZADA`) is supported.
- Live card issuance requires outbound TCP 443 access to `card.straitsx.ai`.
- Headed Microsoft Edge is required because headless Edge is blocked by policy on the target machine.
- Post-login Lazada cart item selection and checkout order-summary total selectors remain unverified until an operator logs in and rehearses checkout.
