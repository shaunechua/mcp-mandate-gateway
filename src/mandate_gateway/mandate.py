"""Signed spending mandates and disposable agent wallet storage."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import secrets
import time
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_typing import ChecksumAddress
from web3 import Web3

from mandate_gateway.domain import (
    ANY_SHOP,
    Cents,
    MAX_CARD_CENTS,
    MIN_CARD_CENTS,
    MerchantId,
    ShopHost,
    format_sgd,
    parse_shop_host,
)

FUJI_CHAIN_ID = 43113
MANDATE_DOMAIN_NAME = "MandateGateway"
MANDATE_DOMAIN_VERSION = "1"


class MandateVerificationError(Exception):
    """Raised when a mandate signature or trust anchor fails verification."""


class ActiveMandateExistsError(Exception):
    """Raised when creating a mandate while a non-revoked mandate is active."""


@dataclass(frozen=True)
class MandateTerms:
    treasury: str
    agent_wallet: str
    merchants: frozenset[ShopHost]
    per_purchase_cap: Cents
    budget: Cents
    expires_at: int
    nonce: str

    def serialized_merchants(self) -> str:
        return ",".join(sorted(self.merchants))

    def allows(self, shop: ShopHost) -> bool:
        if ANY_SHOP in self.merchants:
            return True
        for allowed in self.merchants:
            if "." not in allowed:
                continue
            if shop == allowed or shop.endswith(f".{allowed}"):
                return True
        return False

    def summary(self) -> dict[str, Any]:
        return {
            "agent_wallet": self.agent_wallet,
            "merchants": sorted(self.merchants),
            "budget_sgd": format_sgd(self.budget),
            "per_purchase_cap_sgd": format_sgd(self.per_purchase_cap),
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class MandateState:
    signature: str
    revoked_at: int | None
    agent_private_key: str = ""
    created_at: int = 0

    def __repr__(self) -> str:
        return (
            f"MandateState(signature={self.signature!r}, "
            f"revoked_at={self.revoked_at!r}, created_at={self.created_at!r})"
        )


@dataclass(frozen=True)
class MandateRecord:
    terms: MandateTerms
    state: MandateState


def normalize_address(address: str) -> ChecksumAddress:
    if not isinstance(address, str) or not Web3.is_address(address):
        raise ValueError(f"Invalid Ethereum address: {address!r}")
    return Web3.to_checksum_address(address)


def validate_mandate_terms(terms: MandateTerms) -> None:
    normalize_address(terms.treasury)
    normalize_address(terms.agent_wallet)
    if not terms.merchants:
        raise ValueError("Mandate must allow at least one shop")
    for entry in terms.merchants:
        if entry == ANY_SHOP:
            continue
        if not isinstance(entry, str) or parse_shop_host(entry) != entry:
            raise ValueError(
                f"Mandate shop entry must be 'any' or a normalized shop host: {entry!r}"
            )
    cap = int(terms.per_purchase_cap)
    budget = int(terms.budget)
    if budget < int(MIN_CARD_CENTS):
        raise ValueError(f"Budget must be at least {int(MIN_CARD_CENTS)} cents")
    upper_cap = min(budget, int(MAX_CARD_CENTS))
    if cap < int(MIN_CARD_CENTS) or cap > upper_cap:
        raise ValueError(
            f"per_purchase_cap must be between {int(MIN_CARD_CENTS)} and {upper_cap} cents"
        )
    if terms.expires_at <= 0:
        raise ValueError("expires_at must be a positive unix timestamp")
    if not terms.nonce:
        raise ValueError("nonce must be non-empty")


def build_mandate_typed_data(terms: MandateTerms) -> dict[str, Any]:
    return {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
            ],
            "Mandate": [
                {"name": "treasury", "type": "address"},
                {"name": "agentWallet", "type": "address"},
                {"name": "merchants", "type": "string"},
                {"name": "perPurchaseCapCents", "type": "uint256"},
                {"name": "budgetCents", "type": "uint256"},
                {"name": "expiresAt", "type": "uint256"},
                {"name": "nonce", "type": "string"},
            ],
        },
        "primaryType": "Mandate",
        "domain": {
            "name": MANDATE_DOMAIN_NAME,
            "version": MANDATE_DOMAIN_VERSION,
            "chainId": FUJI_CHAIN_ID,
        },
        "message": {
            "treasury": normalize_address(terms.treasury),
            "agentWallet": normalize_address(terms.agent_wallet),
            "merchants": terms.serialized_merchants(),
            "perPurchaseCapCents": int(terms.per_purchase_cap),
            "budgetCents": int(terms.budget),
            "expiresAt": int(terms.expires_at),
            "nonce": terms.nonce,
        },
    }


def sign_mandate(terms: MandateTerms, treasury_private_key: str) -> str:
    validate_mandate_terms(terms)
    signer = Account.from_key(treasury_private_key)
    expected = normalize_address(terms.treasury)
    if signer.address.lower() != expected.lower():
        raise ValueError("Treasury private key does not match terms.treasury")
    signable = encode_typed_data(full_message=build_mandate_typed_data(terms))
    signed = signer.sign_message(signable)
    return "0x" + signed.signature.hex()


def verify_mandate(
    terms: MandateTerms,
    signature: str,
    *,
    expected_treasury: str,
) -> None:
    try:
        anchor = normalize_address(expected_treasury)
        terms_treasury = normalize_address(terms.treasury)
    except ValueError as exc:
        raise MandateVerificationError(str(exc)) from exc

    if terms_treasury.lower() != anchor.lower():
        raise MandateVerificationError(
            f"Mandate treasury {terms_treasury} does not match expected anchor {anchor}"
        )

    try:
        signable = encode_typed_data(full_message=build_mandate_typed_data(terms))
        recovered = Account.recover_message(signable, signature=signature)
    except Exception as exc:
        raise MandateVerificationError(f"Invalid mandate signature: {exc}") from exc

    if recovered.lower() != anchor.lower():
        raise MandateVerificationError(
            f"Mandate signature recovered to {recovered}, expected {anchor}"
        )


def mandates_dir(state_dir: Path) -> Path:
    return state_dir / "mandates"


def mandate_file_path(state_dir: Path, agent_wallet: str) -> Path:
    return mandates_dir(state_dir) / f"{normalize_address(agent_wallet)}.json"


def _serialize_record(record: MandateRecord) -> dict[str, Any]:
    return {
        "terms": {
            "treasury": normalize_address(record.terms.treasury),
            "agent_wallet": normalize_address(record.terms.agent_wallet),
            "merchants": sorted(record.terms.merchants),
            "per_purchase_cap": int(record.terms.per_purchase_cap),
            "budget": int(record.terms.budget),
            "expires_at": int(record.terms.expires_at),
            "nonce": record.terms.nonce,
        },
        "state": {
            "signature": record.state.signature,
            "revoked_at": record.state.revoked_at,
            "agent_private_key": record.state.agent_private_key,
            "created_at": record.state.created_at,
        },
    }


def _deserialize_record(raw: dict[str, Any]) -> MandateRecord:
    if not isinstance(raw, dict) or "terms" not in raw or "state" not in raw:
        raise MandateVerificationError("Malformed mandate file structure")
    terms_raw = raw["terms"]
    state_raw = raw["state"]
    if not isinstance(terms_raw, dict) or not isinstance(state_raw, dict):
        raise MandateVerificationError("Malformed mandate file sections")

    try:
        merchants_list = terms_raw["merchants"]
        if not isinstance(merchants_list, list) or not all(
            isinstance(item, str) for item in merchants_list
        ):
            raise ValueError("merchants must be a list of strings")
        merchants = frozenset(ShopHost(item) for item in merchants_list)
        terms = MandateTerms(
            treasury=normalize_address(terms_raw["treasury"]),
            agent_wallet=normalize_address(terms_raw["agent_wallet"]),
            merchants=merchants,
            per_purchase_cap=Cents(int(terms_raw["per_purchase_cap"])),
            budget=Cents(int(terms_raw["budget"])),
            expires_at=int(terms_raw["expires_at"]),
            nonce=str(terms_raw["nonce"]),
        )
        revoked_raw = state_raw.get("revoked_at")
        revoked_at = None if revoked_raw is None else int(revoked_raw)
        state = MandateState(
            signature=str(state_raw["signature"]),
            revoked_at=revoked_at,
            agent_private_key=str(state_raw.get("agent_private_key", "")),
            created_at=int(state_raw.get("created_at", 0)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise MandateVerificationError(f"Invalid mandate fields: {exc}") from exc

    return MandateRecord(terms=terms, state=state)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    content = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp_path.write_text(content, encoding="utf-8")
    if os.name != "nt":
        os.chmod(tmp_path, 0o600)
    tmp_path.replace(path)


def save_new_mandate(state_dir: Path, record: MandateRecord) -> Path:
    path = mandate_file_path(state_dir, record.terms.agent_wallet)
    if path.exists():
        raise FileExistsError(f"Mandate file already exists for {record.terms.agent_wallet}")
    _write_json_atomic(path, _serialize_record(record))
    return path


def read_mandate_file(path: Path) -> MandateRecord:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MandateVerificationError(f"Cannot read mandate file {path}: {exc}") from exc
    return _deserialize_record(raw)


def list_mandates(state_dir: Path) -> list[MandateRecord]:
    directory = mandates_dir(state_dir)
    if not directory.exists():
        return []
    records = [read_mandate_file(path) for path in sorted(directory.glob("*.json"))]
    records.sort(key=lambda rec: (rec.state.created_at, rec.terms.agent_wallet), reverse=True)
    return records


def latest_mandate(state_dir: Path) -> MandateRecord | None:
    """Newest non-revoked mandate, else the newest revoked one. Signature not verified."""
    records = list_mandates(state_dir)
    return next(
        (rec for rec in records if rec.state.revoked_at is None),
        records[0] if records else None,
    )


def load_latest_mandate(state_dir: Path, *, expected_treasury: str) -> MandateRecord | None:
    record = latest_mandate(state_dir)
    if record is not None:
        verify_mandate(record.terms, record.state.signature, expected_treasury=expected_treasury)
    return record


def mark_mandate_revoked(
    state_dir: Path,
    agent_wallet: str,
    *,
    revoked_at: int | None = None,
) -> MandateRecord:
    path = mandate_file_path(state_dir, agent_wallet)
    record = read_mandate_file(path)
    if record.state.revoked_at is not None:
        return record
    ts = int(time.time()) if revoked_at is None else revoked_at
    updated = MandateRecord(
        terms=record.terms,
        state=replace(record.state, revoked_at=ts),
    )
    _write_json_atomic(path, _serialize_record(updated))
    return updated


def create_mandate(
    state_dir: Path,
    *,
    treasury_private_key: str,
    budget: Cents,
    per_purchase_cap: Cents,
    expires_at: int,
    merchants: frozenset[ShopHost] = frozenset({MerchantId.LAZADA.shop}),
    replace_existing: bool = False,
    now: int | None = None,
) -> tuple[MandateRecord, list[MandateRecord]]:
    current_ts = int(time.time()) if now is None else now
    existing = list_mandates(state_dir)
    active = [rec for rec in existing if rec.state.revoked_at is None]
    if active and not replace_existing:
        raise ActiveMandateExistsError(
            f"Active mandate already exists for {active[0].terms.agent_wallet}; "
            "pass --replace to revoke it first"
        )

    treasury_account = Account.from_key(treasury_private_key)
    agent_account = Account.create()

    terms = MandateTerms(
        treasury=normalize_address(treasury_account.address),
        agent_wallet=normalize_address(agent_account.address),
        merchants=merchants,
        per_purchase_cap=per_purchase_cap,
        budget=budget,
        expires_at=expires_at,
        nonce="0x" + secrets.token_hex(32),
    )
    signature = sign_mandate(terms, treasury_private_key)

    revoked_records: list[MandateRecord] = []
    if replace_existing:
        for old in active:
            revoked_records.append(
                mark_mandate_revoked(state_dir, old.terms.agent_wallet, revoked_at=current_ts)
            )

    created_at = current_ts
    if existing:
        max_existing = max(rec.state.created_at for rec in existing)
        if created_at <= max_existing:
            created_at = max_existing + 1

    record = MandateRecord(
        terms=terms,
        state=MandateState(
            signature=signature,
            revoked_at=None,
            agent_private_key="0x" + agent_account.key.hex(),
            created_at=created_at,
        ),
    )
    save_new_mandate(state_dir, record)
    return record, revoked_records
