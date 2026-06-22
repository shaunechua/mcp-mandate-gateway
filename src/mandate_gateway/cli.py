"""Command-line interface for Mandate Gateway setup, mandates, audit, probe, and MCP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import Any

from dotenv import load_dotenv
from eth_account import Account

from mandate_gateway.audit import AuditBroken, AuditLog, AuditValid
from mandate_gateway.domain import format_sgd, resolve_gateway_mode, resolve_state_dir, sgd_to_cents
from mandate_gateway.fuji import FujiClient, FujiError, MockChain
from mandate_gateway.mandate import (
    ActiveMandateExistsError,
    MandateVerificationError,
    create_mandate,
    list_mandates,
    mark_mandate_revoked,
    normalize_address,
)
from mandate_gateway.server import run_stdio_server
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


def _cmd_new_wallet() -> int:
    account = Account.create()
    print(f"WALLET_ADDRESS={account.address}")
    print(f"WALLET_PRIVATE_KEY=0x{account.key.hex()}")
    return 0


def _sweep_revoked_wallets(treasury_key: str, fuji: FujiClient, audit: AuditLog) -> list[str]:
    treasury = normalize_address(Account.from_key(treasury_key).address)
    failures: list[str] = []
    for rec in list_mandates(resolve_state_dir()):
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


def _cmd_mandate_create(args: argparse.Namespace) -> int:
    treasury_key = _require_treasury_key()
    state_dir = resolve_state_dir()
    budget = sgd_to_cents(args.budget)
    per_purchase = sgd_to_cents(args.per_purchase)
    if args.ttl_hours <= 0:
        raise ValueError("--ttl-hours must be positive")
    now = int(time.time())
    expires_at = now + int(args.ttl_hours * 3600)

    record, revoked = create_mandate(
        state_dir,
        treasury_private_key=treasury_key,
        budget=budget,
        per_purchase_cap=per_purchase,
        expires_at=expires_at,
        replace_existing=bool(args.replace),
        now=now,
    )

    audit = AuditLog(state_dir / "audit.jsonl")
    for old in revoked:
        audit.append(
            "mandate_revoked",
            agent_wallet=old.terms.agent_wallet,
            reason="replaced",
        )
    audit.append(
        "mandate_created",
        treasury=record.terms.treasury,
        agent_wallet=record.terms.agent_wallet,
        merchants=sorted(m.value for m in record.terms.merchants),
        budget_cents=int(record.terms.budget),
        per_purchase_cap_cents=int(record.terms.per_purchase_cap),
        expires_at=record.terms.expires_at,
    )

    print(f"Mandate created for agent wallet: {record.terms.agent_wallet}")
    print(f"Treasury anchor: {record.terms.treasury}")
    print(f"Budget: S${format_sgd(record.terms.budget)} | Per-purchase cap: S${format_sgd(record.terms.per_purchase_cap)}")
    print(f"Expires at (unix): {record.terms.expires_at}")

    fuji = FujiClient()
    for failure in _sweep_revoked_wallets(treasury_key, fuji, audit):
        print(f"WARNING: {failure}", file=sys.stderr)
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


def _cmd_mandate_show() -> int:
    state_dir = resolve_state_dir()
    records = list_mandates(state_dir)
    if not records:
        print("No mandates stored.")
        return 0

    fuji = FujiClient()
    for idx, rec in enumerate(records):
        state_label = "revoked" if rec.state.revoked_at is not None else "active"
        try:
            balance_text = f"S${format_sgd(fuji.xsgd_balance(rec.terms.agent_wallet))}"
        except Exception as exc:
            balance_text = f"unavailable ({exc})"
        summary = {
            "index": idx,
            "state": state_label,
            "treasury": rec.terms.treasury,
            "agent_wallet": rec.terms.agent_wallet,
            "merchants": sorted(m.value for m in rec.terms.merchants),
            "budget_sgd": format_sgd(rec.terms.budget),
            "per_purchase_cap_sgd": format_sgd(rec.terms.per_purchase_cap),
            "expires_at": rec.terms.expires_at,
            "revoked_at": rec.state.revoked_at,
            "onchain_xsgd_balance": balance_text,
        }
        print(json.dumps(summary, indent=2))
    return 0


def _cmd_mandate_revoke() -> int:
    treasury_key = _require_treasury_key()
    state_dir = resolve_state_dir()
    records = list_mandates(state_dir)
    if not records:
        print("No mandates stored.")
        return 0

    non_revoked = [rec for rec in records if rec.state.revoked_at is None]
    target = non_revoked[0] if non_revoked else records[0]
    was_revoked = target.state.revoked_at is not None

    updated = mark_mandate_revoked(state_dir, target.terms.agent_wallet)
    audit = AuditLog(state_dir / "audit.jsonl")
    if not was_revoked:
        audit.append(
            "mandate_revoked",
            agent_wallet=updated.terms.agent_wallet,
            revoked_at=updated.state.revoked_at,
        )
        print(f"Revoked mandate for agent wallet {updated.terms.agent_wallet}.")
    else:
        print(
            f"Mandate for {updated.terms.agent_wallet} was already revoked at "
            f"{updated.state.revoked_at}; retrying XSGD sweep."
        )

    failures = _sweep_revoked_wallets(treasury_key, FujiClient(), audit)
    for failure in failures:
        print(failure, file=sys.stderr)
    if failures:
        print("Re-run 'mandate-gateway mandate revoke' once the treasury wallet has Fuji AVAX.")
        return 1
    return 0


def _cmd_status() -> int:
    state_dir = resolve_state_dir()
    mode = resolve_gateway_mode()
    treasury = _resolve_treasury_address_for_cli()
    fuji = FujiClient()
    agent_chain = MockChain(state_dir) if mode == "mock" else fuji
    records = list_mandates(state_dir)
    non_revoked = [rec for rec in records if rec.state.revoked_at is None]
    active = non_revoked[0] if non_revoked else None

    output: dict[str, Any] = {
        "mode": mode,
        "state_dir": str(state_dir),
        "treasury": treasury,
        "active_mandate": None,
    }
    if treasury:
        try:
            output["treasury_xsgd_sgd"] = format_sgd(fuji.xsgd_balance(treasury))
            output["treasury_avax"] = f"{fuji.avax_balance_wei(treasury) / 10**18:.6f}"
        except Exception as exc:
            output["treasury_balance_error"] = str(exc)

    if active is not None:
        try:
            agent_xsgd = format_sgd(agent_chain.xsgd_balance(active.terms.agent_wallet))
        except Exception as exc:
            agent_xsgd = f"error: {exc}"
        output["active_mandate"] = {
            "agent_wallet": active.terms.agent_wallet,
            "merchants": sorted(m.value for m in active.terms.merchants),
            "budget_sgd": format_sgd(active.terms.budget),
            "per_purchase_cap_sgd": format_sgd(active.terms.per_purchase_cap),
            "expires_at": active.terms.expires_at,
            "remaining_xsgd_sgd": agent_xsgd,
        }

    audit_result = AuditLog(state_dir / "audit.jsonl").verify()
    match audit_result:
        case AuditValid(count=count, head_hash=head):
            output["audit"] = {"valid": True, "entries": count, "head_hash": head}
        case AuditBroken(line=line, reason=reason):
            output["audit"] = {"valid": False, "broken_line": line, "reason": reason}

    print(json.dumps(output, indent=2))
    return 0


def _cmd_audit_verify() -> int:
    state_dir = resolve_state_dir()
    result = AuditLog(state_dir / "audit.jsonl").verify()
    match result:
        case AuditValid(count=count, head_hash=head_hash):
            print(f"OK: {count} entries verified (head={head_hash})")
            return 0
        case AuditBroken(line=line, reason=reason):
            print(f"BROKEN at line {line}: {reason}", file=sys.stderr)
            return 1


def _cmd_probe() -> int:
    state_dir = resolve_state_dir()
    treasury = _resolve_treasury_address_for_cli()
    fuji = FujiClient()
    records = list_mandates(state_dir)
    active = next((rec for rec in records if rec.state.revoked_at is None), None)

    result: dict[str, Any] = {"fuji": {}, "cardapi_challenge": None}

    if treasury:
        try:
            result["fuji"]["treasury"] = {
                "address": treasury,
                "xsgd_sgd": format_sgd(fuji.xsgd_balance(treasury)),
                "avax": f"{fuji.avax_balance_wei(treasury) / 10**18:.6f}",
            }
        except Exception as exc:
            result["fuji"]["treasury_error"] = str(exc)

    if active is not None:
        try:
            result["fuji"]["active_agent"] = {
                "address": active.terms.agent_wallet,
                "xsgd_sgd": format_sgd(fuji.xsgd_balance(active.terms.agent_wallet)),
            }
        except Exception as exc:
            result["fuji"]["active_agent_error"] = str(exc)

    try:
        result["cardapi_challenge"] = asyncio.run(probe_card_api())
    except CardIssueFailed as exc:
        result["cardapi_error"] = str(exc)

    print(json.dumps(result, indent=2))
    return 0 if result["cardapi_challenge"] is not None else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mandate-gateway",
        description="Mandate Gateway CLI and MCP server for Lazada SG shopping with StraitsX cards.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("new-wallet", help="Generate a new Avalanche EOA keypair.")

    mandate_parser = sub.add_parser("mandate", help="Create, inspect, or revoke spending mandates.")
    mandate_sub = mandate_parser.add_subparsers(dest="mandate_command", required=True)

    create_parser = mandate_sub.add_parser("create", help="Sign and fund a new disposable agent mandate.")
    create_parser.add_argument("--budget", required=True, help="Total budget in SGD (for example 20).")
    create_parser.add_argument("--per-purchase", required=True, help="Per-purchase cap in SGD (5..30).")
    create_parser.add_argument("--ttl-hours", type=float, required=True, help="Mandate lifetime in hours.")
    create_parser.add_argument(
        "--replace",
        action="store_true",
        help="Revoke any currently active mandate while keeping its key file for sweeping.",
    )

    mandate_sub.add_parser("show", help="Show stored mandates and balances.")
    mandate_sub.add_parser("revoke", help="Revoke the active mandate and sweep XSGD from every revoked wallet to treasury.")

    sub.add_parser("status", help="Show treasury, active mandate, and audit chain status.")

    audit_parser = sub.add_parser("audit", help="Inspect the hash-chained audit log.")
    audit_sub = audit_parser.add_subparsers(dest="audit_command", required=True)
    audit_sub.add_parser("verify", help="Verify the hash chain in audit.jsonl.")

    sub.add_parser(
        "probe",
        help="Fetch an unsigned 402 challenge from StraitsX cardapi and print Fuji balances.",
    )
    sub.add_parser("serve", help="Run the Mandate Gateway MCP server over stdio.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "new-wallet":
            return _cmd_new_wallet()
        if args.command == "mandate":
            if args.mandate_command == "create":
                return _cmd_mandate_create(args)
            if args.mandate_command == "show":
                return _cmd_mandate_show()
            if args.mandate_command == "revoke":
                return _cmd_mandate_revoke()
        if args.command == "status":
            return _cmd_status()
        if args.command == "audit" and args.audit_command == "verify":
            return _cmd_audit_verify()
        if args.command == "probe":
            return _cmd_probe()
        if args.command == "serve":
            run_stdio_server()
            return 0
    except (
        ActiveMandateExistsError,
        CardIssueFailed,
        MandateVerificationError,
        ValueError,
        RuntimeError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
