"""Avalanche Fuji RPC and XSGD EIP-3009 chain operations."""

from __future__ import annotations

import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from eth_account import Account
from eth_account.messages import encode_typed_data
from web3 import Web3
from web3.exceptions import Web3Exception
from web3.types import TxParams, Wei

from mandate_gateway.audit import AuditLog
from mandate_gateway.domain import Cents, cents_to_xsgd_units, xsgd_units_to_cents
from mandate_gateway.mandate import (
    FUJI_CHAIN_ID,
    mandate_file_path,
    normalize_address,
    read_mandate_file,
)

FUJI_RPC_URL = "https://api.avax-test.network/ext/bc/C/rpc"
FUJI_NETWORK = "eip155:43113"
XSGD_CONTRACT_ADDRESS = "0xd769410dc8772695A7f55a304d2125320A65c2a5"
STRAITSX_SANDBOX_PAY_TO = "0x99a2B2962a6AC463FBe04664027Fdb3F68bd4Cc8"

# Empirically verified on Avalanche Fuji via read-only eth_call dry run of
# transferWithAuthorization (version="1" reverts "FiatTokenV2: invalid signature",
# version="2" passes signature verification).
XSGD_EIP712_DOMAIN: dict[str, Any] = {
    "name": "XSGD",
    "version": "2",
    "chainId": FUJI_CHAIN_ID,
    "verifyingContract": XSGD_CONTRACT_ADDRESS,
}

_XSGD_ABI: list[dict[str, Any]] = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "transfer",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "name": "authorizationState",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "authorizer", "type": "address"},
            {"name": "nonce", "type": "bytes32"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "name": "transferWithAuthorization",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "from", "type": "address"},
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "validAfter", "type": "uint256"},
            {"name": "validBefore", "type": "uint256"},
            {"name": "nonce", "type": "bytes32"},
            {"name": "v", "type": "uint8"},
            {"name": "r", "type": "bytes32"},
            {"name": "s", "type": "bytes32"},
        ],
        "outputs": [],
    },
]


class FujiError(Exception):
    """Raised when a Fuji RPC or XSGD contract interaction fails."""


class FujiTxUnknown(FujiError):
    """A submission may have succeeded. Check the transaction before retrying."""


@dataclass(frozen=True)
class SignedEip3009:
    authorization: dict[str, Any]
    signature: str
    v: int
    r: bytes
    s: bytes
    nonce: str
    valid_before: int


class ChainClient(Protocol):
    def xsgd_balance(self, address: str) -> Cents: ...
    def authorization_used(self, agent: str, nonce: str) -> bool: ...


class MockChain:
    """Offline ChainClient backed by stored mandate budgets and card_issued audit entries."""

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self._audit = AuditLog.in_state_dir(state_dir)

    def xsgd_balance(self, address: str) -> Cents:
        normalized = normalize_address(address)
        path = mandate_file_path(self._state_dir, normalized)
        if not path.exists():
            return Cents(0)
        record = read_mandate_file(path)
        target = normalized.lower()
        try:
            spent = sum(
                int(entry.data.get("card_amount_cents", 0))
                for entry in self._audit.read_entries()
                if entry.kind == "card_issued"
                and str(entry.data.get("agent_wallet", "")).lower() == target
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise FujiError(f"Cannot compute mock balance from the audit log: {exc}") from exc
        return Cents(max(0, int(record.terms.budget) - spent))

    def authorization_used(self, agent: str, nonce: str) -> bool:
        return False


def parse_bytes32_hex(nonce: str) -> bytes:
    cleaned = nonce[2:] if nonce.startswith(("0x", "0X")) else nonce
    if len(cleaned) != 64:
        raise ValueError(f"Expected 32-byte hex nonce, got length {len(cleaned)}")
    try:
        return bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid hex nonce: {nonce!r}") from exc


def build_eip3009_typed_data(
    *,
    from_address: str,
    to_address: str,
    value: int,
    valid_after: int,
    valid_before: int,
    nonce: str,
    domain: dict[str, Any],
) -> dict[str, Any]:
    nonce_bytes = parse_bytes32_hex(nonce)
    return {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "TransferWithAuthorization": [
                {"name": "from", "type": "address"},
                {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"},
                {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"},
                {"name": "nonce", "type": "bytes32"},
            ],
        },
        "primaryType": "TransferWithAuthorization",
        "domain": {
            "name": str(domain["name"]),
            "version": str(domain["version"]),
            "chainId": int(domain["chainId"]),
            "verifyingContract": normalize_address(str(domain["verifyingContract"])),
        },
        "message": {
            "from": normalize_address(from_address),
            "to": normalize_address(to_address),
            "value": value,
            "validAfter": valid_after,
            "validBefore": valid_before,
            "nonce": nonce_bytes,
        },
    }


def sign_eip3009_transfer(
    signer_private_key: str,
    *,
    to_address: str,
    value: int,
    valid_after: int,
    valid_before: int,
    nonce: str | None = None,
    domain: dict[str, Any] = XSGD_EIP712_DOMAIN,
) -> SignedEip3009:
    account = Account.from_key(signer_private_key)
    nonce_hex = ("0x" + secrets.token_hex(32)) if nonce is None else nonce
    if not nonce_hex.startswith("0x"):
        nonce_hex = "0x" + nonce_hex
    typed_data = build_eip3009_typed_data(
        from_address=account.address,
        to_address=to_address,
        value=value,
        valid_after=valid_after,
        valid_before=valid_before,
        nonce=nonce_hex,
        domain=domain,
    )
    signable = encode_typed_data(full_message=typed_data)
    signed = account.sign_message(signable)
    authorization = {
        "from": normalize_address(account.address),
        "to": normalize_address(to_address),
        "value": str(value),
        "validAfter": str(valid_after),
        "validBefore": str(valid_before),
        "nonce": nonce_hex,
    }
    return SignedEip3009(
        authorization=authorization,
        signature="0x" + signed.signature.hex(),
        v=int(signed.v),
        r=signed.r.to_bytes(32, "big"),
        s=signed.s.to_bytes(32, "big"),
        nonce=nonce_hex,
        valid_before=valid_before,
    )


# ValueError covers RPC endpoints that answer with something other than JSON.
_RPC_ERRORS = (OSError, ValueError, Web3Exception)


def _rpc_call[T](action: str, fn: Callable[[], T]) -> T:
    try:
        return fn()
    except _RPC_ERRORS as exc:
        raise FujiError(f"Fuji {action} failed: {exc}") from exc


class FujiClient:
    def __init__(
        self,
        rpc_url: str | None = None,
        *,
        xsgd_address: str = XSGD_CONTRACT_ADDRESS,
    ) -> None:
        resolved_rpc = rpc_url or os.environ.get("FUJI_RPC_URL") or FUJI_RPC_URL
        self._web3 = Web3(Web3.HTTPProvider(resolved_rpc, request_kwargs={"timeout": 30}))
        self._xsgd_address = normalize_address(xsgd_address)
        self._token = self._web3.eth.contract(address=self._xsgd_address, abi=_XSGD_ABI)

    def avax_balance_wei(self, address: str) -> int:
        account = normalize_address(address)
        return _rpc_call("balance read", lambda: int(self._web3.eth.get_balance(account)))

    def xsgd_balance_units(self, address: str) -> int:
        call = self._token.functions.balanceOf(normalize_address(address)).call
        return _rpc_call("balance read", lambda: int(call()))

    def xsgd_balance(self, address: str) -> Cents:
        return xsgd_units_to_cents(self.xsgd_balance_units(address))

    def authorization_used(self, agent: str, nonce: str) -> bool:
        call = self._token.functions.authorizationState(
            normalize_address(agent),
            parse_bytes32_hex(nonce),
        ).call
        return bool(_rpc_call("authorization lookup", call))

    def _require_gas_balance(self, sender: str, required_wei: int) -> None:
        avax_wei = self.avax_balance_wei(sender)
        if avax_wei == 0 or avax_wei < required_wei:
            raise FujiError(
                f"Treasury {sender} has insufficient Fuji AVAX for gas "
                f"(balance: {avax_wei / 10**18:.6f} AVAX, needed: ~{required_wei / 10**18:.6f} AVAX). "
                "Fund it from the Avalanche Fuji faucet (https://core.app/tools/testnet-faucet/?subnet=c&token=c) "
                "and retry."
            )

    def _submit_contract_tx(
        self,
        contract_fn: Any,
        *,
        sender_private_key: str,
    ) -> str:
        sender_account = Account.from_key(sender_private_key)
        sender = normalize_address(sender_account.address)
        try:
            gas_price = Wei(int(self._web3.eth.gas_price))
            if self.avax_balance_wei(sender) == 0:
                self._require_gas_balance(sender, gas_price * 100_000)

            estimated_gas = int(contract_fn.estimate_gas({"from": sender}))
            gas_limit = int(estimated_gas * 1.2) + 5_000
            self._require_gas_balance(sender, gas_limit * gas_price)

            tx_params: TxParams = {
                "chainId": FUJI_CHAIN_ID,
                "from": sender,
                "nonce": self._web3.eth.get_transaction_count(sender, "pending"),
                "gas": gas_limit,
                "gasPrice": gas_price,
            }
            unsigned_tx = contract_fn.build_transaction(tx_params)
        except _RPC_ERRORS as exc:
            raise FujiError(f"Fuji transaction preparation failed: {exc}") from exc

        signed_tx = sender_account.sign_transaction(unsigned_tx)
        tx_hash_hex = "0x" + signed_tx.hash.hex()
        try:
            tx_hash = self._web3.eth.send_raw_transaction(signed_tx.raw_transaction)
            tx_hash_hex = "0x" + tx_hash.hex()
            receipt = self._web3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
        except _RPC_ERRORS as exc:
            raise FujiTxUnknown(
                f"Fuji transaction {tx_hash_hex} outcome is unknown: {exc}"
            ) from exc

        if receipt.get("status") not in (0, 1):
            raise FujiTxUnknown(f"Fuji transaction {tx_hash_hex} has no valid receipt status")
        if receipt["status"] == 0:
            raise FujiError(f"Transaction reverted on Fuji: {tx_hash_hex}")
        return tx_hash_hex

    def transfer_xsgd(
        self,
        treasury_private_key: str,
        to_address: str,
        amount: Cents,
    ) -> str:
        units = cents_to_xsgd_units(amount)
        if units <= 0:
            raise ValueError("Transfer amount must be positive")
        treasury = normalize_address(Account.from_key(treasury_private_key).address)
        available = self.xsgd_balance_units(treasury)
        if available < units:
            raise FujiError(
                f"Treasury {treasury} has {available / 10**6:.2f} XSGD, "
                f"cannot transfer {units / 10**6:.2f} XSGD"
            )
        fn = self._token.functions.transfer(normalize_address(to_address), units)
        return self._submit_contract_tx(fn, sender_private_key=treasury_private_key)

    def sweep_xsgd(
        self,
        agent_private_key: str,
        treasury_private_key: str,
    ) -> str | None:
        agent = normalize_address(Account.from_key(agent_private_key).address)
        treasury = normalize_address(Account.from_key(treasury_private_key).address)
        balance_units = self.xsgd_balance_units(agent)
        if balance_units == 0:
            return None

        now = int(time.time())
        signed = sign_eip3009_transfer(
            agent_private_key,
            to_address=treasury,
            value=balance_units,
            valid_after=now - 60,
            valid_before=now + 600,
        )
        fn = self._token.functions.transferWithAuthorization(
            agent,
            treasury,
            balance_units,
            now - 60,
            signed.valid_before,
            parse_bytes32_hex(signed.nonce),
            signed.v,
            signed.r,
            signed.s,
        )
        return self._submit_contract_tx(fn, sender_private_key=treasury_private_key)
