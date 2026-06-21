import asyncio
import base64
import json
import os
import secrets
import time
from typing import Any

import httpx
from dotenv import load_dotenv
from eth_account import Account
from eth_account.messages import encode_typed_data
from web3 import Web3


CARD_API_URL = "https://card.straitsx.ai/sandbox/cardapi/issue_card"

EXPECTED_CHAIN_ID = 43113
EXPECTED_NETWORK = "eip155:43113"
EXPECTED_ASSET = "0xd769410dc8772695a7f55a304d2125320a65c2a5"
EXPECTED_PAY_TO = "0x99a2B2962a6AC463FBe04664027Fdb3F68bd4Cc8"
EXPECTED_AMOUNT = "5000000"

REQUEST_BODY = {
    "amount_sgd": 5,
    "cardholder_name": "Shaune Chua",
}


def decode_base64_json(encoded_value: str) -> dict[str, Any]:
    padding = "=" * (-len(encoded_value) % 4)
    decoded = base64.b64decode(encoded_value + padding)
    return json.loads(decoded.decode("utf-8"))


def encode_base64_json(value: dict[str, Any]) -> str:
    encoded = json.dumps(
        value,
        separators=(",", ":"),
    ).encode("utf-8")

    return base64.b64encode(encoded).decode("ascii")


def validate_requirement(requirement: dict[str, Any]) -> None:
    if requirement["network"] != EXPECTED_NETWORK:
        raise RuntimeError("Unexpected payment network")

    if requirement["chainId"] != EXPECTED_CHAIN_ID:
        raise RuntimeError("Unexpected chain ID")

    if requirement["scheme"] != "exact":
        raise RuntimeError("Unexpected payment scheme")

    if requirement["extra"]["assetTransferMethod"] != "eip3009":
        raise RuntimeError("Unexpected transfer method")

    if requirement["asset"].lower() != EXPECTED_ASSET.lower():
        raise RuntimeError("Unexpected XSGD contract")

    if requirement["payTo"].lower() != EXPECTED_PAY_TO.lower():
        raise RuntimeError("Unexpected payment recipient")

    if str(requirement["amount"]) != EXPECTED_AMOUNT:
        raise RuntimeError("Unexpected payment amount")


def create_payment_signature(
    requirement: dict[str, Any],
    private_key: str,
    wallet_address: str,
) -> str:
    account = Account.from_key(private_key)

    if account.address.lower() != wallet_address.lower():
        raise RuntimeError(
            "WALLET_PRIVATE_KEY does not match WALLET_ADDRESS"
        )

    current_time = int(time.time())

    authorization = {
        "from": Web3.to_checksum_address(wallet_address),
        "to": Web3.to_checksum_address(requirement["payTo"]),
        "value": int(requirement["amount"]),
        "validAfter": current_time - 10,
        "validBefore": current_time
        + int(requirement["maxTimeoutSeconds"]),
        "nonce": "0x" + secrets.token_hex(32),
    }

    typed_data = {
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
            "name": requirement["extra"]["name"],
            "version": requirement["extra"]["version"],
            "chainId": requirement["chainId"],
            "verifyingContract": Web3.to_checksum_address(
                requirement["asset"]
            ),
        },
        "message": authorization,
    }

    signable_message = encode_typed_data(full_message=typed_data)
    signed_message = account.sign_message(signable_message)

    payment_payload = {
        "x402Version": 1,
        "scheme": requirement["scheme"],
        "network": requirement["network"],
        "payload": {
            "signature": signed_message.signature.hex(),
            "authorization": authorization,
        },
    }

    return encode_base64_json(payment_payload)


async def main() -> None:
    load_dotenv()

    wallet_address = os.getenv("WALLET_ADDRESS")
    private_key = os.getenv("WALLET_PRIVATE_KEY")

    if not wallet_address:
        raise RuntimeError("WALLET_ADDRESS is missing from .env")

    if not private_key:
        raise RuntimeError("WALLET_PRIVATE_KEY is missing from .env")

    async with httpx.AsyncClient(timeout=60) as client:
        request_body = {
            "amount_sgd": 5,
            "cardholder_name": "Shaune Chua",
        }

        print("Request body:", json.dumps(request_body))
        print(
            "amount_sgd type:",
            type(request_body["amount_sgd"]).__name__,
        )

        challenge_response = await client.post(
            CARD_API_URL,
            json=request_body.copy(),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )

        print(
            "Challenge response status:",
            challenge_response.status_code,
        )
        print(
            "Challenge response body:",
            challenge_response.text,
        )

        if challenge_response.status_code != 402:
            raise RuntimeError(
                "Expected the initial request to return HTTP 402"
            )

        encoded_requirement = challenge_response.headers.get(
            "PAYMENT-REQUIRED"
        )

        if not encoded_requirement:
            raise RuntimeError("PAYMENT-REQUIRED header is missing")

        challenge = decode_base64_json(encoded_requirement)
        print(
            "Decoded challenge:",
            json.dumps(challenge, indent=2),
        )

        requirements = challenge.get("accepts", [])
        if len(requirements) != 1:
            raise RuntimeError(
                "Expected exactly one payment requirement"
            )

        requirement = requirements[0]

        if not requirement.get("amount"):
            raise RuntimeError(
                "Server returned an empty payment amount. "
                "Do not sign this challenge."
            )

        validate_requirement(requirement)

        payment_signature = create_payment_signature(
            requirement=requirement,
            private_key=private_key,
            wallet_address=wallet_address,
        )

        print("Submitting signed payment")

        paid_response = await client.post(
            CARD_API_URL,
            json=request_body.copy(),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "PAYMENT-SIGNATURE": payment_signature,
            },
        )

        print("Paid response status:", paid_response.status_code)
        print("Paid response body:", paid_response.text)

        if paid_response.is_error:
            raise RuntimeError("Card payment failed")

        result = paid_response.json()

        safe_result = {
            "card_opaque_id": result.get("card_opaque_id"),
            "settlement_tx": result.get("settlement_tx"),
            "card_html_received": bool(result.get("card_html")),
        }

        print(json.dumps(safe_result, indent=2))


if __name__ == "__main__":
    asyncio.run(main())