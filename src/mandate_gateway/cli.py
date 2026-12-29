"""Command-line interface for Mandate Gateway setup, mandates, audit, probe, and MCP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from eth_account import Account

from mandate_gateway.audit import AuditBroken, AuditLog, AuditValid
from mandate_gateway.domain import (
    ANY_SHOP,
    Cents,
    ShopHost,
    format_sgd,
    parse_shop_host,
    resolve_gateway_mode,
    resolve_state_dir,
    sgd_to_cents,
)
from mandate_gateway.fuji import (
    ChainClient,
    FujiClient,
    FujiError,
    FujiTxUnknown,
    MockChain,
)
from mandate_gateway.mandate import (
    ActiveMandateExistsError,
    MandateRecord,
    MandateVerificationError,
    create_mandate,
    derive_agent_account,
    latest_mandate,
    list_mandates,
    mark_mandate_revoked,
    normalize_address,
)
from mandate_gateway.server import run_stdio_server
from mandate_gateway.store import GatewayStore, StoreError
from mandate_gateway.straitsx import CardIssueFailed, probe_card_api


def _require_treasury_key() -> str:
    load_dotenv()
    key = os.environ.get("WALLET_PRIVATE_KEY", "").strip()
    if not key:
        raise RuntimeError("WALLET_PRIVATE_KEY is missing from environment / .env")
    return key


def _resolve_treasury_address_for_cli() -> str | None:
    env_treasury = os.environ.get("MANDATE_GATEWAY_TREASURY", "").strip()
    if env_treasury:
        return normalize_address(env_treasury)
    load_dotenv()
    wallet_addr = os.environ.get("WALLET_ADDRESS", "").strip()
    if wallet_addr:
        return normalize_address(wallet_addr)
    key = os.environ.get("WALLET_PRIVATE_KEY", "").strip()
    if key:
        return normalize_address(Account.from_key(key).address)
    return None


def _cmd_new_wallet(_args: argparse.Namespace) -> int:
    account = Account.create()
    print(f"WALLET_ADDRESS={account.address}")
    print(f"WALLET_PRIVATE_KEY=0x{account.key.hex()}")
    return 0


def _sweep_revoked_wallets(
    state_dir: Path, treasury_key: str, fuji: FujiClient, audit: AuditLog
) -> list[str]:
    treasury = normalize_address(Account.from_key(treasury_key).address)
    failures: list[str] = []
    for rec in list_mandates(state_dir):
        if rec.state.revoked_at is None or rec.terms.treasury != treasury:
            continue
        try:
            tx_hash = fuji.sweep_xsgd(rec.state.agent_private_key, treasury_key)
        except FujiError as exc:
            failures.append(f"Sweeping {rec.terms.agent_wallet} failed: {exc}")
            continue
        if tx_hash is None:
            continue
        audit.append("mandate_swept", agent_wallet=rec.terms.agent_wallet, treasury=treasury, tx=tx_hash)
        print(f"Swept remaining XSGD from {rec.terms.agent_wallet} back to treasury {treasury}: {tx_hash}")
    return failures


def _parse_shops_arg(raw: str) -> frozenset[ShopHost]:
    stripped = raw.strip()
    if stripped.lower() == "any":
        return frozenset({ANY_SHOP})
    parts = [part.strip() for part in stripped.split(",")]
    if not parts or any(not part for part in parts):
        raise ValueError("--shops must be a comma-separated list of shop hostnames or 'any'")
    return frozenset(parse_shop_host(part) for part in parts)


def _cmd_mandate_create(args: argparse.Namespace) -> int:
    mode = resolve_gateway_mode()
    treasury_key = _require_treasury_key()
    state_dir = resolve_state_dir()
    budget = sgd_to_cents(args.budget)
    per_purchase = sgd_to_cents(args.per_purchase)
    shops = _parse_shops_arg(args.shops)
    if args.ttl_hours <= 0:
        raise ValueError("--ttl-hours must be positive")
    now = int(time.time())
    expires_at = now + int(args.ttl_hours * 3600)
    replace_existing = bool(args.replace)

    existing_active = [rec for rec in list_mandates(state_dir) if rec.state.revoked_at is None]
    if existing_active and not replace_existing:
        raise ActiveMandateExistsError(
            f"Active mandate already exists for {existing_active[0].terms.agent_wallet}; "
            "pass --replace to revoke it first"
        )

    audit = AuditLog.in_state_dir(state_dir)
    fuji: FujiClient | None = None
    if mode == "live":
        fuji = FujiClient()
        if replace_existing:
            for old in existing_active:
                mark_mandate_revoked(state_dir, old.terms.agent_wallet, revoked_at=now)
        for failure in _sweep_revoked_wallets(state_dir, treasury_key, fuji, audit):
            print(f"WARNING: {failure}", file=sys.stderr)

    record, _revoked = create_mandate(
        state_dir,
        treasury_private_key=treasury_key,
        budget=budget,
        per_purchase_cap=per_purchase,
        expires_at=expires_at,
        merchants=shops,
        replace_existing=replace_existing,
        now=now,
    )

    print(f"Mandate created for agent wallet: {record.terms.agent_wallet}")
    print(f"Treasury anchor: {record.terms.treasury}")
    print(f"Allowed shops: {', '.join(sorted(record.terms.merchants))}")
    print(f"Budget: S${format_sgd(record.terms.budget)} | Per-purchase cap: S${format_sgd(record.terms.per_purchase_cap)}")
    print(f"Expires at (unix): {record.terms.expires_at}")

    if fuji is None:
        print("Mock mode: skipped Fuji funding; balance is tracked locally.")
        return 0

    try:
        tx_hash = fuji.transfer_xsgd(treasury_key, record.terms.agent_wallet, record.terms.budget)
    except FujiError as exc:
        print(
            f"WARNING: Mandate saved, but funding agent wallet {record.terms.agent_wallet} failed: {exc}",
            file=sys.stderr,
        )
        print(f"Agent wallet address (fund manually or add Fuji AVAX and transfer): {record.terms.agent_wallet}")
        return 0

    audit.append(
        "mandate_funded",
        agent_wallet=record.terms.agent_wallet,
        amount_cents=int(record.terms.budget),
        tx=tx_hash,
    )
    print(f"Funded agent wallet with S${format_sgd(record.terms.budget)} XSGD: {tx_hash}")
    return 0


def _cmd_mandate_show(_args: argparse.Namespace) -> int:
    mode = resolve_gateway_mode()
    state_dir = resolve_state_dir()
    records = list_mandates(state_dir)
    if not records:
        print("No mandates stored.")
        return 0

    chain: ChainClient = MockChain(state_dir) if mode == "mock" else FujiClient()
    balance_key = "mock_xsgd_balance" if mode == "mock" else "onchain_xsgd_balance"
    for idx, rec in enumerate(records):
        try:
            balance_text = f"S${format_sgd(chain.xsgd_balance(rec.terms.agent_wallet))}"
        except FujiError as exc:
            balance_text = f"unavailable ({exc})"
        summary = {
            "index": idx,
            "derivation_index": rec.state.derivation_index,
            "mode": mode,
            "state": "revoked" if rec.state.revoked_at is not None else "active",
            "treasury": rec.terms.treasury,
            **rec.terms.summary(),
            "revoked_at": rec.state.revoked_at,
            balance_key: balance_text,
        }
        print(json.dumps(summary, indent=2))
    return 0


def _cmd_mandate_revoke(_args: argparse.Namespace) -> int:
    mode = resolve_gateway_mode()
    treasury_key = _require_treasury_key()
    state_dir = resolve_state_dir()
    target = latest_mandate(state_dir)
    if target is None:
        print("No mandates stored.")
        return 0

    updated = mark_mandate_revoked(state_dir, target.terms.agent_wallet)
    audit = AuditLog.in_state_dir(state_dir)
    if target.state.revoked_at is None:
        print(f"Revoked mandate for agent wallet {updated.terms.agent_wallet}.")
    else:
        suffix = "; retrying XSGD sweep." if mode == "live" else "."
        print(
            f"Mandate for {updated.terms.agent_wallet} was already revoked at "
            f"{updated.state.revoked_at}{suffix}"
        )

    if mode == "mock":
        return 0

    failures = _sweep_revoked_wallets(state_dir, treasury_key, FujiClient(), audit)
    for failure in failures:
        print(failure, file=sys.stderr)
    if failures:
        print("Re-run 'mandate-gateway mandate revoke' once the treasury wallet has Fuji AVAX.")
        return 1
    return 0


def _cmd_mandate_recover(args: argparse.Namespace) -> int:
    mode = resolve_gateway_mode()
    if mode != "live":
        raise ValueError("mandate recover requires live mode (set MANDATE_GATEWAY_MODE=live).")
    gap_limit = int(args.gap_limit)
    start_index = int(args.start_index)
    max_index = int(args.max_index)
    if gap_limit < 1:
        raise ValueError("--gap-limit must be at least 1")
    if start_index < 0:
        raise ValueError("--start-index must be non-negative")
    if max_index < start_index:
        raise ValueError("--max-index must be >= --start-index")

    treasury_key = _require_treasury_key()
    treasury = normalize_address(Account.from_key(treasury_key).address)
    state_dir = resolve_state_dir()
    fuji = FujiClient()
    audit = AuditLog.in_state_dir(state_dir)

    active_wallets: set[str] = set()
    try:
        for rec in list_mandates(state_dir):
            if rec.state.revoked_at is None and rec.terms.treasury == treasury:
                active_wallets.add(rec.terms.agent_wallet.lower())
    except (MandateVerificationError, StoreError) as exc:
        print(
            f"WARNING: Could not inspect local gateway.db ({exc}); scanning derived wallets directly.",
            file=sys.stderr,
        )

    consecutive_empty = 0
    scanned = 0
    found = 0
    recovered_cents = 0
    failures: list[str] = []

    for index in range(start_index, max_index + 1):
        account = derive_agent_account(treasury_key, index)
        addr = normalize_address(account.address)
        scanned += 1
        balance = fuji.xsgd_balance(addr)
        if int(balance) == 0:
            consecutive_empty += 1
            if consecutive_empty >= gap_limit:
                break
            continue

        consecutive_empty = 0
        found += 1
        if addr.lower() in active_wallets and not args.include_active:
            print(
                f"Skipping active mandate wallet index={index} ({addr}): "
                f"S${format_sgd(balance)} XSGD (pass --include-active to sweep it)."
            )
            continue

        if args.dry_run:
            print(f"Found index={index} ({addr}): S${format_sgd(balance)} XSGD")
            continue

        try:
            tx_hash = fuji.sweep_xsgd("0x" + account.key.hex(), treasury_key)
        except FujiError as exc:
            failures.append(f"Sweeping index={index} ({addr}) failed: {exc}")
            continue
        if tx_hash is None:
            continue

        recovered_cents += int(balance)
        try:
            audit.append(
                "mandate_recovered",
                agent_wallet=addr,
                treasury=treasury,
                derivation_index=index,
                amount_cents=int(balance),
                tx=tx_hash,
            )
        except (StoreError, sqlite3.DatabaseError, OSError) as exc:
            print(f"WARNING: Sweep succeeded ({tx_hash}) but audit write failed: {exc}", file=sys.stderr)
        print(
            f"Recovered S${format_sgd(balance)} XSGD from index={index} ({addr}) "
            f"to treasury {treasury}: {tx_hash}"
        )

    for failure in failures:
        print(failure, file=sys.stderr)
    print(
        f"Scanned {scanned} derived wallet(s): found {found} funded, "
        f"recovered S${format_sgd(Cents(recovered_cents))} XSGD."
    )
    return 1 if failures else 0


def _active_mandate(state_dir: Path) -> MandateRecord | None:
    latest = latest_mandate(state_dir)
    return latest if latest is not None and latest.state.revoked_at is None else None


def _cmd_status(_args: argparse.Namespace) -> int:
    mode = resolve_gateway_mode()
    state_dir = resolve_state_dir()
    treasury = _resolve_treasury_address_for_cli()
    fuji = FujiClient() if mode == "live" else None
    agent_chain: ChainClient = MockChain(state_dir) if fuji is None else fuji

    output: dict[str, Any] = {
        "mode": mode,
        "state_dir": str(state_dir),
        "treasury": treasury,
        "active_mandate": None,
    }
    if fuji is not None and treasury:
        try:
            output["treasury_xsgd_sgd"] = format_sgd(fuji.xsgd_balance(treasury))
            output["treasury_avax"] = f"{fuji.avax_balance_wei(treasury) / 10**18:.6f}"
        except FujiError as exc:
            output["treasury_balance_error"] = str(exc)

    try:
        active = _active_mandate(state_dir)
    except (MandateVerificationError, StoreError) as exc:
        output["active_mandate_error"] = str(exc)
        active = None

    if active is not None:
        try:
            agent_xsgd = format_sgd(agent_chain.xsgd_balance(active.terms.agent_wallet))
        except FujiError as exc:
            agent_xsgd = f"error: {exc}"
        output["active_mandate"] = {**active.terms.summary(), "remaining_xsgd_sgd": agent_xsgd}

    output["audit"] = AuditLog.in_state_dir(state_dir).verify().summary()
    print(json.dumps(output, indent=2))
    return 0


def _cmd_audit_verify(_args: argparse.Namespace) -> int:
    match AuditLog.in_state_dir(resolve_state_dir()).verify():
        case AuditValid(count=count, head_hash=head_hash):
            print(f"OK: {count} entries verified (head={head_hash})")
            return 0
        case AuditBroken(line=line, reason=reason):
            print(f"BROKEN at line {line}: {reason}", file=sys.stderr)
            return 1


def _cmd_audit_export(_args: argparse.Namespace) -> int:
    sys.stdout.write(AuditLog.in_state_dir(resolve_state_dir()).export_jsonl())
    return 0


def _cmd_payment_pending(_args: argparse.Namespace) -> int:
    mode = resolve_gateway_mode()
    state_dir = resolve_state_dir()
    pending = GatewayStore(state_dir).unsettled_payments()
    fuji = FujiClient() if mode == "live" else None

    rows: list[dict[str, Any]] = []
    for item in pending:
        entry: dict[str, Any] = {
            "nonce": item.nonce,
            "agent_wallet": item.agent_wallet,
            "merchant": item.merchant,
            "card_amount_sgd": format_sgd(item.card_amount),
            "valid_before": item.valid_before,
            "status": item.status,
            "error": item.error,
        }
        if fuji is not None:
            try:
                entry["onchain_authorization_used"] = fuji.authorization_used(
                    item.agent_wallet, item.nonce
                )
            except FujiError as exc:
                entry["onchain_lookup_error"] = str(exc)
        rows.append(entry)

    print(json.dumps(rows, indent=2))
    return 0


def _cmd_payment_resolve(args: argparse.Namespace) -> int:
    mode = resolve_gateway_mode()
    reason = str(args.reason).strip()
    if not reason:
        raise ValueError("--reason must be non-empty")

    state_dir = resolve_state_dir()
    store = GatewayStore(state_dir)
    payment = store.get_payment(args.nonce)
    if payment is None:
        raise ValueError(f"Payment nonce not found: {args.nonce}")
    if payment.status not in ("signed", "unknown"):
        raise ValueError(
            f"Payment {payment.nonce} is already in terminal status {payment.status!r}"
        )

    now = int(time.time())
    if mode == "live" and now <= payment.valid_before:
        used = FujiClient().authorization_used(payment.agent_wallet, payment.nonce)
        if not used:
            raise RuntimeError(
                f"Payment {payment.nonce} is still valid until unix timestamp {payment.valid_before} "
                "and has not settled on Fuji yet. Wait until expiry before resolving so StraitsX "
                "cannot settle it after clearing."
            )

    store.record_payment_cleared(
        agent_wallet=payment.agent_wallet,
        nonce=payment.nonce,
        reason=f"operator_resolved: {reason}",
        now=now,
    )
    print(f"Resolved payment {payment.nonce} for {payment.agent_wallet}.")
    return 0


def _cmd_probe(_args: argparse.Namespace) -> int:
    mode = resolve_gateway_mode()
    if mode != "live":
        raise ValueError("probe requires live mode (set MANDATE_GATEWAY_MODE=live).")
    treasury = _resolve_treasury_address_for_cli()
    fuji = FujiClient()
    active = _active_mandate(resolve_state_dir())

    result: dict[str, Any] = {"fuji": {}, "cardapi_challenge": None}

    if treasury:
        try:
            result["fuji"]["treasury"] = {
                "address": treasury,
                "xsgd_sgd": format_sgd(fuji.xsgd_balance(treasury)),
                "avax": f"{fuji.avax_balance_wei(treasury) / 10**18:.6f}",
            }
        except FujiError as exc:
            result["fuji"]["treasury_error"] = str(exc)

    if active is not None:
        try:
            result["fuji"]["active_agent"] = {
                "address": active.terms.agent_wallet,
                "xsgd_sgd": format_sgd(fuji.xsgd_balance(active.terms.agent_wallet)),
            }
        except FujiError as exc:
            result["fuji"]["active_agent_error"] = str(exc)

    try:
        result["cardapi_challenge"] = asyncio.run(probe_card_api())
    except CardIssueFailed as exc:
        result["cardapi_error"] = str(exc)

    print(json.dumps(result, indent=2))
    return 0 if result["cardapi_challenge"] is not None else 1


def _cmd_serve(_args: argparse.Namespace) -> int:
    run_stdio_server()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mandate-gateway",
        description="Mandate Gateway CLI and MCP server for Lazada SG shopping with StraitsX cards.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("new-wallet", help="Generate a new Avalanche EOA keypair.").set_defaults(func=_cmd_new_wallet)

    mandate_parser = sub.add_parser("mandate", help="Create, inspect, or revoke spending mandates.")
    mandate_sub = mandate_parser.add_subparsers(dest="mandate_command", required=True)

    create_parser = mandate_sub.add_parser(
        "create",
        help="Sign a new disposable agent mandate (and fund it on Fuji in live mode).",
    )
    create_parser.add_argument("--budget", required=True, help="Total budget in SGD (for example 20).")
    create_parser.add_argument("--per-purchase", required=True, help="Per-purchase cap in SGD (5..30).")
    create_parser.add_argument("--ttl-hours", type=float, required=True, help="Mandate lifetime in hours.")
    create_parser.add_argument(
        "--shops",
        default="lazada.sg",
        help="Comma-separated allowed shop hostnames (default: lazada.sg), or 'any' for any shop.",
    )
    create_parser.add_argument(
        "--replace",
        action="store_true",
        help="Revoke any currently active mandate while keeping its key file for sweeping.",
    )
    create_parser.set_defaults(func=_cmd_mandate_create)

    mandate_sub.add_parser("show", help="Show stored mandates and balances.").set_defaults(func=_cmd_mandate_show)
    mandate_sub.add_parser(
        "revoke",
        help="Revoke the active mandate (and sweep XSGD to treasury in live mode).",
    ).set_defaults(func=_cmd_mandate_revoke)

    recover_parser = mandate_sub.add_parser(
        "recover",
        help="Derive disposable wallets from WALLET_PRIVATE_KEY and sweep stranded XSGD on Fuji (live mode).",
    )
    recover_parser.add_argument(
        "--gap-limit",
        type=int,
        default=20,
        help="Stop after this many consecutive empty derived wallets (default: 20).",
    )
    recover_parser.add_argument(
        "--start-index",
        type=int,
        default=0,
        help="First derivation index to scan (default: 0).",
    )
    recover_parser.add_argument(
        "--max-index",
        type=int,
        default=200,
        help="Maximum derivation index to scan (default: 200).",
    )
    recover_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List funded derived wallets without sweeping.",
    )
    recover_parser.add_argument(
        "--include-active",
        action="store_true",
        help="Also sweep wallets that match a currently active local mandate.",
    )
    recover_parser.set_defaults(func=_cmd_mandate_recover)

    sub.add_parser("status", help="Show treasury, active mandate, and audit chain status.").set_defaults(
        func=_cmd_status
    )

    audit_parser = sub.add_parser("audit", help="Inspect the hash-chained audit log.")
    audit_sub = audit_parser.add_subparsers(dest="audit_command", required=True)
    audit_sub.add_parser(
        "verify", help="Verify the hash chain in gateway.db."
    ).set_defaults(func=_cmd_audit_verify)
    audit_sub.add_parser(
        "export", help="Export the audit log as JSONL to stdout."
    ).set_defaults(func=_cmd_audit_export)

    payment_parser = sub.add_parser(
        "payment", help="Inspect or resolve unsettled EIP-3009 payment authorizations."
    )
    payment_sub = payment_parser.add_subparsers(dest="payment_command", required=True)
    payment_sub.add_parser(
        "pending", help="List unsettled payments blocking card issuance."
    ).set_defaults(func=_cmd_payment_pending)
    resolve_parser = payment_sub.add_parser(
        "resolve", help="Clear an unsettled payment after operator review."
    )
    resolve_parser.add_argument("nonce", help="32-byte hex EIP-3009 payment nonce.")
    resolve_parser.add_argument(
        "--reason", required=True, help="Operator note recorded in the audit log."
    )
    resolve_parser.set_defaults(func=_cmd_payment_resolve)

    sub.add_parser(
        "probe",
        help="Fetch an unsigned 402 challenge from StraitsX cardapi and print Fuji balances (live mode only).",
    ).set_defaults(func=_cmd_probe)
    sub.add_parser("serve", help="Run the Mandate Gateway MCP server over stdio.").set_defaults(func=_cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result: int = args.func(args)
        return result
    except FujiTxUnknown as exc:
        print(
            f"Error: {exc}. Check the transaction on Fuji before retrying.",
            file=sys.stderr,
        )
        return 1
    except (
        ActiveMandateExistsError,
        CardIssueFailed,
        FujiError,
        MandateVerificationError,
        StoreError,
        ValueError,
        RuntimeError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())