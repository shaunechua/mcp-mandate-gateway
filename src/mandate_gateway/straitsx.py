"""StraitsX one-time card issuing over hand-rolled HTTP 402 x402 flow and mock mode."""

from __future__ import annotations

import base64
import binascii
import html
import json
import os
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from mandate_gateway.brand import BRAND_CSS, LOGO_SVG
from mandate_gateway.domain import (
    DEFAULT_GATEWAY_MODE,
    MAX_CARD_CENTS,
    MIN_CARD_CENTS,
    Cents,
    GatewayMode,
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
    padding = "=" * (-len(encoded) % 4)
    padded = encoded + padding
    try:
        decoded = base64.b64decode(padded.encode("ascii"), validate=True)
        parsed = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, UnicodeError, json.JSONDecodeError) as exc:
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


_JSON_HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}


async def _fetch_challenge(
    client: httpx.AsyncClient, issue_url: str, body: dict[str, Any], timeout_s: float
) -> dict[str, Any]:
    try:
        response = await client.post(issue_url, json=body, headers=_JSON_HEADERS)
    except httpx.HTTPError as exc:
        raise CardIssueFailed(
            f"Cannot reach StraitsX card API ({issue_url}): {describe_http_error(exc, timeout_s)}"
        ) from exc
    if response.status_code != 402:
        raise CardIssueFailed(f"Expected HTTP 402 from {issue_url}, received {response.status_code}")
    header = response.headers.get("PAYMENT-REQUIRED")
    if not header:
        raise CardIssueFailed("HTTP 402 response missing PAYMENT-REQUIRED header")
    return decode_base64_json(header)


async def probe_card_api(
    *,
    issue_url: str = STRAITSX_SANDBOX_ISSUE_URL,
    amount_sgd: int = 5,
    cardholder_name: str = DEFAULT_CARDHOLDER_NAME,
    timeout_s: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    validate_cardholder_name(cardholder_name)
    body = {"amount_sgd": amount_sgd, "cardholder_name": cardholder_name}
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
        return await _fetch_challenge(client, issue_url, body, timeout_s)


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
        body = {"amount_sgd": amount_sgd, "cardholder_name": validated_name}

        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            challenge = await _fetch_challenge(client, self._issue_url, body, self._timeout)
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

            def unknown(message: str) -> CardIssueUnknown:
                return CardIssueUnknown(message, nonce=signed.nonce, valid_before=signed.valid_before)

            try:
                paid_resp = await client.post(
                    self._issue_url,
                    json=body,
                    headers={**_JSON_HEADERS, "PAYMENT-SIGNATURE": payment_header},
                )
            except httpx.HTTPError as exc:
                raise unknown(
                    f"Signed payment was sent but HTTP response failed: {describe_http_error(exc, self._timeout)}"
                ) from exc

        if 400 <= paid_resp.status_code < 500:
            raise CardIssueFailed(
                f"StraitsX rejected payment before settlement (HTTP {paid_resp.status_code})"
            )

        if not paid_resp.is_success:
            raise unknown(f"StraitsX returned ambiguous HTTP {paid_resp.status_code} after payment submission")

        try:
            data = paid_resp.json()
        except ValueError as exc:
            raise unknown("StraitsX returned non-JSON body after payment submission") from exc

        if not isinstance(data, dict):
            raise unknown("StraitsX returned unexpected response shape after payment submission")

        keys = ("card_opaque_id", "settlement_tx", "card_html")
        if not all(isinstance(data.get(key), str) and data[key] for key in keys):
            raise unknown("StraitsX response missing card_opaque_id, settlement_tx, or card_html")

        return IssuedCard(
            card_opaque_id=data["card_opaque_id"],
            settlement_tx=data["settlement_tx"],
            card_html=data["card_html"],
        )


def _render_mock_card(card_amount: Cents, cardholder_name: str) -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Demo mock card</title>
<style>{BRAND_CSS}
  main {{ flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 1.75rem; padding: 2rem 0; }}
  .card {{
    width: min(100%, 27rem); aspect-ratio: 1.62; padding: 1.6rem 1.75rem; border-radius: 20px;
    display: flex; flex-direction: column; justify-content: space-between;
    background: var(--green); color: var(--ink); box-shadow: 0 18px 40px rgba(0, 0, 0, .28);
  }}
  .row {{ display: flex; justify-content: space-between; align-items: center; gap: 1rem; font-weight: 700; }}
  .amount {{ font-size: 1.6rem; font-weight: 800; }}
  .number {{ font-size: clamp(1.15rem, 5.4vw, 1.65rem); font-weight: 700; letter-spacing: .06em; white-space: nowrap; }}
  small {{ display: block; font-size: .72rem; font-weight: 400; }}
  p {{ margin: 0; color: var(--mint); text-align: center; }}
</style>
</head>
<body>
<header>
  <span class="logo">{LOGO_SVG}</span>
  <span class="kicker">DEMO MOCK CARD</span>
</header>
<main>
  <div class="card">
    <div class="row"><span class="chip"></span><span class="amount">S${html.escape(format_sgd(card_amount))}</span></div>
    <div class="number">4000 0000 0000 0000</div>
    <div class="row">
      <span><small>Cardholder</small>{html.escape(cardholder_name)}</span>
      <span><small>Expiry</small>12/30</span>
      <span><small>CVV</small>000</span>
    </div>
  </div>
  <p>This is a fake card for demos. It can't pay a real shop, so don't place the order.</p>
</main>
</body>
</html>
"""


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
        return IssuedCard(
            card_opaque_id=opaque_id,
            settlement_tx=settlement_tx,
            card_html=_render_mock_card(card_amount, validated_name),
        )


def build_card_issuer(mode: GatewayMode = DEFAULT_GATEWAY_MODE) -> CardIssuer:
    if mode == "live":
        return StraitsXCardIssuer()
    if mode == "mock":
        return MockCardIssuer()
    raise ValueError(f"Unknown gateway mode: {mode!r} (expected 'live' or 'mock')")
