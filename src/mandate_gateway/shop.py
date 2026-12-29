"""Core shopping orchestration service shared by the MCP server and tests."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.async_api import Error as PlaywrightError

from mandate_gateway.audit import AuditLog
from mandate_gateway.browser import BrowserSession
from mandate_gateway.confirm_page import render_confirm_page
from mandate_gateway.domain import (
    DEFAULT_GATEWAY_MODE,
    Added,
    Cents,
    GatewayMode,
    HumanActionRequired,
    MerchantId,
    ProductRef,
    QuantityNotAllowed,
    ShopHost,
    format_sgd,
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
from mandate_gateway.store import GatewayStore, StoreError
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
    request_id: str
    shop: ShopHost
    amount: Cents
    expected_wallet: str
    answer_task: asyncio.Task[str | None]
    expires_at: int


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
        self._store = GatewayStore(state_dir)
        self._audit = AuditLog.in_state_dir(state_dir)
        self._issuance_lock = asyncio.Lock()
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

    def _reconcile_unsettled_payments(self, agent_wallet: str, now: int) -> dict[str, Any] | None:
        for payment in self._store.unsettled_payments(agent_wallet):
            used = self._chain.authorization_used(agent_wallet, payment.nonce)
            if used:
                return {
                    "status": "blocked",
                    "reason": "unreconciled_payment_used",
                    "message": (
                        f"Earlier payment authorization {payment.nonce} from agent wallet {agent_wallet} "
                        "settled on-chain without a recorded card. Inspect with "
                        "'mandate-gateway payment pending' and resolve with "
                        f"'mandate-gateway payment resolve {payment.nonce} --reason <note>' "
                        "after verifying on Fuji."
                    ),
                }
            if now > payment.valid_before:
                self._store.record_payment_cleared(
                    agent_wallet=agent_wallet,
                    nonce=payment.nonce,
                    reason="expired_unused",
                    now=now,
                )
                continue
            return {
                "status": "blocked",
                "reason": "unreconciled_payment_pending",
                "message": (
                    f"Earlier signed payment authorization {payment.nonce} has an unknown outcome and "
                    f"remains valid until unix timestamp {payment.valid_before}. Wait until expiry "
                    "or reconcile manually before retrying."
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
            self._store.record_payment_signed(
                agent_wallet=record.terms.agent_wallet,
                merchant=merchant_label,
                nonce=nonce,
                valid_before=valid_before,
                card_amount=card_amount,
                now=self._clock(),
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
                self._store.record_payment_failed(
                    agent_wallet=record.terms.agent_wallet,
                    nonce=signed_nonce,
                    error=str(exc),
                    now=self._clock(),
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
            self._store.record_payment_unknown(
                agent_wallet=record.terms.agent_wallet,
                nonce=exc.nonce,
                valid_before=exc.valid_before,
                error=str(exc),
                now=self._clock(),
            )
            return {
                "status": "error",
                "code": "payment_unknown",
                "message": str(exc),
                "nonce": exc.nonce,
                "valid_before": exc.valid_before,
            }

        self._store.record_payment_issued(
            agent_wallet=record.terms.agent_wallet,
            merchant=merchant_label,
            nonce=signed_nonce or "",
            card_opaque_id=issued.card_opaque_id,
            settlement_tx=issued.settlement_tx,
            card_amount=card_amount,
            total=total,
            now=self._clock(),
        )
        try:
            await self._browser.show_card(issued.card_html)
        except (PlaywrightError, OSError, RuntimeError) as exc:
            fallback_path = self._save_fallback_card_html(issued)
            self._audit.append(
                "card_display_failed",
                agent_wallet=record.terms.agent_wallet,
                merchant=merchant_label,
                card_opaque_id=issued.card_opaque_id,
                settlement_tx=issued.settlement_tx,
                error=str(exc),
                fallback_saved=fallback_path is not None,
            )
            return {
                "status": "card_issued_display_failed",
                "total_sgd": format_sgd(total),
                "card_amount_sgd": format_sgd(card_amount),
                "settlement_tx": issued.settlement_tx,
                "message": (
                    "The one-time card was issued, but opening it in the browser failed. "
                    + (
                        "Open the latest HTML file in ~/.mandate-gateway/cards/ directly in your "
                        "browser to view the card, then delete the file after use."
                        if fallback_path is not None
                        else "Check the gateway stderr logs; the card HTML could not be saved locally."
                    )
                ),
            }
        return issued

    def _save_fallback_card_html(self, issued: IssuedCard) -> Path | None:
        try:
            cards_dir = self._state_dir / "cards"
            cards_dir.mkdir(parents=True, exist_ok=True)
            safe_id = hashlib.sha256(issued.card_opaque_id.encode("utf-8")).hexdigest()[:16]
            card_path = cards_dir / f"card-{safe_id}.html"
            card_path.write_text(issued.card_html, encoding="utf-8")
            return card_path
        except OSError:
            logger.exception("Could not save fallback card HTML")
            return None

    async def _authorize_and_issue(
        self,
        *,
        expected_wallet: str,
        shop: ShopHost,
        total: Cents,
        requested: Cents,
    ) -> tuple[IssuedCard, Cents] | dict[str, Any]:
        now = self._clock()
        audit_fields = {"requested_cents": int(requested), "confirmed_cents": int(total)}

        gate = self._load_usable_mandate(
            now=now,
            merchant=shop,
            deny_event="card_request_denied",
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
            balance=balance,
            now=now,
        )
        match decision:
            case Denied(code=code, message=message):
                self._audit.append(
                    "card_request_denied",
                    merchant=shop,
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
            "card_request_confirmed",
            merchant=shop,
            agent_wallet=gate.terms.agent_wallet,
            **audit_fields,
            card_amount_cents=int(card_amount),
        )

        issued_or_error = await self._issue_and_show_card(
            record=gate,
            merchant_label=shop,
            total=total,
            card_amount=card_amount,
        )
        if isinstance(issued_or_error, dict):
            return issued_or_error
        return issued_or_error, card_amount

    async def close(self) -> None:
        pending = self._pending_card_request
        self._pending_card_request = None
        if pending is not None and not pending.answer_task.done():
            pending.answer_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await pending.answer_task
        await self._browser.close()

    async def _expire_stale_pending(self, now: int) -> None:
        pending = self._pending_card_request
        if pending is None:
            return
        timed_out = False
        if pending.answer_task.done() and not pending.answer_task.cancelled():
            exc = pending.answer_task.exception()
            if isinstance(exc, TimeoutError):
                timed_out = True
        if now >= pending.expires_at or timed_out:
            self._pending_card_request = None
            if not pending.answer_task.done():
                pending.answer_task.cancel()
                with suppress(asyncio.CancelledError):
                    await pending.answer_task
            self._audit.append(
                "card_request_expired",
                request_id=pending.request_id,
                merchant=pending.shop,
                agent_wallet=pending.expected_wallet,
                requested_cents=int(pending.amount),
            )

    async def request_card(self, shop: ShopHost, amount: Cents) -> dict[str, Any]:
        now = self._clock()
        await self._expire_stale_pending(now)

        pending = self._pending_card_request
        if pending is not None:
            return {
                "status": "conflict",
                "request_id": pending.request_id,
                "shop": pending.shop,
                "amount_sgd": format_sgd(pending.amount),
                "message": (
                    f"Card request {pending.request_id} for {pending.shop} "
                    f"(S${format_sgd(pending.amount)}) is already awaiting confirmation. "
                    f"Call poll_card_request(request_id={pending.request_id!r}) to wait for it "
                    f"or cancel_card_request(request_id={pending.request_id!r}) to cancel it."
                ),
            }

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

        request_id = f"req_{secrets.token_hex(8)}"
        self._audit.append(
            "card_requested",
            request_id=request_id,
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
        answer_task = asyncio.create_task(
            self._browser.ask_amount(confirm_html, timeout_s=CONFIRM_TIMEOUT_S)
        )
        pending = _PendingCardRequest(
            request_id=request_id,
            shop=shop,
            amount=amount,
            expected_wallet=record.terms.agent_wallet,
            answer_task=answer_task,
            expires_at=now + int(CONFIRM_TIMEOUT_S),
        )
        self._pending_card_request = pending
        return await self._await_pending_request(pending)

    async def poll_card_request(self, request_id: str) -> dict[str, Any]:
        pending = self._pending_card_request
        if pending is None or pending.request_id != request_id:
            return {
                "status": "error",
                "code": "unknown_request_id",
                "request_id": request_id,
                "message": f"No active card confirmation found for request_id {request_id!r}.",
            }
        return await self._await_pending_request(pending)

    async def cancel_card_request(self, request_id: str) -> dict[str, Any]:
        pending = self._pending_card_request
        if pending is None or pending.request_id != request_id:
            return {
                "status": "error",
                "code": "unknown_request_id",
                "request_id": request_id,
                "message": f"No active card confirmation found for request_id {request_id!r}.",
            }
        self._pending_card_request = None
        if not pending.answer_task.done():
            pending.answer_task.cancel()
            with suppress(asyncio.CancelledError):
                await pending.answer_task
        self._audit.append(
            "card_request_cancelled",
            request_id=pending.request_id,
            merchant=pending.shop,
            agent_wallet=pending.expected_wallet,
            requested_cents=int(pending.amount),
        )
        return {
            "status": "cancelled",
            "request_id": pending.request_id,
            "shop": pending.shop,
            "message": f"Cancelled card request {pending.request_id} for {pending.shop}.",
        }

    async def _await_pending_request(self, pending: _PendingCardRequest) -> dict[str, Any]:
        done, _ = await asyncio.wait({pending.answer_task}, timeout=self._confirm_poll_s)
        if pending.answer_task not in done:
            if self._clock() >= pending.expires_at and self._pending_card_request is pending:
                await self._expire_stale_pending(self._clock())
                return {
                    "status": "expired",
                    "request_id": pending.request_id,
                    "shop": pending.shop,
                    "message": f"Card confirmation for {pending.shop} expired before the human responded.",
                }
            return {
                "status": "awaiting_confirmation",
                "request_id": pending.request_id,
                "shop": pending.shop,
                "amount_sgd": format_sgd(pending.amount),
                "message": (
                    f"Waiting for the human to confirm the total for {pending.shop} in the browser. "
                    f"Call poll_card_request(request_id={pending.request_id!r}) to wait for the decision "
                    f"or cancel_card_request(request_id={pending.request_id!r}) to cancel it."
                ),
            }

        # Claim the completed confirmation atomically so concurrent polls cannot double-issue.
        if self._pending_card_request is not pending:
            return {
                "status": "error",
                "code": "unknown_request_id",
                "request_id": pending.request_id,
                "message": f"Card request {pending.request_id!r} was already completed or cancelled.",
            }
        self._pending_card_request = None

        if pending.answer_task.cancelled():
            return {
                "status": "cancelled",
                "request_id": pending.request_id,
                "shop": pending.shop,
                "message": f"Card request {pending.request_id} for {pending.shop} was cancelled.",
            }

        try:
            raw_answer = pending.answer_task.result()
        except TimeoutError:
            self._audit.append(
                "card_request_expired",
                request_id=pending.request_id,
                merchant=pending.shop,
                agent_wallet=pending.expected_wallet,
                requested_cents=int(pending.amount),
            )
            return {
                "status": "expired",
                "request_id": pending.request_id,
                "shop": pending.shop,
                "message": f"Card confirmation for {pending.shop} expired before the human responded.",
            }

        if self._clock() >= pending.expires_at:
            self._audit.append(
                "card_request_expired",
                request_id=pending.request_id,
                merchant=pending.shop,
                agent_wallet=pending.expected_wallet,
                requested_cents=int(pending.amount),
            )
            return {
                "status": "expired",
                "request_id": pending.request_id,
                "shop": pending.shop,
                "message": f"Card confirmation for {pending.shop} expired before it was collected.",
            }

        if raw_answer is None:
            self._audit.append(
                "card_request_declined",
                request_id=pending.request_id,
                merchant=pending.shop,
                agent_wallet=pending.expected_wallet,
                requested_cents=int(pending.amount),
            )
            return {
                "status": "declined",
                "request_id": pending.request_id,
                "shop": pending.shop,
                "message": f"Human declined the card request for {pending.shop}.",
            }

        try:
            confirmed = sgd_to_cents(raw_answer)
        except ValueError:
            self._audit.append(
                "card_request_denied",
                request_id=pending.request_id,
                merchant=pending.shop,
                agent_wallet=pending.expected_wallet,
                code="invalid_amount",
                requested_cents=int(pending.amount),
            )
            return {
                "status": "denied",
                "request_id": pending.request_id,
                "shop": pending.shop,
                "code": "invalid_amount",
                "message": f"Confirmed amount {raw_answer!r} is not a valid SGD amount.",
            }

        async with self._issuance_lock:
            outcome = await self._authorize_and_issue(
                expected_wallet=pending.expected_wallet,
                shop=pending.shop,
                total=confirmed,
                requested=pending.amount,
            )
            if isinstance(outcome, dict):
                return {**outcome, "request_id": pending.request_id, "shop": pending.shop}
            issued, card_amount = outcome

            return {
                "status": "ready_for_human_review",
                "request_id": pending.request_id,
                "shop": pending.shop,
                "total_sgd": format_sgd(confirmed),
                "card_amount_sgd": format_sgd(card_amount),
                "settlement_tx": issued.settlement_tx,
                "message": (
                    f"The one-time card for {pending.shop} is shown in a browser tab. "
                    "Type the card details into the shop's checkout and place the order manually."
                ),
            }

    def status(self) -> dict[str, Any]:
        try:
            mandate_info = self._mandate_status()
        except (MandateVerificationError, StoreError) as exc:
            mandate_info = {"status": "invalid", "error": str(exc)}

        return {
            "status": "ok",
            "mode": self._mode,
            "treasury": self._treasury_address,
            "mandate": mandate_info,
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
