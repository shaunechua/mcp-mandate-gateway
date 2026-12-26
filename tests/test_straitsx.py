"""Behavioral tests for the hand-rolled StraitsX HTTP 402 flow."""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

from mandate_gateway.domain import Cents
from mandate_gateway.fuji import (
    FUJI_CHAIN_ID,
    FUJI_NETWORK,
    STRAITSX_SANDBOX_PAY_TO,
    XSGD_CONTRACT_ADDRESS,
    build_eip3009_typed_data,
)
from mandate_gateway.straitsx import (
    CardIssueFailed,
    CardIssueUnknown,
    StraitsXCardIssuer,
    decode_base64_json,
    encode_base64_json,
)

NOW = 1_700_000_000


def _make_requirement(
    *,
    amount: str = "5000000",
    pay_to: str = STRAITSX_SANDBOX_PAY_TO,
    asset: str = XSGD_CONTRACT_ADDRESS,
    network: str = FUJI_NETWORK,
    chain_id: int = FUJI_CHAIN_ID,
    max_timeout: int = 300,
) -> dict[str, Any]:
    return {
        "scheme": "exact",
        "network": network,
        "chainId": chain_id,
        "asset": asset,
        "payTo": pay_to,
        "amount": amount,
        "maxTimeoutSeconds": max_timeout,
        "extra": {
            "name": "XSGD",
            "version": "2",
            "assetTransferMethod": "eip3009",
        },
    }


@pytest.mark.parametrize("version", [1, 2])
def test_straitsx_402_flow_signs_once_recovers_and_echoes_version(version: int) -> None:
    agent = Account.create()
    events: list[str] = []
    signed_headers: list[dict[str, Any]] = []
    requirement = _make_requirement(amount="13000000")
    challenge: dict[str, Any] = {
        "x402Version": version,
        "accepts": [requirement],
    }
    if version == 2:
        challenge["resource"] = {"url": "https://card.straitsx.ai/sandbox/cardapi/issue_card"}

    def handler(request: httpx.Request) -> httpx.Response:
        sig_header = request.headers.get("PAYMENT-SIGNATURE")
        if sig_header is None:
            events.append("challenge_request")
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": encode_base64_json(challenge)},
                json={"error": "Payment Required"},
            )
        events.append("signed_request")
        decoded = decode_base64_json(sig_header)
        signed_headers.append(decoded)
        return httpx.Response(
            200,
            json={
                "card_opaque_id": "opaque_test_123",
                "settlement_tx": "0x" + "ab" * 32,
                "card_html": "<html><body>SENSITIVE_PAN_4111</body></html>",
            },
        )

    def on_signed(nonce: str, valid_before: int) -> None:
        events.append(f"on_signed:{nonce}:{valid_before}")

    issuer = StraitsXCardIssuer(
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )
    issued = asyncio.run(
        issuer.issue_card(
            agent_private_key=agent.key.hex(),
            card_amount=Cents(1300),
            cardholder_name="Agent Shopper",
            on_signed=on_signed,
        )
    )

    assert len(signed_headers) == 1
    assert events[0] == "challenge_request"
    assert events[1].startswith("on_signed:0x")
    assert events[2] == "signed_request"

    payload = signed_headers[0]
    assert payload["x402Version"] == version
    if version == 2:
        assert payload["accepted"] == requirement
        assert payload["accepted"]["chainId"] == FUJI_CHAIN_ID
        assert payload["resource"] == challenge["resource"]
    else:
        assert payload["scheme"] == "exact"
        assert payload["network"] == FUJI_NETWORK

    auth = payload["payload"]["authorization"]
    assert auth["from"].lower() == agent.address.lower()
    assert auth["to"].lower() == STRAITSX_SANDBOX_PAY_TO.lower()
    assert int(auth["value"]) == 13_000_000
    assert int(auth["validBefore"]) == NOW + 300

    typed_data = build_eip3009_typed_data(
        from_address=auth["from"],
        to_address=auth["to"],
        value=int(auth["value"]),
        valid_after=int(auth["validAfter"]),
        valid_before=int(auth["validBefore"]),
        nonce=auth["nonce"],
        domain={
            "name": "XSGD",
            "version": "2",
            "chainId": FUJI_CHAIN_ID,
            "verifyingContract": XSGD_CONTRACT_ADDRESS,
        },
    )
    recovered = Account.recover_message(
        encode_typed_data(full_message=typed_data),
        signature=payload["payload"]["signature"],
    )
    assert recovered.lower() == agent.address.lower()

    assert issued.card_opaque_id == "opaque_test_123"
    assert issued.settlement_tx == "0x" + "ab" * 32
    assert "SENSITIVE_PAN_4111" not in repr(issued)


@pytest.mark.parametrize(
    ("bad_field", "bad_value"),
    [
        ("payTo", "0x000000000000000000000000000000000000dEaD"),
        ("amount", "6000000"),
        ("maxTimeoutSeconds", 86_400),
    ],
)
def test_straitsx_rejects_mismatched_challenge_without_signing(
    bad_field: str,
    bad_value: Any,
) -> None:
    agent = Account.create()
    signed_calls = 0
    on_signed_calls = 0
    requirement = _make_requirement(amount="5000000")
    requirement[bad_field] = bad_value
    challenge = {"x402Version": 2, "accepts": [requirement]}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal signed_calls
        if "PAYMENT-SIGNATURE" in request.headers:
            signed_calls += 1
        return httpx.Response(
            402,
            headers={"PAYMENT-REQUIRED": encode_base64_json(challenge)},
        )

    def on_signed(nonce: str, valid_before: int) -> None:
        nonlocal on_signed_calls
        on_signed_calls += 1

    issuer = StraitsXCardIssuer(
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )
    with pytest.raises(CardIssueFailed):
        asyncio.run(
            issuer.issue_card(
                agent_private_key=agent.key.hex(),
                card_amount=Cents(500),
                cardholder_name="Agent Shopper",
                on_signed=on_signed,
            )
        )

    assert signed_calls == 0
    assert on_signed_calls == 0


@pytest.mark.parametrize(
    "paid_response",
    [
        httpx.Response(502, text="bad gateway"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["unexpected"]),
        httpx.Response(200, json={"card_opaque_id": "c1", "settlement_tx": "", "card_html": "<p>x</p>"}),
    ],
    ids=["502", "non-json", "non-object", "empty-field"],
)
def test_straitsx_raises_unknown_with_nonce_on_ambiguous_paid_response(
    paid_response: httpx.Response,
) -> None:
    agent = Account.create()
    challenge = {"x402Version": 2, "accepts": [_make_requirement(amount="5000000")]}
    recorded: list[tuple[str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "PAYMENT-SIGNATURE" not in request.headers:
            return httpx.Response(
                402,
                headers={"PAYMENT-REQUIRED": encode_base64_json(challenge)},
            )
        return paid_response

    issuer = StraitsXCardIssuer(
        transport=httpx.MockTransport(handler),
        clock=lambda: NOW,
    )
    with pytest.raises(CardIssueUnknown) as exc_info:
        asyncio.run(
            issuer.issue_card(
                agent_private_key=agent.key.hex(),
                card_amount=Cents(500),
                cardholder_name="Agent Shopper",
                on_signed=lambda nonce, valid_before: recorded.append((nonce, valid_before)),
            )
        )

    assert len(recorded) == 1
    assert exc_info.value.nonce == recorded[0][0]
    assert exc_info.value.valid_before == recorded[0][1]


@pytest.mark.parametrize("bad_name", ["A", "Agent123", "   ", "A" * 27, "Agent-Shopper"])
def test_straitsx_rejects_invalid_cardholder_name_before_signing(bad_name: str) -> None:
    requests: list[httpx.Request] = []
    signed: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    issuer = StraitsXCardIssuer(transport=httpx.MockTransport(handler), clock=lambda: NOW)
    with pytest.raises(CardIssueFailed):
        asyncio.run(
            issuer.issue_card(
                agent_private_key=Account.create().key.hex(),
                card_amount=Cents(500),
                cardholder_name=bad_name,
                on_signed=lambda nonce, valid_before: signed.append(nonce),
            )
        )

    assert requests == []
    assert signed == []


@pytest.mark.parametrize(
    "bad_header",
    [
        "a",
        "e30=!!!",
        "\u00e9",
        base64.b64encode(b"\xff\xfe").decode("ascii"),
        base64.b64encode(b"{bad json").decode("ascii"),
        base64.b64encode(b"[1, 2]").decode("ascii"),
    ],
)
def test_decode_base64_json_rejects_malformed_inputs(bad_header: str) -> None:
    with pytest.raises(CardIssueFailed):
        decode_base64_json(bad_header)
