"""StraitsX one-time card issuing over hand-rolled HTTP 402 x402 flow and mock mode."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import html
import json
import os
import re
import secrets
import time
from typing import Any, Protocol

import httpx

from mandate_gateway.domain import (
    Cents,
    GatewayMode,
    MAX_CARD_CENTS,
    MIN_CARD_CENTS,
    cents_to_xsgd_units,
    format_sgd,
)
from mandate_gateway.fuji import (
    FUJI_CHAIN_ID,
    FUJI_NETWORK,
    STRAITSX_SANDBOX_PAY_TO,
    XSGD_CONTRACT_ADDRESS,
    sign_eip3009_transfer,
)
from mandate_gateway.mandate import normalize_address

STRAITSX_SANDBOX_ISSUE_URL = "https://card.straitsx.ai/sandbox/cardapi/issue_card"
DEFAULT_CARDHOLDER_NAME = "Agent Shopper"
MAX_ALLOWED_TIMEOUT_SECONDS = 900
_CARDHOLDER_NAME_RE = re.compile(r"^[A-Za-z ]{2,26}\Z")


class CardIssueFailed(Exception):
    """Issuance failed before settlement (nothing signed or server rejected before settling)."""


class CardIssueUnknown(Exception):
    """Signed authorization was transmitted but the settlement outcome is unknown."""

    def __init__(self, message: str, *, nonce: str, valid_before: int) -> None:
        super().__init__(message)
        self.nonce = nonce
        self.valid_before = valid_before


@dataclass(frozen=True)
class IssuedCard:
    card_opaque_id: str
    settlement_tx: str
    card_html: str = field(repr=False)


class CardIssuer(Protocol):
    async def issue_card(
        self,
        *,
        agent_private_key: str,
        card_amount: Cents,
        cardholder_name: str,
        on_signed: Callable[[str, int], None],
    ) -> IssuedCard: ...


def validate_cardholder_name(name: str) -> str:
    if not isinstance(name, str) or not _CARDHOLDER_NAME_RE.match(name) or not name.strip():
        raise CardIssueFailed(
            f"Invalid CARDHOLDER_NAME {name!r}: must match ^[A-Za-z ]{{2,26}}$ and contain letters"
        )
    return name


def resolve_cardholder_name(override: str | None = None) -> str:
    raw = override if override is not None else os.environ.get("CARDHOLDER_NAME", DEFAULT_CARDHOLDER_NAME)
    return validate_cardholder_name(raw)


def _validate_card_amount(card_amount: Cents) -> int:
    cents = int(card_amount)
    if cents < int(MIN_CARD_CENTS) or cents > int(MAX_CARD_CENTS) or cents % 100 != 0:
        raise CardIssueFailed(
            f"Invalid card_amount {cents} cents: must be whole SGD between $5 and $30"
        )
    return cents // 100


def decode_base64_json(encoded: str) -> dict[str, Any]:
    try:
        padding = "=" * (-len(encoded) % 4)
        decoded = base64.b64decode(encoded + padding)
        parsed = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        raise CardIssueFailed(f"Malformed PAYMENT-REQUIRED header: {exc}") from exc
    if not isinstance(parsed, dict):
        raise CardIssueFailed("PAYMENT-REQUIRED payload must decode to a JSON object")
    return parsed


def encode_base64_json(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def describe_http_error(exc: httpx.HTTPError, timeout: float) -> str:
    # Async httpx timeouts carry an empty message, so name the exception type.
    if isinstance(exc, httpx.TimeoutException):
        return f"{type(exc).__name__}, no response within {timeout:g}s"
    return f"{type(exc).__name__}, {exc}" if str(exc) else type(exc).__name__


def _extract_challenge_requirement(
    challenge: dict[str, Any],
    *,
    expected_units: int,
    expected_pay_to: str,
    expected_asset: str,
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    version = challenge.get("x402Version")
    if version not in (1, 2):
        raise CardIssueFailed(f"Unsupported x402Version: {version!r}")

    accepts = challenge.get("accepts")
    if not isinstance(accepts, list) or not accepts or not isinstance(accepts[0], dict):
        raise CardIssueFailed("PAYMENT-REQUIRED missing payment requirement in accepts[0]")

    req = accepts[0]

    if req.get("scheme") != "exact":
        raise CardIssueFailed(f"Unexpected payment scheme: {req.get('scheme')!r}")

    if req.get("network") != FUJI_NETWORK:
        raise CardIssueFailed(f"Unexpected payment network: {req.get('network')!r}")

    if "chainId" in req and req["chainId"] != FUJI_CHAIN_ID:
        raise CardIssueFailed(f"Unexpected chainId: {req.get('chainId')!r}")

    asset = req.get("asset")
    if not isinstance(asset, str) or asset.lower() != expected_asset.lower():
        raise CardIssueFailed(f"Unexpected payment asset: {asset!r}")

    pay_to = req.get("payTo")
    if not isinstance(pay_to, str) or pay_to.lower() != expected_pay_to.lower():
        raise CardIssueFailed(f"Unexpected payTo address: {pay_to!r}")

    raw_amount = req["amount"] if "amount" in req else req.get("maxAmountRequired")
    if raw_amount is None or isinstance(raw_amount, bool):
        raise CardIssueFailed("Payment requirement missing amount")
    try:
        challenge_units = int(str(raw_amount))
    except ValueError as exc:
        raise CardIssueFailed(f"Invalid challenge amount: {raw_amount!r}") from exc
    if challenge_units != expected_units:
        raise CardIssueFailed(
            f"Challenge amount {challenge_units} does not match expected {expected_units}"
        )

    raw_timeout = req.get("maxTimeoutSeconds")
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int):
        raise CardIssueFailed(f"Invalid maxTimeoutSeconds: {raw_timeout!r}")
    if raw_timeout < 1 or raw_timeout > MAX_ALLOWED_TIMEOUT_SECONDS:
        raise CardIssueFailed(
            f"maxTimeoutSeconds {raw_timeout} outside allowed range 1..{MAX_ALLOWED_TIMEOUT_SECONDS}"
        )

    extra = req.get("extra")
    if not isinstance(extra, dict):
        raise CardIssueFailed("Payment requirement missing extra metadata")
    if extra.get("assetTransferMethod") != "eip3009":
        raise CardIssueFailed(
            f"Unsupported assetTransferMethod: {extra.get('assetTransferMethod')!r}"
        )
    domain_name = extra.get("name")
    domain_version = extra.get("version")
    if not isinstance(domain_name, str) or not domain_name:
        raise CardIssueFailed("Payment requirement extra.name missing")
    if not isinstance(domain_version, str) or not domain_version:
        raise CardIssueFailed("Payment requirement extra.version missing")

    domain = {
        "name": domain_name,
        "version": domain_version,
        "chainId": FUJI_CHAIN_ID,
        "verifyingContract": normalize_address(asset),
    }
    return version, req, domain


def _build_payment_payload(
    *,
    version: int,
    challenge: dict[str, Any],
    requirement: dict[str, Any],
    signature: str,
    authorization: dict[str, Any],
) -> dict[str, Any]:
    inner_payload = {
        "signature": signature,
        "authorization": authorization,
    }
    if version == 1:
        return {
            "x402Version": 1,
            "scheme": requirement["scheme"],
            "network": requirement["network"],
            "payload": inner_payload,
        }

    payload: dict[str, Any] = {
        "x402Version": 2,
        "accepted": dict(requirement),
        "payload": inner_payload,
    }
    if "resource" in challenge and challenge["resource"] is not None:
        payload["resource"] = challenge["resource"]
    return payload


async def probe_card_api(
    *,
    issue_url: str = STRAITSX_SANDBOX_ISSUE_URL,
    amount_sgd: int = 5,
    cardholder_name: str = DEFAULT_CARDHOLDER_NAME,
    timeout: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    validate_cardholder_name(cardholder_name)
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        try:
            response = await client.post(
                issue_url,
                json={"amount_sgd": amount_sgd, "cardholder_name": cardholder_name},
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise CardIssueFailed(
                f"Cannot reach StraitsX card API ({issue_url}): {describe_http_error(exc, timeout)}"
            ) from exc

    if response.status_code != 402:
        raise CardIssueFailed(
            f"Expected HTTP 402 from {issue_url}, received {response.status_code}"
        )
    header = response.headers.get("PAYMENT-REQUIRED")
    if not header:
        raise CardIssueFailed("HTTP 402 response missing PAYMENT-REQUIRED header")
    return decode_base64_json(header)


class StraitsXCardIssuer:
    def __init__(
        self,
        *,
        issue_url: str = STRAITSX_SANDBOX_ISSUE_URL,
        expected_pay_to: str = STRAITSX_SANDBOX_PAY_TO,
        expected_asset: str = XSGD_CONTRACT_ADDRESS,
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self._issue_url = issue_url
        self._expected_pay_to = normalize_address(expected_pay_to)
        self._expected_asset = normalize_address(expected_asset)
        self._timeout = timeout
        self._transport = transport
        self._clock = clock or (lambda: int(time.time()))

    async def issue_card(
        self,
        *,
        agent_private_key: str,
        card_amount: Cents,
        cardholder_name: str,
        on_signed: Callable[[str, int], None],
    ) -> IssuedCard:
        validated_name = validate_cardholder_name(cardholder_name)
        amount_sgd = _validate_card_amount(card_amount)
        expected_units = cents_to_xsgd_units(card_amount)
        body = {
            "amount_sgd": amount_sgd,
            "cardholder_name": validated_name,
        }
        base_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            try:
                challenge_resp = await client.post(
                    self._issue_url,
                    json=body,
                    headers=base_headers,
                )
            except httpx.HTTPError as exc:
                raise CardIssueFailed(
                    f"Failed to fetch StraitsX payment challenge: {describe_http_error(exc, self._timeout)}"
                ) from exc

            if challenge_resp.status_code != 402:
                raise CardIssueFailed(
                    f"Expected HTTP 402 challenge, received {challenge_resp.status_code}"
                )

            encoded_challenge = challenge_resp.headers.get("PAYMENT-REQUIRED")
            if not encoded_challenge:
                raise CardIssueFailed("HTTP 402 response missing PAYMENT-REQUIRED header")

            challenge = decode_base64_json(encoded_challenge)
            version, requirement, domain = _extract_challenge_requirement(
                challenge,
                expected_units=expected_units,
                expected_pay_to=self._expected_pay_to,
                expected_asset=self._expected_asset,
            )

            now = self._clock()
            valid_after = now - 10
            valid_before = now + int(requirement["maxTimeoutSeconds"])
            signed = sign_eip3009_transfer(
                agent_private_key,
                to_address=self._expected_pay_to,
                value=expected_units,
                valid_after=valid_after,
                valid_before=valid_before,
                domain=domain,
            )
            payment_payload = _build_payment_payload(
                version=version,
                challenge=challenge,
                requirement=requirement,
                signature=signed.signature,
                authorization=signed.authorization,
            )
            payment_header = encode_base64_json(payment_payload)

            on_signed(signed.nonce, signed.valid_before)

            try:
                paid_resp = await client.post(
                    self._issue_url,
                    json=body,
                    headers={**base_headers, "PAYMENT-SIGNATURE": payment_header},
                )
            except httpx.HTTPError as exc:
                raise CardIssueUnknown(
                    f"Signed payment was sent but HTTP response failed: {describe_http_error(exc, self._timeout)}",
                    nonce=signed.nonce,
                    valid_before=signed.valid_before,
                ) from exc

        if 400 <= paid_resp.status_code < 500:
            raise CardIssueFailed(
                f"StraitsX rejected payment before settlement (HTTP {paid_resp.status_code})"
            )

        if paid_resp.status_code >= 500 or not paid_resp.is_success:
            raise CardIssueUnknown(
                f"StraitsX returned ambiguous HTTP {paid_resp.status_code} after payment submission",
                nonce=signed.nonce,
                valid_before=signed.valid_before,
            )

        try:
            data = paid_resp.json()
        except ValueError as exc:
            raise CardIssueUnknown(
                "StraitsX returned non-JSON body after payment submission",
                nonce=signed.nonce,
                valid_before=signed.valid_before,
            ) from exc

        if not isinstance(data, dict):
            raise CardIssueUnknown(
                "StraitsX returned unexpected response shape after payment submission",
                nonce=signed.nonce,
                valid_before=signed.valid_before,
            )

        opaque_id = data.get("card_opaque_id")
        settlement_tx = data.get("settlement_tx")
        card_html = data.get("card_html")
        if (
            not isinstance(opaque_id, str)
            or not opaque_id
            or not isinstance(settlement_tx, str)
            or not settlement_tx
            or not isinstance(card_html, str)
            or not card_html
        ):
            raise CardIssueUnknown(
                "StraitsX response missing card_opaque_id, settlement_tx, or card_html",
                nonce=signed.nonce,
                valid_before=signed.valid_before,
            )

        return IssuedCard(
            card_opaque_id=opaque_id,
            settlement_tx=settlement_tx,
            card_html=card_html,
        )


class MockCardIssuer:
    """Offline mock card issuer for UI rehearsal and tests. Moves no funds."""

    def __init__(self, *, clock: Callable[[], int] | None = None) -> None:
        self._clock = clock or (lambda: int(time.time()))

    async def issue_card(
        self,
        *,
        agent_private_key: str,
        card_amount: Cents,
        cardholder_name: str,
        on_signed: Callable[[str, int], None],
    ) -> IssuedCard:
        validated_name = validate_cardholder_name(cardholder_name)
        _validate_card_amount(card_amount)
        nonce = "0x" + secrets.token_hex(32)
        valid_before = self._clock() + 300
        on_signed(nonce, valid_before)

        opaque_id = f"mock_card_{secrets.token_hex(8)}"
        settlement_tx = "0x" + "0" * 64
        safe_name = html.escape(validated_name)
        safe_amount = html.escape(format_sgd(card_amount))
        card_html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>Demo Mock Card</title>"
            "<style>body{font-family:system-ui,sans-serif;padding:2rem;background:#111;color:#fff;}"
            ".banner{background:#b91c1c;padding:0.75rem 1rem;font-weight:700;border-radius:6px;}"
            ".card{margin-top:1.5rem;padding:1.5rem;border:2px dashed #f59e0b;border-radius:12px;"
            "max-width:420px;background:#1f2937;}</style></head><body>"
            "<div class='banner'>DEMO MOCK CARD, NOT ISSUED BY STRAITSX</div>"
            "<div class='card'>"
            "<h2>Mock One-Time Card (No Funds Moved)</h2>"
            f"<p><strong>Amount:</strong> S${safe_amount}</p>"
            f"<p><strong>Cardholder:</strong> {safe_name}</p>"
            "<p><strong>PAN:</strong> 4000 0000 0000 0000 (placeholder)</p>"
            "<p><strong>Expiry / CVV:</strong> 12/30 / 000</p>"
            "</div></body></html>"
        )
        return IssuedCard(
            card_opaque_id=opaque_id,
            settlement_tx=settlement_tx,
            card_html=card_html,
        )


def build_card_issuer(mode: GatewayMode = "live") -> CardIssuer:
    if mode == "live":
        return StraitsXCardIssuer()
    if mode == "mock":
        return MockCardIssuer()
    raise ValueError(f"Unknown gateway mode: {mode!r} (expected 'live' or 'mock')")
