"""Core shopping orchestration service shared by the MCP server and tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from pathlib import Path
import time
from typing import Any

from mandate_gateway.audit import AuditBroken, AuditLog, AuditValid
from mandate_gateway.browser import BrowserSession
from mandate_gateway.domain import (
    Added,
    Cents,
    CheckoutBlocked,
    CheckoutOpened,
    GatewayMode,
    HumanActionRequired,
    MerchantId,
    ProductRef,
    QuantityNotAllowed,
    format_sgd,
)
from mandate_gateway.fuji import ChainClient
from mandate_gateway.mandate import (
    MandateVerificationError,
    load_latest_mandate,
    normalize_address,
)
from mandate_gateway.merchants import MERCHANTS, Merchant
from mandate_gateway.policy import Approved, Denied, authorize
from mandate_gateway.straitsx import (
    CardIssueFailed,
    CardIssueUnknown,
    CardIssuer,
    DEFAULT_CARDHOLDER_NAME,
    validate_cardholder_name,
)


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
        mode: GatewayMode = "live",
        clock: Callable[[], int] | None = None,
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
        self._audit = AuditLog(state_dir / "audit.jsonl")
        self._added_items: dict[MerchantId, dict[ProductRef, int]] = {}
        self._checkout_lock = asyncio.Lock()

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
        page = await self._browser.page_for(merchant)
        result = await merchant_impl.search(page, cleaned_query, max_price=max_price)
        if isinstance(result, HumanActionRequired):
            return {
                "status": "human_action_required",
                "reason": result.reason,
                "hint": result.hint,
            }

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

    async def add_to_cart(self, ref: ProductRef, qty: int = 1) -> dict[str, Any]:
        if isinstance(qty, bool) or qty < 1 or qty > 10:
            raise ValueError("qty must be an integer between 1 and 10")

        merchant_impl = self._merchants[ref.merchant]
        page = await self._browser.page_for(ref.merchant)
        result = await merchant_impl.add_to_cart(page, ref, qty)

        match result:
            case Added(ref=added_ref, qty=added_qty, confirmed=confirmed):
                cart = self._added_items.setdefault(added_ref.merchant, {})
                cart[added_ref] = cart.get(added_ref, 0) + added_qty
                self._audit.append(
                    "added_to_cart",
                    merchant=added_ref.merchant.value,
                    product_ref=added_ref.encode(),
                    qty=added_qty,
                    confirmed=confirmed,
                )
                output: dict[str, Any] = {
                    "status": "added",
                    "merchant": added_ref.merchant.value,
                    "product_ref": added_ref.encode(),
                    "qty": added_qty,
                    "confirmed": confirmed,
                }
                if not confirmed:
                    output["note"] = (
                        "No cart confirmation signal appeared after clicking Add to Cart; "
                        "checkout verifies the cart contents before issuing a card."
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
            case HumanActionRequired(reason=reason, hint=hint):
                return {
                    "status": "human_action_required",
                    "reason": reason,
                    "hint": hint,
                }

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

    async def checkout(
        self,
        confirm_under: Cents,
        *,
        merchant: MerchantId = MerchantId.LAZADA,
    ) -> dict[str, Any]:
        async with self._checkout_lock:
            now = self._clock()

            try:
                record = load_latest_mandate(
                    self._state_dir,
                    expected_treasury=self._treasury_address,
                )
            except MandateVerificationError as exc:
                self._audit.append("checkout_denied", merchant=merchant.value, code="invalid_mandate")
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

            if record.state.revoked_at is not None:
                self._audit.append(
                    "checkout_denied",
                    merchant=merchant.value,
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

            expected_items = list(self._added_items.get(merchant, {}).items())
            merchant_impl = self._merchants[merchant]
            page = await self._browser.page_for(merchant)
            checkout_result = await merchant_impl.open_checkout(page, expected_items)

            match checkout_result:
                case HumanActionRequired(reason=reason, hint=hint):
                    return {
                        "status": "human_action_required",
                        "reason": reason,
                        "hint": hint,
                    }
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

            balance = self._chain.xsgd_balance(record.terms.agent_wallet)
            decision = authorize(
                record.terms,
                record.state,
                merchant=merchant,
                total=total,
                confirm_under=confirm_under,
                balance=balance,
                now=now,
            )

            match decision:
                case Denied(code=code, message=message):
                    self._audit.append(
                        "checkout_denied",
                        merchant=merchant.value,
                        agent_wallet=record.terms.agent_wallet,
                        code=code,
                        total_cents=int(total),
                        confirm_under_cents=int(confirm_under),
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
                "checkout_approved",
                merchant=merchant.value,
                agent_wallet=record.terms.agent_wallet,
                total_cents=int(total),
                card_amount_cents=int(card_amount),
                confirm_under_cents=int(confirm_under),
            )

            signed_nonce: str | None = None

            def _on_signed(nonce: str, valid_before: int) -> None:
                nonlocal signed_nonce
                signed_nonce = nonce
                self._audit.append(
                    "payment_signed",
                    agent_wallet=record.terms.agent_wallet,
                    merchant=merchant.value,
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
                merchant=merchant.value,
                nonce=signed_nonce or "",
                card_opaque_id=issued.card_opaque_id,
                settlement_tx=issued.settlement_tx,
                card_amount_cents=int(card_amount),
                total_cents=int(total),
            )
            await self._browser.show_card(issued.card_html)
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
        audit_result = self._audit.verify()
        match audit_result:
            case AuditValid(count=count):
                audit_summary: dict[str, Any] = {"valid": True, "entries": count}
            case AuditBroken(line=line, reason=reason):
                audit_summary = {"valid": False, "broken_line": line, "reason": reason}

        session_cart = {
            merchant.value: [
                {"product_ref": ref.encode(), "qty": qty}
                for ref, qty in items.items()
            ]
            for merchant, items in self._added_items.items()
            if items
        }

        try:
            record = load_latest_mandate(
                self._state_dir,
                expected_treasury=self._treasury_address,
            )
        except MandateVerificationError as exc:
            return {
                "status": "ok",
                "mode": self._mode,
                "treasury": self._treasury_address,
                "mandate": {"status": "invalid", "error": str(exc)},
                "session_cart": session_cart,
                "audit": audit_summary,
            }

        if record is None:
            mandate_info: dict[str, Any] = {"status": "none"}
        else:
            now = self._clock()
            if record.state.revoked_at is not None:
                mandate_state = "revoked"
            elif now >= record.terms.expires_at:
                mandate_state = "expired"
            else:
                mandate_state = "active"

            balance_sgd: str | None = None
            try:
                balance = self._chain.xsgd_balance(record.terms.agent_wallet)
                balance_sgd = format_sgd(balance)
            except Exception:
                balance_sgd = None

            mandate_info = {
                "status": mandate_state,
                "agent_wallet": record.terms.agent_wallet,
                "merchants": sorted(m.value for m in record.terms.merchants),
                "budget_sgd": format_sgd(record.terms.budget),
                "per_purchase_cap_sgd": format_sgd(record.terms.per_purchase_cap),
                "expires_at": record.terms.expires_at,
                "revoked_at": record.state.revoked_at,
                "remaining_balance_sgd": balance_sgd,
            }

        return {
            "status": "ok",
            "mode": self._mode,
            "treasury": self._treasury_address,
            "mandate": mandate_info,
            "session_cart": session_cart,
            "audit": audit_summary,
        }
