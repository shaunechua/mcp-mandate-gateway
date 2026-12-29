"""Signed spending mandates and deterministic disposable agent wallet derivation."""

from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_account.signers.local import LocalAccount
from eth_typing import ChecksumAddress
from web3 import Web3

from mandate_gateway.domain import (
    ANY_SHOP,
    MAX_CARD_CENTS,
    MIN_CARD_CENTS,
    Cents,
    MerchantId,
    ShopHost,
    format_sgd,
    is_same_or_subdomain,
    parse_shop_host,
)
from mandate_gateway.store import (
    ActiveMandateConflict,
    GatewayStore,
    MandateRow,
    StoreError,
)

FUJI_CHAIN_ID = 43113
MANDATE_DOMAIN_NAME = "MandateGateway"
MANDATE_DOMAIN_VERSION = "1"
_DISPOSABLE_WALLET_SALT = b"MandateGateway:disposable-wallet:v1"
_SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


def derive_agent_account(treasury_private_key: str, index: int) -> LocalAccount:
    """Derive a deterministic disposable EOA from the treasury key and index via HKDF-SHA256."""
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError(f"derivation index must be a non-negative integer: {index!r}")
    ikm = bytes(Account.from_key(treasury_private_key).key)
    prk = hmac.digest(_DISPOSABLE_WALLET_SALT, ikm, "sha256")
    attempt = 0
    while True:
        info = f"chain:{FUJI_CHAIN_ID}:index:{index}:attempt:{attempt}".encode("ascii")
        okm = hmac.digest(prk, info + b"\x01", "sha256")
        scalar = int.from_bytes(okm, "big")
        if 1 <= scalar < _SECP256K1_N:
            return Account.from_key(okm)
        attempt += 1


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
        return any("." in allowed and is_same_or_subdomain(shop, allowed) for allowed in self.merchants)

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
    derivation_index: int | None = None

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
            "expiresAt": terms.expires_at,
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


def _record_to_row(record: MandateRecord) -> MandateRow:
    return MandateRow(
        agent_wallet=normalize_address(record.terms.agent_wallet),
        treasury=normalize_address(record.terms.treasury),
        merchants=tuple(sorted(record.terms.merchants)),
        per_purchase_cap=record.terms.per_purchase_cap,
        budget=record.terms.budget,
        expires_at=record.terms.expires_at,
        nonce=record.terms.nonce,
        signature=record.state.signature,
        revoked_at=record.state.revoked_at,
        agent_private_key=record.state.agent_private_key,
        created_at=record.state.created_at,
        derivation_index=record.state.derivation_index,
    )


def _row_to_record(row: MandateRow) -> MandateRecord:
    try:
        terms = MandateTerms(
            treasury=normalize_address(row.treasury),
            agent_wallet=normalize_address(row.agent_wallet),
            merchants=frozenset(ShopHost(item) for item in row.merchants),
            per_purchase_cap=row.per_purchase_cap,
            budget=row.budget,
            expires_at=row.expires_at,
            nonce=row.nonce,
        )
        state = MandateState(
            signature=row.signature,
            revoked_at=row.revoked_at,
            agent_private_key=row.agent_private_key,
            created_at=row.created_at,
            derivation_index=row.derivation_index,
        )
    except (TypeError, ValueError) as exc:
        raise MandateVerificationError(f"Invalid mandate fields: {exc}") from exc
    return MandateRecord(terms=terms, state=state)


def save_new_mandate(state_dir: Path, record: MandateRecord) -> None:
    try:
        GatewayStore(state_dir).save_mandate(
            _record_to_row(record),
            replace_existing=False,
            record_audit=False,
        )
    except ActiveMandateConflict as exc:
        raise ActiveMandateExistsError(str(exc)) from exc
    except StoreError as exc:
        raise MandateVerificationError(str(exc)) from exc


def list_mandates(state_dir: Path) -> list[MandateRecord]:
    try:
        rows = GatewayStore(state_dir).list_mandates()
    except StoreError as exc:
        raise MandateVerificationError(str(exc)) from exc
    return [_row_to_record(row) for row in rows]


def latest_mandate(state_dir: Path) -> MandateRecord | None:
    """Newest non-revoked mandate, else the newest revoked one. Signature not verified."""
    try:
        row = GatewayStore(state_dir).latest_mandate()
    except StoreError as exc:
        raise MandateVerificationError(str(exc)) from exc
    return None if row is None else _row_to_record(row)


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
    ts = int(time.time()) if revoked_at is None else revoked_at
    try:
        updated_row, _ = GatewayStore(state_dir).revoke_mandate(
            normalize_address(agent_wallet),
            revoked_at=ts,
            record_audit=True,
        )
    except StoreError as exc:
        raise MandateVerificationError(str(exc)) from exc
    return _row_to_record(updated_row)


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
    treasury_account = Account.from_key(treasury_private_key)
    treasury_addr = normalize_address(treasury_account.address)
    store = GatewayStore(state_dir)
    try:
        derivation_index = store.next_derivation_index(treasury_addr)
    except StoreError as exc:
        raise MandateVerificationError(str(exc)) from exc
    agent_account = derive_agent_account(treasury_private_key, derivation_index)

    terms = MandateTerms(
        treasury=treasury_addr,
        agent_wallet=normalize_address(agent_account.address),
        merchants=merchants,
        per_purchase_cap=per_purchase_cap,
        budget=budget,
        expires_at=expires_at,
        nonce="0x" + secrets.token_hex(32),
    )
    signature = sign_mandate(terms, treasury_private_key)

    record = MandateRecord(
        terms=terms,
        state=MandateState(
            signature=signature,
            revoked_at=None,
            agent_private_key="0x" + agent_account.key.hex(),
            created_at=current_ts,
            derivation_index=derivation_index,
        ),
    )
    try:
        revoked_rows = store.save_mandate(
            _record_to_row(record),
            replace_existing=replace_existing,
            revoke_active_at=current_ts,
            record_audit=True,
        )
    except ActiveMandateConflict as exc:
        raise ActiveMandateExistsError(str(exc)) from exc
    except StoreError as exc:
        raise MandateVerificationError(str(exc)) from exc

    return record, [_row_to_record(row) for row in revoked_rows]
