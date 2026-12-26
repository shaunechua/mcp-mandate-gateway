"""Core shopping orchestration service shared by the MCP server and tests."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mandate_gateway.audit import AuditLog
from mandate_gateway.browser import BrowserSession
from mandate_gateway.confirm_page import render_confirm_page
from mandate_gateway.domain import (
    DEFAULT_GATEWAY_MODE,
    Added,
    Cents,
    CheckoutBlocked,
    CheckoutOpened,
    GatewayMode,
    HumanActionRequired,
    MerchantId,
    ProductRef,
    QuantityNotAllowed,
    ShopHost,
    format_sgd,
    is_same_or_subdomain,
    sgd_to_cents,
)
from mandate_gateway.fuji import ChainClient, FujiError
from mandate_gateway.mandate import (
    MandateRecord,
    MandateVerificationError,
    load_latest_mandate,
    normalize_address,
)
from mandate_gateway.merchants import MERCHANTS, Merchant
from mandate_gateway.policy import Approved, Denied, authorize
from mandate_gateway.straitsx import (
    DEFAULT_CARDHOLDER_NAME,
    CardIssueFailed,
    CardIssuer,
    CardIssueUnknown,
    IssuedCard,
    validate_cardholder_name,
)

CONFIRM_TIMEOUT_S = 600.0
DEFAULT_CONFIRM_POLL_S = 25.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _PendingCardRequest:
    shop: ShopHost
    amount: Cents
    task: asyncio.Task[dict[str, Any]]


class Shop:
    def __init__(
        self,
        *,
        state_dir: Path,
        treasury_address: str,
        browser: BrowserSession,
        chain: ChainClient,
        issuer: CardIssuer,
        merchants: Mapping[MerchantId, Merchant] | None = None,
        cardholder_name: str = DEFAULT_CARDHOLDER_NAME,
        mode: GatewayMode = DEFAULT_GATEWAY_MODE,
        clock: Callable[[], int] | None = None,
        confirm_poll_s: float = DEFAULT_CONFIRM_POLL_S,
    ) -> None:
        self._state_dir = state_dir
        self._treasury_address = normalize_address(treasury_address)
        self._browser = browser
        self._chain = chain
        self._issuer = issuer
        self._merchants = merchants if merchants is not None else MERCHANTS
        self._cardholder_name = validate_cardholder_name(cardholder_name)
        self._mode: GatewayMode = mode
        self._clock = clock or (lambda: int(time.time()))
        self._confirm_poll_s = confirm_poll_s
        self._audit = AuditLog.in_state_dir(state_dir)
        self._added_items: dict[MerchantId, dict[ProductRef, int]] = {}
        self._checkout_lock = asyncio.Lock()
        # Each merchant has one browser tab. A second navigation aborts the first, and a read
        # could return another product's page.
        self._tab_locks = {merchant: asyncio.Lock() for merchant in self._merchants}
        self._pending_card_request: _PendingCardRequest | None = None

    async def search(
        self,
        query: str,
        *,
        max_price: Cents | None = None,
        limit: int = 10,
        merchant: MerchantId = MerchantId.LAZADA,
    ) -> dict[str, Any]:
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("query must be non-empty")
        if limit < 1 or limit > 50:
            raise ValueError("limit must be between 1 and 50")
        if max_price is not None and int(max_price) <= 0:
            raise ValueError("max_price must be positive")

        merchant_impl = self._merchants[merchant]
        async with self._tab_locks[merchant]:
            page = await self._browser.page_for(merchant)
            result = await merchant_impl.search(page, cleaned_query, max_price=max_price)
        if isinstance(result, HumanActionRequired):
            return _human_action_response(result)

        sliced = result[:limit]
        return {
            "status": "ok",
            "merchant": merchant.value,
            "query": cleaned_query,
            "results": [
                {
                    "product_ref": product.ref.encode(),
                    "title": product.title,
                    "price_sgd": format_sgd(product.price),
                    "price_cents": int(product.price),
                    "original_price_sgd": (
                        format_sgd(product.original_price)
                        if product.original_price is not None
                        else None
                    ),
                    "discount_pct": product.discount_pct,
                    "seller": product.seller,
                    "brand": product.brand,
                    "store_badge": (
                        product.store_badge.value
                        if product.store_badge is not None
                        else None
                    ),
                    "rating": product.rating,
                    "review_count": product.review_count,
                    "sold_count": product.sold_count,
                    "ships_from": product.ships_from,
                    "in_stock": product.in_stock,
                    "has_variants": product.has_variants,
                    "url": product.url,
                }
                for product in sliced
            ],
        }

    async def product_details(self, ref: ProductRef) -> dict[str, Any]:
        async with self._tab_locks[ref.merchant]:
            page = await self._browser.page_for(ref.merchant)
            result = await self._merchants[ref.merchant].details(page, ref)
        if isinstance(result, HumanActionRequired):
            return _human_action_response(result)
        return {
            "status": "ok",
            "product_ref": ref.encode(),
            "shipping": [
                {"method": option.method, "fee_sgd": format_sgd(option.fee)}
                for option in result.shipping
            ],
            "min_qty": result.min_qty,
            "max_qty": result.max_qty,
            "note": (
                "Fees are the shop's estimate for this item and can change with quantity or address."
                if result.shipping
                else "Shipping fee unknown: the product page does not list one."
            ),
        }

    async def add_to_cart(self, ref: ProductRef, qty: int = 1) -> dict[str, Any]:
        if isinstance(qty, bool) or qty < 1 or qty > 10:
            raise ValueError("qty must be an integer between 1 and 10")

        merchant_impl = self._merchants[ref.merchant]
        async with self._tab_locks[ref.merchant]:
            page = await self._browser.page_for(ref.merchant)
            result = await merchant_impl.add_to_cart(page, ref, qty)

        match result:
            case Added(
                ref=added_ref,
                qty=added_qty,
                confirmed=confirmed,
                cart_qty=cart_qty,
                unmet_min_qty=unmet_min_qty,
            ):
                cart = self._added_items.setdefault(added_ref.merchant, {})
                cart[added_ref] = cart.get(added_ref, 0) + added_qty
                self._audit.append(
                    "added_to_cart",
                    merchant=added_ref.merchant.value,
                    product_ref=added_ref.encode(),
                    qty=added_qty,
                    confirmed=confirmed,
                    cart_qty=cart_qty,
                    unmet_min_qty=unmet_min_qty,
                )
                output: dict[str, Any] = {
                    "status": "added",
                    "merchant": added_ref.merchant.value,
                    "product_ref": added_ref.encode(),
                    "qty": added_qty,
                    "confirmed": confirmed,
                    "cart_qty": cart_qty,
                }
                if unmet_min_qty is not None:
                    output["status"] = "below_minimum"
                    output["min_qty"] = unmet_min_qty
                    output["note"] = (
                        f"The item is in the cart, but the shop sells at least {unmet_min_qty} of it. "
                        "Tell the human before requesting a card: either add the missing quantity, "
                        "or pick another item and ask the human to remove this one from the cart."
                    )
                elif cart_qty is not None and cart_qty > added_qty:
                    output["note"] = (
                        f"The cart now holds {cart_qty} of this item, including earlier adds. "
                        "Tell the human, because checkout charges for all of them."
                    )
                elif not confirmed:
                    output["note"] = (
                        "Check the quantity and minimum in the browser before requesting a card. "
                        "Do not add the item again."
                    )
                return output
            case QuantityNotAllowed(
                ref=rejected_ref,
                requested=requested,
                min_qty=min_qty,
                max_qty=max_qty,
            ):
                self._audit.append(
                    "add_to_cart_rejected",
                    merchant=rejected_ref.merchant.value,
                    product_ref=rejected_ref.encode(),
                    reason="quantity_not_allowed",
                    requested=requested,
                    min_qty=min_qty,
                    max_qty=max_qty,
                )
                return {
                    "status": "quantity_not_allowed",
                    "merchant": rejected_ref.merchant.value,
                    "product_ref": rejected_ref.encode(),
                    "requested": requested,
                    "min_qty": min_qty,
                    "max_qty": max_qty,
                }
            case HumanActionRequired():
                return _human_action_response(result)

    def clear_cart(self, *, merchant: MerchantId = MerchantId.LAZADA) -> dict[str, Any]:
        removed = self._added_items.pop(merchant, {})
        self._audit.append(
            "cart_cleared",
            merchant=merchant.value,
            product_refs=[ref.encode() for ref in removed],
        )
        return {
            "status": "cleared",
            "merchant": merchant.value,
            "removed": [{"product_ref": ref.encode(), "qty": qty} for ref, qty in removed.items()],
        }

    def _reconcile_unsettled_payments(self, agent_wallet: str, now: int) -> dict[str, Any] | None:
        entries = self._audit.read_entries()
        pending: dict[str, int] = {}
        resolved: set[str] = set()
        target = agent_wallet.lower()

        for entry in entries:
            entry_wallet = str(entry.data.get("agent_wallet", "")).lower()
            nonce = str(entry.data.get("nonce", ""))
            if not nonce or entry_wallet != target:
                continue
            if entry.kind == "payment_signed":
                pending[nonce] = int(entry.data.get("valid_before", 0))
            elif entry.kind in ("card_issued", "payment_failed", "payment_cleared"):
                resolved.add(nonce)

        for nonce, valid_before in pending.items():
            if nonce in resolved:
                continue
            used = self._chain.authorization_used(agent_wallet, nonce)
            if used:
                return {
                    "status": "blocked",
                    "reason": "unreconciled_payment_used",
                    "message": (
                        f"Earlier payment authorization {nonce} from agent wallet {agent_wallet} "
                        "settled on-chain without a recorded card. Human review is required before "
                        "issuing another card."
                    ),
                }
            if now > valid_before:
                self._audit.append(
                    "payment_cleared",
                    agent_wallet=agent_wallet,
                    nonce=nonce,
                    reason="expired_unused",
                )
                continue
            return {
                "status": "blocked",
                "reason": "unreconciled_payment_pending",
                "message": (
                    f"Earlier signed payment authorization {nonce} has an unknown outcome and "
                    f"remains valid until unix timestamp {valid_before}. Wait until expiry "
                    "or reconcile manually before retrying checkout."
                ),
            }

        return None

    def _load_usable_mandate(
        self,
        *,
        now: int,
        merchant: str,
        deny_event: str,
        expected_wallet: str | None = None,
    ) -> MandateRecord | dict[str, Any]:
        try:
            record = load_latest_mandate(
                self._state_dir,
                expected_treasury=self._treasury_address,
            )
        except MandateVerificationError as exc:
            self._audit.append(deny_event, merchant=merchant, code="invalid_mandate")
            return {
                "status": "denied",
                "code": "invalid_mandate",
                "message": str(exc),
            }

        if record is None:
            return {
                "status": "denied",
                "code": "no_mandate",
                "message": "No mandate found. Run 'mandate-gateway mandate create' first.",
            }

        if (
            expected_wallet is not None
            and record.terms.agent_wallet.lower() != expected_wallet.lower()
        ):
            self._audit.append(
                deny_event,
                merchant=merchant,
                agent_wallet=expected_wallet,
                active_wallet=record.terms.agent_wallet,
                code="mandate_changed",
            )
            return {
                "status": "denied",
                "code": "mandate_changed",
                "message": "Active mandate changed before issuance. Retry with the current mandate.",
            }

        if record.state.revoked_at is not None:
            self._audit.append(
                deny_event,
                merchant=merchant,
                agent_wallet=record.terms.agent_wallet,
                code="revoked",
            )
            return {
                "status": "denied",
                "code": "revoked",
                "message": "Mandate has been revoked.",
            }

        reconcile_block = self._reconcile_unsettled_payments(record.terms.agent_wallet, now)
        if reconcile_block is not None:
            return reconcile_block

        return record

    async def _issue_and_show_card(
        self,
        *,
        record: MandateRecord,
        merchant_label: str,
        total: Cents,
        card_amount: Cents,
    ) -> IssuedCard | dict[str, Any]:
        signed_nonce: str | None = None

        def _on_signed(nonce: str, valid_before: int) -> None:
            nonlocal signed_nonce
            signed_nonce = nonce
            self._audit.append(
                "payment_signed",
                agent_wallet=record.terms.agent_wallet,
                merchant=merchant_label,
                nonce=nonce,
                valid_before=valid_before,
                card_amount_cents=int(card_amount),
            )

        try:
            issued = await self._issuer.issue_card(
                agent_private_key=record.state.agent_private_key,
                card_amount=card_amount,
                cardholder_name=self._cardholder_name,
                on_signed=_on_signed,
            )
        except CardIssueFailed as exc:
            if signed_nonce is not None:
                self._audit.append(
                    "payment_failed",
                    agent_wallet=record.terms.agent_wallet,
                    nonce=signed_nonce,
                    error=str(exc),
                )
            else:
                self._audit.append(
                    "card_issue_failed",
                    agent_wallet=record.terms.agent_wallet,
                    error=str(exc),
                )
            return {
                "status": "error",
                "code": "card_issue_failed",
                "message": str(exc),
            }
        except CardIssueUnknown as exc:
            self._audit.append(
                "payment_unknown",
                agent_wallet=record.terms.agent_wallet,
                nonce=exc.nonce,
                valid_before=exc.valid_before,
                error=str(exc),
            )
            return {
                "status": "error",
                "code": "payment_unknown",
                "message": str(exc),
                "nonce": exc.nonce,
                "valid_before": exc.valid_before,
            }

        self._audit.append(
            "card_issued",
            agent_wallet=record.terms.agent_wallet,
            merchant=merchant_label,
            nonce=signed_nonce or "",
            card_opaque_id=issued.card_opaque_id,
            settlement_tx=issued.settlement_tx,
            card_amount_cents=int(card_amount),
            total_cents=int(total),
        )
        await self._browser.show_card(issued.card_html)
        return issued

    async def _authorize_and_issue(
        self,
        *,
        expected_wallet: str,
        target: MerchantId | ShopHost,
        total: Cents,
        requested: Cents,
    ) -> tuple[IssuedCard, Cents] | dict[str, Any]:
        now = self._clock()
        if isinstance(target, MerchantId):
            shop = target.shop
            merchant_label = target.value
            confirm_under: Cents | None = requested
            deny_event = "checkout_denied"
            approve_event = "checkout_approved"
            audit_fields = {"total_cents": int(total), "confirm_under_cents": int(requested)}
        else:
            shop = target
            merchant_label = target
            confirm_under = None
            deny_event = "card_request_denied"
            approve_event = "card_request_confirmed"
            audit_fields = {"requested_cents": int(requested), "confirmed_cents": int(total)}

        gate = self._load_usable_mandate(
            now=now,
            merchant=merchant_label,
            deny_event=deny_event,
            expected_wallet=expected_wallet,
        )
        if isinstance(gate, dict):
            return gate

        balance = self._chain.xsgd_balance(gate.terms.agent_wallet)
        decision = authorize(
            gate.terms,
            gate.state,
            shop=shop,
            total=total,
            confirm_under=confirm_under,
            balance=balance,
            now=now,
        )
        match decision:
            case Denied(code=code, message=message):
                self._audit.append(
                    deny_event,
                    merchant=merchant_label,
                    agent_wallet=gate.terms.agent_wallet,
                    code=code,
                    **audit_fields,
                    balance_cents=int(balance),
                )
                return {
                    "status": "denied",
                    "code": code,
                    "message": message,
                    "total_sgd": format_sgd(total),
                }
            case Approved(card_amount=card_amount):
                pass

        self._audit.append(
            approve_event,
            merchant=merchant_label,
            agent_wallet=gate.terms.agent_wallet,
            **audit_fields,
            card_amount_cents=int(card_amount),
        )

        issued_or_error = await self._issue_and_show_card(
            record=gate,
            merchant_label=merchant_label,
            total=total,
            card_amount=card_amount,
        )
        if isinstance(issued_or_error, dict):
            return issued_or_error
        return issued_or_error, card_amount

    async def request_card(self, shop: ShopHost, amount: Cents) -> dict[str, Any]:
        pending = self._pending_card_request
        if pending is None:
            task = asyncio.create_task(self._run_card_request(shop, amount))
            pending = _PendingCardRequest(shop=shop, amount=amount, task=task)
            self._pending_card_request = pending

        done, _ = await asyncio.wait({pending.task}, timeout=self._confirm_poll_s)
        if pending.task not in done:
            return {
                "status": "awaiting_confirmation",
                "shop": pending.shop,
                "amount_sgd": format_sgd(pending.amount),
                "message": (
                    f"Waiting for the human to confirm the total for {pending.shop} in the browser. "
                    f"Call request_card again with shop={pending.shop!r} and "
                    f"amount_sgd={format_sgd(pending.amount)} to wait for the decision."
                ),
            }

        if self._pending_card_request is pending:
            self._pending_card_request = None
        return pending.task.result()

    async def _run_card_request(self, shop: ShopHost, amount: Cents) -> dict[str, Any]:
        now = self._clock()
        gate = self._load_usable_mandate(
            now=now,
            merchant=shop,
            deny_event="card_request_denied",
        )
        if isinstance(gate, dict):
            return {**gate, "shop": shop}
        record = gate

        balance = self._chain.xsgd_balance(record.terms.agent_wallet)
        decision = authorize(
            record.terms,
            record.state,
            shop=shop,
            total=amount,
            balance=balance,
            now=now,
        )
        if isinstance(decision, Denied):
            self._audit.append(
                "card_request_denied",
                merchant=shop,
                agent_wallet=record.terms.agent_wallet,
                code=decision.code,
                requested_cents=int(amount),
                balance_cents=int(balance),
            )
            return {
                "status": "denied",
                "shop": shop,
                "code": decision.code,
                "message": decision.message,
            }

        self._audit.append(
            "card_requested",
            merchant=shop,
            agent_wallet=record.terms.agent_wallet,
            requested_cents=int(amount),
        )
        confirm_html = render_confirm_page(
            shop=shop,
            requested=amount,
            per_purchase_cap=record.terms.per_purchase_cap,
            balance=balance,
        )
        try:
            raw_answer = await self._browser.ask_amount(confirm_html, timeout_s=CONFIRM_TIMEOUT_S)
        except TimeoutError:
            self._audit.append(
                "card_request_expired",
                merchant=shop,
                agent_wallet=record.terms.agent_wallet,
                requested_cents=int(amount),
            )
            return {
                "status": "expired",
                "shop": shop,
                "message": f"Card confirmation for {shop} expired before the human responded.",
            }

        if raw_answer is None:
            self._audit.append(
                "card_request_declined",
                merchant=shop,
                agent_wallet=record.terms.agent_wallet,
                requested_cents=int(amount),
            )
            return {
                "status": "declined",
                "shop": shop,
                "message": f"Human declined the card request for {shop}.",
            }

        try:
            confirmed = sgd_to_cents(raw_answer)
        except ValueError:
            self._audit.append(
                "card_request_denied",
                merchant=shop,
                agent_wallet=record.terms.agent_wallet,
                code="invalid_amount",
                requested_cents=int(amount),
            )
            return {
                "status": "denied",
                "shop": shop,
                "code": "invalid_amount",
                "message": f"Confirmed amount {raw_answer!r} is not a valid SGD amount.",
            }

        async with self._checkout_lock:
            outcome = await self._authorize_and_issue(
                expected_wallet=record.terms.agent_wallet,
                target=shop,
                total=confirmed,
                requested=amount,
            )
            if isinstance(outcome, dict):
                return {**outcome, "shop": shop}
            issued, card_amount = outcome

            self._added_items = {
                merchant: items
                for merchant, items in self._added_items.items()
                if not is_same_or_subdomain(shop, merchant.shop)
            }

            return {
                "status": "ready_for_human_review",
                "shop": shop,
                "total_sgd": format_sgd(confirmed),
                "card_amount_sgd": format_sgd(card_amount),
                "settlement_tx": issued.settlement_tx,
                "message": (
                    f"The one-time card for {shop} is shown in a browser tab. "
                    "Type the card details into the shop's checkout and place the order manually."
                ),
            }

    async def checkout(
        self,
        confirm_under: Cents,
        *,
        merchant: MerchantId = MerchantId.LAZADA,
    ) -> dict[str, Any]:
        async with self._checkout_lock:
            now = self._clock()
            gate = self._load_usable_mandate(
                now=now,
                merchant=merchant.value,
                deny_event="checkout_denied",
            )
            if isinstance(gate, dict):
                return gate
            record = gate

            async with self._tab_locks[merchant]:
                # Read after waiting, so an add that was still running is included.
                expected_items = list(self._added_items.get(merchant, {}).items())
                page = await self._browser.page_for(merchant)
                checkout_result = await self._merchants[merchant].open_checkout(page, expected_items)

            match checkout_result:
                case HumanActionRequired():
                    return _human_action_response(checkout_result)
                case CheckoutBlocked(reason=reason, detail=detail):
                    self._audit.append(
                        "checkout_blocked",
                        merchant=merchant.value,
                        reason=reason,
                        detail=detail,
                    )
                    return {
                        "status": "blocked",
                        "reason": reason,
                        "detail": detail,
                    }
                case CheckoutOpened(total=total):
                    pass

            outcome = await self._authorize_and_issue(
                expected_wallet=record.terms.agent_wallet,
                target=merchant,
                total=total,
                requested=confirm_under,
            )
            if isinstance(outcome, dict):
                return outcome
            issued, card_amount = outcome

            self._added_items.pop(merchant, None)

            return {
                "status": "ready_for_human_review",
                "merchant": merchant.value,
                "total_sgd": format_sgd(total),
                "card_amount_sgd": format_sgd(card_amount),
                "settlement_tx": issued.settlement_tx,
                "message": (
                    "Checkout is open and the one-time card is shown in a browser tab. "
                    "Review the order and complete payment manually."
                ),
            }

    def status(self) -> dict[str, Any]:
        try:
            mandate_info = self._mandate_status()
        except MandateVerificationError as exc:
            mandate_info = {"status": "invalid", "error": str(exc)}

        return {
            "status": "ok",
            "mode": self._mode,
            "treasury": self._treasury_address,
            "mandate": mandate_info,
            "session_cart": {
                merchant.value: [
                    {"product_ref": ref.encode(), "qty": qty} for ref, qty in items.items()
                ]
                for merchant, items in self._added_items.items()
                if items
            },
            "audit": self._audit.verify().summary(),
        }

    def _mandate_status(self) -> dict[str, Any]:
        record = load_latest_mandate(self._state_dir, expected_treasury=self._treasury_address)
        if record is None:
            return {"status": "none"}

        if record.state.revoked_at is not None:
            mandate_state = "revoked"
        elif self._clock() >= record.terms.expires_at:
            mandate_state = "expired"
        else:
            mandate_state = "active"

        try:
            balance_sgd: str | None = format_sgd(self._chain.xsgd_balance(record.terms.agent_wallet))
        except FujiError as exc:
            logger.warning("Balance unavailable for status: %s", exc)
            balance_sgd = None

        return {
            "status": mandate_state,
            **record.terms.summary(),
            "revoked_at": record.state.revoked_at,
            "remaining_balance_sgd": balance_sgd,
        }


def _human_action_response(action: HumanActionRequired) -> dict[str, Any]:
    return {"status": "human_action_required", "reason": action.reason, "hint": action.hint}
