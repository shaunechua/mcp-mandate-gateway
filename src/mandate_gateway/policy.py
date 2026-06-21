"""Pure spending policy evaluation for Mandate Gateway."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from mandate_gateway.domain import (
    Cents,
    MAX_CARD_CENTS,
    MIN_CARD_CENTS,
    MerchantId,
    format_sgd,
)
from mandate_gateway.mandate import MandateState, MandateTerms

type DenialCode = Literal[
    "invalid_amount",
    "revoked",
    "expired",
    "merchant_not_allowed",
    "over_ceiling",
    "card_over_ceiling",
    "over_card_limit",
    "over_per_purchase_cap",
    "insufficient_balance",
]


@dataclass(frozen=True)
class Approved:
    card_amount: Cents


@dataclass(frozen=True)
class Denied:
    code: DenialCode
    message: str


type Decision = Approved | Denied


def size_card_amount(total: Cents) -> Cents:
    rounded_up = ((int(total) + 99) // 100) * 100
    return Cents(max(int(MIN_CARD_CENTS), rounded_up))


def authorize(
    terms: MandateTerms,
    state: MandateState,
    *,
    merchant: MerchantId,
    total: Cents,
    confirm_under: Cents,
    balance: Cents,
    now: int,
) -> Decision:
    if int(total) <= 0 or int(confirm_under) <= 0:
        return Denied(
            code="invalid_amount",
            message="Checkout total and confirm_under ceiling must both be positive.",
        )

    if state.revoked_at is not None:
        return Denied(
            code="revoked",
            message="Mandate has been revoked.",
        )

    if now >= terms.expires_at:
        return Denied(
            code="expired",
            message="Mandate has expired.",
        )

    if merchant not in terms.merchants:
        return Denied(
            code="merchant_not_allowed",
            message=f"Merchant {merchant.value} is not allowed by the active mandate.",
        )

    if int(total) >= int(confirm_under):
        return Denied(
            code="over_ceiling",
            message=(
                f"Checkout total S${format_sgd(total)} is not below "
                f"confirm_under ceiling S${format_sgd(confirm_under)}."
            ),
        )

    card_amount = size_card_amount(total)

    if int(card_amount) > int(confirm_under):
        return Denied(
            code="card_over_ceiling",
            message=(
                f"Card amount S${format_sgd(card_amount)} exceeds confirm_under ceiling "
                f"S${format_sgd(confirm_under)} because StraitsX sandbox cards have a "
                f"$5.00 minimum and whole-SGD sizing. Retry with confirm_under_sgd "
                f"of at least {format_sgd(card_amount)}."
            ),
        )

    if int(card_amount) > int(MAX_CARD_CENTS):
        return Denied(
            code="over_card_limit",
            message=(
                f"Card amount S${format_sgd(card_amount)} exceeds the StraitsX sandbox "
                f"card maximum of S${format_sgd(MAX_CARD_CENTS)}."
            ),
        )

    if int(card_amount) > int(terms.per_purchase_cap):
        return Denied(
            code="over_per_purchase_cap",
            message=(
                f"Card amount S${format_sgd(card_amount)} exceeds mandate per-purchase "
                f"cap of S${format_sgd(terms.per_purchase_cap)}."
            ),
        )

    if int(card_amount) > int(balance):
        return Denied(
            code="insufficient_balance",
            message=(
                f"Agent wallet XSGD balance S${format_sgd(balance)} is below required "
                f"card amount S${format_sgd(card_amount)}."
            ),
        )

    return Approved(card_amount=card_amount)
