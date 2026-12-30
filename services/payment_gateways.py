from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import aiohttp
from paytmchecksum import PaytmChecksum

from config import PUBLIC_BASE_URL
from database.payment_gateways import (
    claim_transaction_fulfillment,
    has_earlier_paid_child_transaction,
    claim_transaction_success,
    claim_transaction_notification,
    complete_transaction_notification,
    fail_transaction_notification,
    get_gateway_config,
    save_gateway_config,
    get_gateway_transaction,
    list_pending_payu_transactions,
    list_pending_gram_transactions,
    list_pending_instent_transactions,
    list_active_gram_payment_screens,
    get_transaction_by_gateway_order,
    mark_transaction_failed,
    mark_transaction_fulfilled,
    mark_transaction_fulfillment_retry,
    reserve_webhook_event,
    mark_valid_webhook_received,
    update_gateway_transaction,
    expire_due_razorpay_qr_transactions,
    mark_transaction_expired,
    mark_gram_transaction_expired,
    list_razorpay_qr_pool_owners,
    count_available_razorpay_qr_pool,
    create_razorpay_qr_pool_entry,
    get_expired_razorpay_qr_pool_entries,
    delete_razorpay_qr_pool_entry,
    list_available_razorpay_qr_pool_entries,
    claim_active_razorpay_qr_transaction_for_cancel,
)
from database.seller_data import fulfill_subscription_payment, fulfill_plan_group_subscription, get_plan_group_subscription, get_plan, get_plans, create_automatic_payment, get_subscription, get_seller_settings
from database.seller_subscriptions import get_paid_plan, process_verified_plan_purchase, seller_subscriber_limit_status
from database.seller_bots import get_decrypted_bot_token, get_bots, get_bot_by_data_owner_id
from database.platform_features import create_invoice, audit


from config import BOT_TOKEN

logger = logging.getLogger(__name__)


class GatewayError(RuntimeError):
    pass


def _base_url() -> str:
    value = (PUBLIC_BASE_URL or "").rstrip("/")
    if not value:
        raise GatewayError("PUBLIC_BASE_URL is not configured")
    return value


async def _request(method: str, url: str, **kwargs) -> dict:
    status, data = await _request_with_status(method, url, **kwargs)
    if status >= 400:
        raise GatewayError(f"Gateway HTTP {status}: {data}")
    return data


async def _request_with_status(method: str, url: str, **kwargs) -> tuple[int, dict]:
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(method, url, **kwargs) as response:
            text = await response.text()
            try:
                data = json.loads(text) if text else {}
            except json.JSONDecodeError:
                data = {"raw": text}
            return response.status, data


def _cashfree_base(mode: str) -> str:
    return "https://sandbox.cashfree.com/pg" if mode == "test" else "https://api.cashfree.com/pg"


def _cashfree_headers(settings: dict, *, idempotency_key: str | None = None) -> dict[str, str]:
    client_id = settings.get("client_id")
    client_secret = settings.get("client_secret")
    if not client_id or not client_secret:
        raise GatewayError("Cashfree App ID or Secret Key is missing")
    headers = {
        "x-client-id": str(client_id),
        "x-client-secret": str(client_secret),
        "x-api-version": "2025-01-01",
        "Content-Type": "application/json",
    }
    if idempotency_key:
        headers["x-idempotency-key"] = idempotency_key
    return headers


def _amount_matches(left: Any, right: Any, tolerance: float = 0.01) -> bool:
    try:
        return abs(float(left) - float(right)) <= tolerance
    except (TypeError, ValueError):
        return False


async def _verify_cashfree_payment(
    transaction: dict,
    settings: dict,
) -> tuple[str, dict]:
    """Re-query Cashfree before fulfillment and verify the paid order details."""
    order_id = str(transaction["transaction_id"])
    mode = str(transaction.get("gateway_mode") or settings.get("mode") or "live").lower()
    if mode not in {"test", "live"}:
        mode = str(settings.get("mode") or "live").lower()
    if mode not in {"test", "live"}:
        mode = "live"
    base = _cashfree_base(mode)
    headers = _cashfree_headers(settings)

    order = await _request(
        "GET",
        f"{base}/orders/{order_id}",
        headers=headers,
    )
    if str(order.get("order_status", "")).upper() != "PAID":
        raise GatewayError("Cashfree order is not PAID")
    if str(order.get("order_currency", "")).upper() != str(
        transaction.get("currency", "INR")
    ).upper():
        raise GatewayError("Cashfree currency mismatch")
    if not _amount_matches(order.get("order_amount"), transaction.get("amount")):
        raise GatewayError("Cashfree amount mismatch")

    payments = await _request(
        "GET",
        f"{base}/orders/{order_id}/payments",
        headers=headers,
    )
    if not isinstance(payments, list):
        raise GatewayError("Cashfree payment verification response is invalid")

    successful = next(
        (
            item
            for item in reversed(payments)
            if str(item.get("payment_status", "")).upper() == "SUCCESS"
            and str(item.get("payment_currency", transaction.get("currency", "INR"))).upper()
            == str(transaction.get("currency", "INR")).upper()
            and _amount_matches(item.get("payment_amount"), transaction.get("amount"))
        ),
        None,
    )
    if not successful:
        raise GatewayError("No matching successful Cashfree payment found")

    payment_id = str(successful.get("cf_payment_id") or "")
    if not payment_id:
        raise GatewayError("Cashfree payment ID is missing")
    return payment_id, {"order": order, "payment": successful}


def _payu_base(mode: str) -> str:
    return "https://uatoneapi.payu.in" if str(mode or "live").lower() == "test" else "https://oneapi.payu.in"


def _payu_auth_url(mode: str) -> str:
    return "https://uat-accounts.payu.in/oauth/token" if str(mode or "live").lower() == "test" else "https://accounts.payu.in/oauth/token"


async def _payu_access_token(settings: dict, mode: str) -> str:
    client_id = str(settings.get("client_id") or "").strip()
    client_secret = str(settings.get("client_secret") or "").strip()
    if not client_id or not client_secret:
        raise GatewayError("PayU Client ID or Client Secret is missing")
    status, data = await _request_with_status(
        "POST", _payu_auth_url(mode),
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "create_payment_links read_payment_links",
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    token = str(data.get("access_token") or "")
    if status >= 400 or not token:
        detail = data.get("error_description") or data.get("message") or data.get("error") or data
        raise GatewayError(f"PayU OAuth authentication failed: {detail}")
    return token


async def _payu_api_request(method: str, url: str, settings: dict, mode: str, **kwargs) -> dict:
    token = await _payu_access_token(settings, mode)
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.update({
        "Authorization": f"Bearer {token}",
        "merchantId": str(settings.get("merchant_id") or "").strip(),
        "mid": str(settings.get("merchant_id") or "").strip(),
    })
    status, data = await _request_with_status(method, url, headers=headers, **kwargs)
    # PayU Payment Links commonly returns HTTP 200 even for business errors.
    if status >= 400 or (isinstance(data, dict) and data.get("status") not in (None, 0, "0")):
        raise GatewayError(f"PayU API error: {data.get('message') or data}")
    return data


async def _create_payu(tx: dict, settings: dict) -> dict:
    """Create a PayU Payment Link using the documented OAuth2 API payload."""
    if str(tx.get("currency") or "INR").upper() != "INR":
        raise GatewayError("PayU Payment Links supports INR transactions in this integration")
    if not settings.get("merchant_id"):
        raise GatewayError("PayU Merchant ID is missing")

    mode = str(settings.get("mode") or "live").lower()
    txnid = str(tx["transaction_id"])
    amount = float(tx.get("amount") or 0)
    # PayU documents subAmount as a whole-INR integer. Reject fractions rather
    # than silently collecting a different amount from the subscription price.
    if amount <= 0 or not amount.is_integer():
        raise GatewayError("PayU Payment Links requires a whole-rupee amount (e.g. ₹100)")

    description = str(
        (tx.get("metadata") or {}).get("description")
        or tx.get("purpose")
        or "Subscription"
    )[:255]
    # PayU requires invoiceNumber to be unique, alphanumeric and <= 25 chars.
    # Internal transaction IDs (e.g. gtw_<uuid>) do not satisfy that contract.
    invoice_number = "PL" + uuid4().hex[:20].upper()
    payload = {
        "subAmount": int(round(amount)),
        "description": description,
        "source": "API",
        "invoiceNumber": invoice_number,
        "currency": "INR",
        "maxPaymentsAllowed": 1,
        "isAmountFilledByCustomer": False,
        "isPartialPaymentAllowed": False,
        "viaEmail": False,
        "viaSms": False,
        "successUrl": f"{_base_url()}/payment/return/{txnid}",
        "failureUrl": f"{_base_url()}/payment/return/{txnid}",
        "udf": {
            "udf1": txnid[:255],
            "udf2": str(tx.get("scope") or "")[:255],
            "udf3": str(tx.get("owner_id") or 0)[:255],
        },
    }
    try:
        response = await _payu_api_request(
            "POST", f"{_payu_base(mode)}/payment-links", settings, mode,
            json=payload, headers={"Content-Type": "application/json"},
        )
    except Exception:
        # Log request diagnostics without credentials or customer secrets.
        logger.exception(
            "PayU payment-link creation failed transaction_id=%s invoice_number=%s mode=%s payload_keys=%s",
            txnid, invoice_number, mode, sorted(payload.keys()),
        )
        raise

    result = response.get("result") or {}
    payment_url = str(result.get("paymentLink") or result.get("payment_link") or "").strip()
    if not payment_url.startswith(("https://", "http://")):
        raise GatewayError(
            f"PayU did not return a valid payment link (status={response.get('status')}, "
            f"message={response.get('message') or 'missing paymentLink'})"
        )
    returned_invoice = str(result.get("invoiceNumber") or invoice_number)
    return {
        # gateway_order_id is used by webhook lookup; keep PayU's invoice here.
        "gateway_order_id": returned_invoice,
        "gateway_payment_link_id": returned_invoice,
        "checkout_url": payment_url,
        "gateway_mode": mode,
        "payu_payment_link_response": response,
        "status": "pending",
    }


async def _payu_fetch_link(mode: str, invoice_number: str, settings: dict) -> dict:
    """Fetch the authoritative status of one PayU Payment Link."""
    return await _payu_api_request(
        "GET", f"{_payu_base(mode)}/payment-links/{invoice_number}",
        settings, mode,
    )


def _payu_transaction_details_url(mode: str, invoice_number: str) -> str:
    """Build PayU transaction lookup URL with mandatory date-range parameters."""
    ist = timezone(timedelta(hours=5, minutes=30))
    today = datetime.now(ist).date()
    data_from = (today - timedelta(days=365)).isoformat()
    data_to = (today + timedelta(days=1)).isoformat()
    # PayU Fetch Transaction Details documents dateFrom/dateTo (not dataFrom).
    return (
        f"{_payu_base(mode)}/payment-links/{invoice_number}/txns"
        f"?dateFrom={data_from}&dateTo={data_to}&pageSize=50"
    )


def _payu_response_rows(data: dict) -> list[dict]:
    """Normalize the different OneAPI response envelopes without assuming one schema."""
    rows, stack, seen = [], [data], set()
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(x for x in item if isinstance(x, (dict, list)))
            continue
        if not isinstance(item, dict):
            continue
        marker = id(item)
        if marker in seen:
            continue
        seen.add(marker)
        if any(k in item for k in ("status", "txnStatus", "paymentStatus")):
            rows.append(item)
        for key in ("result", "data", "transactions", "txns", "paymentDetails", "transactionDetails", "response", "payload"):
            value = item.get(key)
            if isinstance(value, (dict, list)):
                stack.append(value)
    return rows


def _payu_paid_link_amount_matches(link_data: dict, expected_amount: Any) -> bool:
    """A PayU API-reported paid link is authoritative only when its amount matches."""
    result = link_data.get("result") if isinstance(link_data, dict) else None
    if not isinstance(result, dict):
        result = link_data if isinstance(link_data, dict) else {}
    return any(_amount_matches(result.get(field), expected_amount) for field in (
        "subAmount", "amount", "paidAmount", "settledAmount", "totalAmount", "invoiceAmount"
    ))


async def _payu_confirmed_payment(mode: str, invoice_number: str, settings: dict, expected_amount: Any) -> tuple[str, dict]:
    """Verify paid status and exact amount using PayU's server-side APIs."""
    link_data = await _payu_fetch_link(mode, invoice_number, settings)
    link_result = link_data.get("result") if isinstance(link_data, dict) else None
    if not isinstance(link_result, dict):
        link_result = link_data if isinstance(link_data, dict) else {}
    success_states = {"success", "successful", "paid", "captured", "completed"}
    link_status = str(link_result.get("status") or link_result.get("paymentStatus") or "").strip().lower()
    txn_data = await _payu_api_request(
        "GET", _payu_transaction_details_url(mode, invoice_number), settings, mode,
    )
    amount_fields = ("settledAmount", "amount", "txnAmount", "transactionAmount", "paidAmount", "subAmount")
    matching = next((row for row in _payu_response_rows(txn_data)
        if str(row.get("status") or row.get("txnStatus") or row.get("paymentStatus") or "").strip().lower() in success_states
        and any(_amount_matches(row.get(field), expected_amount) for field in amount_fields)
    ), None)
    if matching:
        payment_id = str(matching.get("transactionId") or matching.get("mihpayid") or matching.get("paymentId") or invoice_number)
        return payment_id, {"link": link_data, "transactions": txn_data}
    # QR/UPI can update the authoritative link to PAID before the transaction
    # list endpoint publishes its row. Accept only a paid link with exact amount.
    if link_status in success_states and _payu_paid_link_amount_matches(link_data, expected_amount):
        payment_id = str(link_result.get("transactionId") or link_result.get("mihpayid") or link_result.get("paymentId") or invoice_number)
        logger.info("PayU paid link confirmed by API; transaction list not yet populated invoice=%s", invoice_number)
        return payment_id, {"link": link_data, "transactions": txn_data, "verified_by": "paid_link_status_and_amount"}
    logger.info("PayU payment not confirmed invoice=%s link_status=%s transaction_rows=%s", invoice_number, link_status, len(_payu_response_rows(txn_data)))
    raise GatewayError("PayU has not confirmed a successful matching transaction yet")


async def process_payu_webhook(payload: dict) -> tuple[bool, str]:
    """Authenticate PayU Payment Links webhook and reconcile via Fetch Transactions API."""
    # Payment Links webhooks normally carry `txnid`. Accept the documented
    # invoice/transaction aliases as a defensive fallback, then resolve the
    # record from our own unique transaction reference. This single endpoint
    # can therefore serve every seller/merchant account without a seller ID
    # in the webhook URL.
    transaction_id = str(
        payload.get("txnid")
        or payload.get("transactionId")
        or payload.get("invoiceNumber")
        or payload.get("invoice_number")
        or ""
    ).strip()
    if not transaction_id:
        raise GatewayError("PayU webhook transaction/invoice reference is missing")
    tx = await get_gateway_transaction(transaction_id)
    if not tx:
        tx = await get_transaction_by_gateway_order("payu", transaction_id)
    if not tx or tx.get("gateway") != "payu":
        raise GatewayError("PayU transaction not found for this webhook reference")
    # Always use the internal ID after resolving the transaction. It is the
    # key used by the existing idempotent fulfillment/recovery lifecycle.
    transaction_id = str(tx.get("transaction_id") or transaction_id)
    cfg = await get_gateway_config(tx["scope"], tx["owner_id"], decrypt=True)
    settings = (cfg.get("gateways") or {}).get("payu") or {}
    client_secret = str(settings.get("client_secret") or "").strip()
    if not client_secret:
        raise GatewayError("PayU Client Secret is missing")
    if not _amount_matches(payload.get("amount"), tx.get("amount")):
        raise GatewayError("PayU webhook amount mismatch")
    reverse_parts = [
        client_secret, str(payload.get("status") or ""),
        "", "", "", "", "",
        str(payload.get("udf5") or ""), str(payload.get("udf4") or ""),
        str(payload.get("udf3") or ""), str(payload.get("udf2") or ""),
        str(payload.get("udf1") or ""), str(payload.get("email") or ""),
        str(payload.get("firstname") or ""), str(payload.get("productinfo") or ""),
        str(payload.get("amount") or ""), transaction_id, str(payload.get("key") or ""),
    ]
    expected_hash = _sha512("|".join(reverse_parts))
    received_hash = str(payload.get("hash") or "").strip().lower()
    if not received_hash or not hmac.compare_digest(received_hash, expected_hash):
        raise GatewayError("PayU webhook signature verification failed")
    await mark_valid_webhook_received(tx["scope"], tx["owner_id"], "payu")
    if tx.get("status") == "fulfilled":
        return True, "already processed"
    status_value = str(payload.get("status") or "").strip().lower()
    event_key = f"{transaction_id}:{payload.get('mihpayid') or status_value}:{status_value}"
    await reserve_webhook_event("payu", event_key, payload)
    if status_value != "success":
        # PayU sends failure events for individual checkout attempts. A link can
        # remain active and a later UPI/QR attempt can still be successful.
        await update_gateway_transaction(
            transaction_id,
            last_gateway_event=payload,
            last_attempt_status=status_value or "pending",
            last_attempt_failure=str(payload.get("error_Message") or payload.get("error") or "")[:500],
            status="pending",
        )
        return False, "This PayU payment attempt did not succeed; link remains under reconciliation"

    mode = str(tx.get("gateway_mode") or settings.get("mode") or "live").lower()
    invoice_number = str(tx.get("gateway_payment_link_id") or transaction_id)
    payment_id, verification = await _payu_confirmed_payment(
        mode, invoice_number, settings, tx.get("amount"),
    )
    await update_gateway_transaction(transaction_id, status="paid", gateway_payment_id=payment_id, server_verification=verification, last_gateway_event=payload)
    work = await claim_transaction_fulfillment(transaction_id)
    if not work:
        current = await get_gateway_transaction(transaction_id)
        return bool(current and current.get("status") == "fulfilled"), "already processed"
    try:
        await fulfill_transaction(work)
    except Exception as exc:
        await mark_transaction_fulfillment_retry(transaction_id, str(exc))
        raise
    return True, "processed"




async def verify_and_fulfill_payu_status(transaction_id: str) -> tuple[bool, str]:
    """Verify PayU Payment Link status by server-side polling; no webhook required."""
    tx = await get_gateway_transaction(transaction_id)
    if not tx or tx.get("gateway") != "payu":
        raise GatewayError("PayU transaction not found")
    if tx.get("status") == "fulfilled":
        return True, "already processed"
    cfg = await get_gateway_config(tx["scope"], tx["owner_id"], decrypt=True)
    settings = (cfg.get("gateways") or {}).get("payu") or {}
    mode = str(tx.get("gateway_mode") or settings.get("mode") or "live").lower()
    invoice_number = str(tx.get("gateway_payment_link_id") or transaction_id)
    payment_id, verification = await _payu_confirmed_payment(
        mode, invoice_number, settings, tx.get("amount"),
    )
    await update_gateway_transaction(transaction_id, status="paid", gateway_payment_id=payment_id, server_verification=verification)
    work = await claim_transaction_fulfillment(transaction_id)
    if not work:
        current = await get_gateway_transaction(transaction_id)
        return bool(current and current.get("status") == "fulfilled"), "already processed"
    try:
        await fulfill_transaction(work)
    except Exception as exc:
        await mark_transaction_fulfillment_retry(transaction_id, str(exc))
        raise
    return True, "processed"


async def poll_payu_pending_transactions_job(batch_size: int = 100) -> int:
    """Reconcile every unresolved PayU link, including links with failed attempts.

    A failed checkout attempt is not proof that the whole payment link is unpaid:
    a customer may complete a separate UPI/QR attempt afterwards.
    """
    transactions = await list_pending_payu_transactions(batch_size)
    processed = 0
    for tx in transactions:
        transaction_id = str(tx.get("transaction_id") or "")
        if not transaction_id:
            continue
        try:
            verified, message = await verify_and_fulfill_payu_status(transaction_id)
            if verified:
                processed += 1
            else:
                logger.info(
                    "PayU reconciliation still unresolved transaction_id=%s result=%s",
                    transaction_id, str(message)[:180],
                )
        except Exception:
            logger.warning(
                "PayU background status check failed transaction_id=%s",
                transaction_id,
                exc_info=True,
            )
    if transactions:
        logger.info(
            "PayU background polling checked=%s fulfilled=%s",
            len(transactions), processed,
        )
    return processed


INSTENT_API_BASE = "https://transaction.instentpayment.com"


def _instent_order_id(tx: dict) -> str:
    # Provider accepts 6-40 chars using letters, numbers, underscore and hyphen.
    return "SUB-" + str(tx.get("transaction_id") or uuid4().hex)[:35]


async def _instent_token(settings: dict) -> str:
    merchant_id = str(settings.get("merchant_id") or "").strip()
    merchant_email = str(settings.get("merchant_email") or "").strip()
    api_secret = str(settings.get("api_secret") or "").strip()
    if not merchant_id or not merchant_email or not api_secret:
        raise GatewayError("Instent Merchant ID, Merchant Email or API Secret is missing")
    status, data = await _request_with_status(
        "POST", f"{INSTENT_API_BASE}/api/v1/jwt/token/generate",
        json={"merchant_id": merchant_id, "merchant_email": merchant_email, "api_secret": api_secret},
        headers={"Content-Type": "application/json"},
    )
    token = str(data.get("token") or "") if isinstance(data, dict) else ""
    if status >= 400 or not token:
        detail = data.get("message") or data.get("error") or data if isinstance(data, dict) else "Invalid response"
        raise GatewayError(f"Instent authentication failed (HTTP {status}): {str(detail)[:250]}")
    return token


async def _instent_api_request(method: str, path: str, settings: dict, **kwargs) -> dict:
    token = await _instent_token(settings)
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    status, data = await _request_with_status(method, f"{INSTENT_API_BASE}{path}", headers=headers, **kwargs)
    if status >= 400 or (isinstance(data, dict) and data.get("status") == 0):
        detail = data.get("message") or data.get("errors") or data if isinstance(data, dict) else data
        raise GatewayError(f"Instent API error (HTTP {status}): {str(detail)[:300]}")
    return data if isinstance(data, dict) else {}


async def _create_instent(tx: dict, settings: dict) -> dict:
    if str(tx.get("currency") or "INR").upper() != "INR":
        raise GatewayError("Instent supports INR payments only")
    meta = tx.get("metadata") or {}
    email = str(meta.get("customer_email") or "").strip()
    mobile = "".join(ch for ch in str(meta.get("customer_mobile") or meta.get("phone") or "") if ch.isdigit())
    name = str(meta.get("customer_name") or "Telegram Customer").strip()[:60]
    if not email or "@" not in email or len(mobile) != 10:
        raise GatewayError("Instent requires the customer's email and 10-digit mobile number. Customer contact collection must be configured before this gateway can be used.")
    amount = float(tx.get("amount") or 0)
    if amount < 1 or amount > 100000:
        raise GatewayError("Instent payment amount must be between ₹1 and ₹100000")
    order_id = _instent_order_id(tx)
    payload = {"order_id": order_id, "amount": round(amount, 2), "name": name, "email": email, "mobile": mobile}
    data = await _instent_api_request("POST", "/api/v1/payin/create", settings, json=payload)
    details = data.get("data") or {}
    payment_url = str(details.get("payment_url") or "").strip()
    intent = str(details.get("intent") or "").strip()
    if int(data.get("status") or 0) != 1 or not payment_url.startswith("https://"):
        raise GatewayError("Instent did not return a valid payment URL or UPI intent")
    return {
        "gateway_order_id": order_id, "instent_order_id": order_id,
        "checkout_url": payment_url, "instent_intent": intent,
        "instent_txn_id": str(details.get("txn_id") or ""),
        "gateway_mode": "live", "gateway_response": {k: v for k, v in details.items() if k not in {"token", "api_secret"}},
        "status": "pending", "next_gateway_recovery_at": datetime.now(timezone.utc) + timedelta(seconds=20),
    }


async def verify_and_fulfill_instent_status(transaction_id: str) -> tuple[bool, str]:
    tx = await get_gateway_transaction(transaction_id)
    if not tx or tx.get("gateway") != "instent":
        raise GatewayError("Instent transaction not found")
    if tx.get("status") == "fulfilled":
        return True, "already processed"
    if tx.get("status") in {"failed", "expired", "cancelled"}:
        return False, str(tx.get("status"))
    cfg = await _get_transaction_gateway_config(tx, decrypt=True)
    settings = (cfg.get("gateways") or {}).get("instent") or {}
    order_id = str(tx.get("instent_order_id") or tx.get("gateway_order_id") or "")
    if not order_id:
        raise GatewayError("Instent order ID is missing")
    data = await _instent_api_request("POST", "/api/v1/status", settings, json={"order_id": order_id, "service_id": 1})
    details = data.get("data") or {}
    state = str(details.get("txn_status") or "").upper()
    if str(details.get("order_id") or "") != order_id:
        raise GatewayError("Instent status order ID mismatch")
    if not _amount_matches(details.get("amount"), tx.get("amount")):
        raise GatewayError("Instent verified amount mismatch")
    if state != "SUCCESS":
        if state == "FAILED":
            await mark_transaction_failed(transaction_id, "Instent reported FAILED", data)
            return False, "failed"
        await update_gateway_transaction(transaction_id, status="pending", gateway_status=state or "PENDING", next_gateway_recovery_at=datetime.now(timezone.utc) + timedelta(seconds=30))
        return False, "pending"
    payment_id = str(details.get("txn_id") or details.get("utr") or "")
    if not payment_id:
        raise GatewayError("Instent successful transaction reference is missing")
    fresh = await reserve_webhook_event("instent", f"{order_id}:{payment_id}:SUCCESS", data)
    if not fresh and tx.get("status") == "fulfilled":
        return True, "already processed"
    await claim_transaction_success(transaction_id, payment_id, data)
    work = await claim_transaction_fulfillment(transaction_id)
    if not work:
        current = await get_gateway_transaction(transaction_id)
        return bool(current and current.get("status") == "fulfilled"), "already processing"
    try:
        await fulfill_transaction(work)
    except Exception as exc:
        await mark_transaction_fulfillment_retry(transaction_id, str(exc))
        raise
    return True, "processed"


async def poll_instent_pending_transactions_job(batch_size: int = 100) -> int:
    items = await list_pending_instent_transactions(batch_size)
    processed = 0
    for tx in items:
        try:
            ok, _ = await verify_and_fulfill_instent_status(str(tx.get("transaction_id") or ""))
            processed += int(bool(ok))
        except Exception:
            logger.warning("Instent status polling failed transaction_id=%s", tx.get("transaction_id"), exc_info=True)
    return processed


GRAM_API_BASE = "https://gateway.anujbots.in"


async def _gram_request(path: str, params: dict) -> tuple[int, dict]:
    try:
        return await _request_with_status("GET", f"{GRAM_API_BASE}/{path}", params=params)
    except Exception as exc:
        raise GatewayError(f"Gram API request failed ({type(exc).__name__})") from None


async def _create_gram(tx: dict, settings: dict) -> dict:
    api_key = str(settings.get("api_key") or "").strip()
    if not api_key:
        raise GatewayError("Gram API Key is missing")
    if str(tx.get("currency") or "INR").upper() != "INR":
        raise GatewayError("Gram UPI supports INR payments only")
    amount = float(tx.get("amount") or 0)
    if amount <= 0:
        raise GatewayError("Payment amount must be greater than zero")
    meta = tx.get("metadata") or {}
    params = {"api_key": api_key, "amount": f"{amount:.2f}"}
    if meta.get("customer_name"):
        params["customer_name"] = str(meta["customer_name"])[:80]
    if meta.get("phone"):
        params["customer_phone"] = str(meta["phone"])[-15:]
    params["note"] = str(meta.get("description") or tx.get("purpose") or "Subscription payment")[:200]
    status, data = await _gram_request("autoqr.php", params)
    if status >= 400 or not isinstance(data, dict) or data.get("status") != "success":
        # Never include request URL or API key in logs/errors.
        raise GatewayError(f"Gram QR creation failed: {str(data.get('message') or data.get('error') or f'HTTP {status}')[:250]}")
    details = data.get("data") or {}
    order_id = str(details.get("order_id") or "").strip()
    qr_url = str(details.get("qr_url") or "").strip()
    if not order_id or not qr_url or not qr_url.startswith("https://gateway.anujbots.in/"):
        raise GatewayError("Gram returned an invalid order ID or QR image URL")
    returned_amount = details.get("amount")
    try:
        requested_decimal = Decimal(str(amount)).quantize(Decimal("0.01"))
        gram_decimal = Decimal(str(returned_amount)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        raise GatewayError("Gram returned an invalid payment amount") from None
    # Gram's returned amount is authoritative and may include a paise adjustment.
    # Keep the adjustment bounded to less than ₹1 and never accept a lower amount.
    if gram_decimal <= 0 or gram_decimal < requested_decimal or gram_decimal >= requested_decimal + Decimal("1.00"):
        raise GatewayError("Gram returned an unexpected payment amount")
    gram_amount = format(gram_decimal, ".2f")
    safe_response = {k: v for k, v in details.items() if k not in {"api_key", "key", "secret"}}
    return {
        "gateway_order_id": order_id,
        "gram_order_id": order_id,
        "gram_amount": gram_amount,
        "checkout_url": str(details.get("payment_url") or qr_url),
        "qr_image_url": qr_url,
        "gram_expires_at": details.get("expires_at_ist"),
        "gram_valid_seconds": int(details.get("valid_seconds") or 300),
        "gram_expires_at_utc": datetime.now(timezone.utc) + timedelta(seconds=max(1, int(details.get("valid_seconds") or 300))),
        "gateway_mode": "test" if api_key.startswith("test_") else "live",
        "gateway_response": safe_response,
        "status": "pending",
        "next_gateway_recovery_at": datetime.now(timezone.utc) + timedelta(seconds=5),
    }


async def verify_and_fulfill_gram_status(transaction_id: str) -> tuple[bool, str]:
    tx = await get_gateway_transaction(transaction_id)
    if not tx or tx.get("gateway") != "gram":
        raise GatewayError("Gram transaction not found")
    if tx.get("status") == "expired":
        return False, "expired"
    if tx.get("status") == "fulfilled" or tx.get("fulfilled_at") is not None:
        return True, "already processed"
    cfg = await _get_transaction_gateway_config(tx, decrypt=True)
    settings = (cfg.get("gateways") or {}).get("gram") or {}
    api_key = str(settings.get("api_key") or "").strip()
    order_id = str(tx.get("gram_order_id") or tx.get("gateway_order_id") or "")
    if not api_key or not order_id:
        raise GatewayError("Gram API Key or Order ID is missing")
    status, data = await _gram_request("autoverify.php", {"api_key": api_key, "order_id": order_id})
    if status >= 400 or not isinstance(data, dict):
        raise GatewayError(f"Gram verification request failed (HTTP {status})")
    details = data.get("data") or {}
    state = str(details.get("status") or "").upper()
    if state == "PENDING":
        attempt = int(tx.get("gram_poll_attempt") or 0) + 1
        # Initial check is scheduled 5 seconds after QR creation. Subsequent
        # checks back off 10, 20, then 30 seconds and repeat every 30 seconds.
        delays = (10, 20, 30, 30)
        delay = delays[min(attempt - 1, len(delays) - 1)]
        await update_gateway_transaction(
            transaction_id,
            status="pending",
            gram_poll_attempt=attempt,
            next_gateway_recovery_at=datetime.now(timezone.utc) + timedelta(seconds=delay),
            last_gateway_verification={"status": state, "message": str(data.get("message") or "")[:200]},
        )
        return False, "pending"
    if state == "EXPIRED":
        # Keep the transaction pending until the QR screen expiry handler can
        # atomically expire it and return the user to the plan list.
        await update_gateway_transaction(
            transaction_id, status="pending", gram_remote_expired=True,
            last_gateway_verification={"status": state},
        )
        return False, "expired"
    if state != "PAID" or not data.get("status"):
        code = str(details.get("code") or "")
        if code == "SUBSCRIPTION_EXPIRED":
            await mark_transaction_failed(transaction_id, "Gram API subscription expired")
            return False, "Gram API subscription expired"
        raise GatewayError(f"Gram payment is not verified: {str(data.get('message') or state or 'unknown status')[:180]}")
    expected_gram_amount = tx.get("gram_amount") or tx.get("amount")
    if not _amount_matches(details.get("amount"), expected_gram_amount):
        raise GatewayError("Gram verified amount does not match the QR amount")
    payment_id = str(details.get("utr") or order_id)
    verification = {k: v for k, v in details.items() if k not in {"api_key", "key", "secret"}}
    claimed = await claim_transaction_success(
        transaction_id, payment_id,
        {"source": "gram_status_poll", "server_verification": verification},
    )
    if not claimed:
        current = await get_gateway_transaction(transaction_id)
        if not current or current.get("status") == "expired":
            return False, "expired"
    else:
        await update_gateway_transaction(
            transaction_id, server_verification=verification,
            paid_at=datetime.now(timezone.utc),
        )
    work = await claim_transaction_fulfillment(transaction_id)
    if not work:
        current = await get_gateway_transaction(transaction_id)
        return bool(current and current.get("status") == "fulfilled"), "already processed"
    try:
        await fulfill_transaction(work)
    except Exception as exc:
        await mark_transaction_fulfillment_retry(transaction_id, str(exc))
        raise
    return True, "processed"


# Keep scheduler-created Bot clients alive between one-second countdown ticks.
# Recreating + initializing a Bot on every tick can make countdown edits lag/fail.
_GRAM_SCREEN_BOT_CACHE: dict[str, Any] = {}


async def _get_gram_payment_screen_bot(tx: dict):
    """Resolve the exact Telegram bot that sent the Gram QR message."""
    from telegram import Bot
    from services.bot_manager import bot_manager

    scope = str(tx.get("scope") or "").strip().lower()
    metadata = tx.get("metadata") or {}

    # Owner-scope and seller-plan purchases are sent by the main SaaS bot.
    # payment_bot_id is the Telegram ID of that main bot, NOT a clone-bot DB key.
    if scope == "owner":
        token = str(BOT_TOKEN or "").strip()
        if not token:
            logger.error(
                "Gram countdown cannot resolve main bot token transaction_id=%s",
                tx.get("transaction_id"),
            )
            return None
        cache_key = "main"
    else:
        bot_id = int(metadata.get("bot_id") or tx.get("payment_bot_id") or 0)
        data_owner_id = int(metadata.get("data_owner_id") or tx.get("owner_id") or 0)

        # Prefer the exact running clone bot ID. An owner-ID lookup can return
        # another clone owned by the same seller, so validate its Telegram ID.
        running = bot_manager.get_running(bot_id) if bot_id else None
        if running:
            try:
                running_bot_id = int(running.application.bot.id)
            except Exception:
                running_bot_id = 0
            if bot_id and running_bot_id == bot_id:
                return running.application.bot

        if data_owner_id:
            candidate = bot_manager.get_running(data_owner_id)
            if candidate:
                try:
                    candidate_bot_id = int(candidate.application.bot.id)
                except Exception:
                    candidate_bot_id = 0
                if bot_id and candidate_bot_id == bot_id:
                    return candidate.application.bot

        if not bot_id:
            try:
                owner_record = await get_bot_by_data_owner_id(data_owner_id) if data_owner_id else None
                bot_id = int((owner_record or {}).get("bot_id") or 0)
            except Exception:
                bot_id = 0

        if not bot_id:
            logger.error(
                "Gram countdown has no clone bot ID transaction_id=%s owner_id=%s",
                tx.get("transaction_id"), tx.get("owner_id"),
            )
            return None

        token = await get_decrypted_bot_token(bot_id)
        if not token:
            logger.error(
                "Gram countdown cannot find clone token transaction_id=%s bot_id=%s",
                tx.get("transaction_id"), bot_id,
            )
            return None
        cache_key = f"clone:{bot_id}"

    cached = _GRAM_SCREEN_BOT_CACHE.get(cache_key)
    if cached is not None:
        try:
            if not getattr(cached, "_initialized", False):
                await cached.initialize()
            return cached
        except Exception:
            _GRAM_SCREEN_BOT_CACHE.pop(cache_key, None)
            logger.warning(
                "Cached Telegram bot initialization failed for Gram countdown key=%s",
                cache_key, exc_info=True,
            )

    bot = Bot(token)
    try:
        await bot.initialize()
    except Exception:
        try:
            await bot.shutdown()
        except Exception:
            pass
        logger.warning(
            "Telegram bot initialization failed for Gram countdown key=%s",
            cache_key, exc_info=True,
        )
        return None

    _GRAM_SCREEN_BOT_CACHE[cache_key] = bot
    return bot


async def update_gram_payment_screens_job(batch_size: int = 200) -> int:
    """Refresh every active Gram QR countdown and expire it at its server deadline."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from database.seller_data import get_plan, get_plans

    now = datetime.now(timezone.utc)
    screens = await list_active_gram_payment_screens(batch_size)
    updated = 0

    for tx in screens:
        transaction_id = str(tx.get("transaction_id") or "")
        expiry = tx.get("gram_expires_at_utc")
        if not transaction_id or not expiry:
            continue

        # MongoDB normally returns datetime values; also tolerate legacy ISO strings.
        if isinstance(expiry, str):
            try:
                expiry = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
            except ValueError:
                logger.warning(
                    "Gram countdown has invalid expiry transaction_id=%s",
                    transaction_id,
                )
                continue
        if not isinstance(expiry, datetime):
            logger.warning(
                "Gram countdown has unsupported expiry type transaction_id=%s type=%s",
                transaction_id, type(expiry).__name__,
            )
            continue
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)

        remaining = max(0, int((expiry - now).total_seconds()))
        chat_id = int(tx.get("payment_message_chat_id") or tx.get("payer_user_id") or 0)
        message_id = int(tx.get("payment_message_id") or 0)
        if not chat_id or not message_id:
            logger.warning(
                "Gram countdown missing Telegram message reference transaction_id=%s",
                transaction_id,
            )
            continue

        bot = await _get_gram_payment_screen_bot(tx)
        if bot is None:
            continue

        purpose = str(tx.get("purpose") or "").strip().lower()
        try:
            if remaining <= 0 or tx.get("gram_remote_expired"):
                # Give the gateway one final verification opportunity at the local
                # deadline. A verified payment must never be replaced by expiry UI.
                try:
                    verified, _ = (
                        (False, "expired")
                        if tx.get("gram_remote_expired")
                        else await verify_and_fulfill_gram_status(transaction_id)
                    )
                except Exception:
                    logger.warning(
                        "Final Gram verification failed at QR expiry transaction_id=%s",
                        transaction_id, exc_info=True,
                    )
                    verified = False

                current = await get_gateway_transaction(transaction_id)
                if verified or (current and current.get("status") in {"paid", "fulfilled"}):
                    continue

                expired = await mark_gram_transaction_expired(transaction_id)
                if not expired:
                    # Another worker may already have finalized the transaction.
                    current = await get_gateway_transaction(transaction_id)
                    if not current or current.get("status") != "expired":
                        continue
                    # Already expired: don't send duplicate expiry/plan messages.
                    if current.get("expiry_screen_sent_at"):
                        continue
                    expired = current

                metadata = tx.get("metadata") or {}
                purpose = str(tx.get("purpose") or "").strip().lower()
                payer_id = int(tx.get("payer_user_id") or 0)

                if purpose == "seller_plan":
                    from database.seller_subscriptions import get_config, effective_plan

                    cfg = await get_config()
                    selected_plan_id = str(tx.get("reference_id") or metadata.get("plan_id") or "")
                    plans = [
                        item for item in (cfg.get("paid_plans") or [])
                        if item.get("active", True)
                        or str(item.get("plan_id") or "") == selected_plan_id
                    ]
                    # Ensure the exact plan used to create this QR is always shown,
                    # even if it was subsequently disabled from new purchases.
                    if selected_plan_id and not any(
                        str(item.get("plan_id") or "") == selected_plan_id for item in plans
                    ):
                        selected = await get_paid_plan(selected_plan_id)
                        if selected:
                            plans.insert(0, selected)

                    current_plan, _ = await effective_plan(payer_id)
                    plan_lines = [
                        "💎 Buy / Change Seller Plan",
                        "",
                        "📊 Plan Limitations",
                        "• Clone Bots: seller-level limit",
                        "• Active Subscribers, Channels/Groups, Subscription Plans and Admins are per clone bot.",
                        "",
                    ]
                    keyboard = []
                    for plan in plans:
                        plan_id = str(plan.get("plan_id") or "")
                        if not plan_id:
                            continue
                        plan_name = str(plan.get("name") or "Plan")
                        plan_price = float(plan.get("price") or 0)
                        days = int(plan.get("duration_days") or 30)
                        plan_lines.extend([
                            f"• {plan_name} — ₹{plan_price:g} / {days} days",
                            f"  🤖 Clone Bots: {plan.get('bot_limit', 'Not set')}",
                            f"  👥 Active Subscribers: {plan.get('active_subscriber_limit', 'Not set')} / bot",
                            f"  📢 Channels / Groups: {plan.get('channel_limit', 'Not set')} / bot",
                            f"  📦 Subscription Plans: {plan.get('plan_limit', 'Not set')} / bot",
                            f"  👨‍💼 Admins: {plan.get('admin_limit', 'Not set')}",
                        ])
                        if not plan.get("branding_enabled", True):
                            plan_lines.append("  🏷️ Brand Tag: Removed")
                        plan_lines.append("")
                        current_price = float((current_plan or {}).get("price") or 0)
                        request_type = "upgrade" if plan_price >= current_price else "downgrade"
                        keyboard.append([InlineKeyboardButton(
                            f"Select {plan_name}",
                            callback_data=f"seller_buy_{request_type}_{plan_id}",
                        )])
                    if not keyboard:
                        plan_lines.append("The selected seller plan is currently unavailable.")
                    keyboard.append([InlineKeyboardButton("⬅ Back", callback_data="main_home")])
                    plan_page_text = "\n".join(plan_lines)
                else:
                    # Clone subscription checkout: retain the exact plan that created
                    # the QR, even if it is inactive now, plus the other active plans.
                    owner_id = int(tx.get("owner_id") or 0)
                    selected_plan_id = str(tx.get("reference_id") or metadata.get("plan_id") or "")
                    group_id = str(metadata.get("group_id") or "").strip() or None
                    plans = await get_plans(owner_id, True, group_id=group_id)
                    selected_plan = (
                        await get_plan(owner_id, selected_plan_id)
                        if selected_plan_id else None
                    )
                    if selected_plan and not any(
                        str(item.get("plan_id") or "") == selected_plan_id for item in plans
                    ):
                        plans.insert(0, selected_plan)

                    settings = await get_seller_settings(owner_id)
                    currency = str(settings.get("currency") or "INR").upper()
                    currency_symbols = {
                        "INR": "₹", "USD": "$", "EUR": "€", "GBP": "£",
                        "AED": "د.إ", "CAD": "CA$", "AUD": "A$", "SGD": "S$",
                        "JPY": "¥", "BDT": "৳", "NPR": "रु", "MYR": "RM",
                        "THB": "฿", "IDR": "Rp",
                    }
                    currency_mark = currency_symbols.get(currency, currency)
                    plan_lines = [
                        "📋 Available Plans",
                        "",
                        f"💱 Currency: {currency_mark} {currency}",
                        "",
                    ]
                    keyboard = []
                    for plan in plans:
                        plan_id = str(plan.get("plan_id") or "")
                        if not plan_id:
                            continue
                        plan_name = str(plan.get("name") or "Plan")
                        plan_price = float(plan.get("price") or 0)
                        duration_text = str(plan.get("duration_text") or "").strip()
                        detail = f" — {duration_text}" if duration_text else ""
                        plan_lines.append(f"• {plan_name}{detail} — {currency_mark}{plan_price:g}")
                        keyboard.append([InlineKeyboardButton(
                            f"Select {plan_name}",
                            callback_data=f"c_select_{plan_id}",
                        )])

                    if not keyboard:
                        selected_name = str(metadata.get("plan_name") or "your previous plan")
                        plan_lines.extend([
                            f"Your previous selection: {selected_name}",
                            "",
                            "This plan could not be loaded from the plan database. Please contact the seller.",
                        ])
                        keyboard.append([InlineKeyboardButton("⬅ Back", callback_data="c_buy")])
                    else:
                        keyboard.append([InlineKeyboardButton("⬅ Back", callback_data="c_buy")])
                    plan_page_text = "\n".join(plan_lines)

                # Delete the QR photo, then send a separate expiry notice and a
                # separate full plan page. Persist delivery to prevent duplicates.
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=message_id)
                except Exception:
                    logger.warning(
                        "Could not delete expired Gram QR message transaction_id=%s",
                        transaction_id, exc_info=True,
                    )
                    try:
                        await bot.edit_message_caption(
                            chat_id=chat_id,
                            message_id=message_id,
                            caption="⏰ QR CODE EXPIRED\n\nPlease select your plan again",
                            reply_markup=None,
                        )
                    except Exception:
                        logger.warning(
                            "Could not replace expired Gram QR caption transaction_id=%s",
                            transaction_id, exc_info=True,
                        )
                else:
                    await bot.send_message(
                        chat_id=chat_id,
                        text="⏰ QR CODE EXPIRED\n\nPlease select your plan again",
                        disable_web_page_preview=True,
                    )

                await bot.send_message(
                    chat_id=chat_id,
                    text=plan_page_text,
                    reply_markup=InlineKeyboardMarkup(keyboard),
                    disable_web_page_preview=True,
                )
                await update_gateway_transaction(
                    transaction_id,
                    expiry_screen_sent_at=datetime.now(timezone.utc),
                )
                updated += 1
                continue

            metadata = tx.get("metadata") or {}
            plan_name = str(metadata.get("plan_name") or "Subscription")
            amount = float(tx.get("gram_amount") or tx.get("amount") or 0)
            order_id = str(tx.get("gram_order_id") or tx.get("gateway_order_id") or transaction_id)
            caption = (
                f"💳 UPI PAYMENT\n\n"
                f"Plan: {plan_name}\n"
                f"Amount: ₹{amount:g}\n"
                f"Order ID: {order_id}\n\n"
                "📱 Scan QR to Pay\n"
                "Use any UPI app to scan this QR code.\n\n"
                f"⏳ Time remaining: {remaining // 60:02d}:{remaining % 60:02d}\n\n"
                "✅ Automatic Payment Verification\n"
                "Your plan activates automatically after successful payment."
            )
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=caption,
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "⬅ Back",
                        callback_data="seller_upgrade_plan" if purpose == "seller_plan" else "c_payment_back",
                    )
                ]]),
            )
            updated += 1
        except Exception:
            logger.warning(
                "Gram QR screen refresh failed transaction_id=%s scope=%s",
                transaction_id, tx.get("scope"),
                exc_info=True,
            )

    return updated

async def poll_gram_pending_transactions_job(batch_size: int = 100) -> int:
    transactions = await list_pending_gram_transactions(batch_size)
    processed = 0
    for tx in transactions:
        transaction_id = str(tx.get("transaction_id") or "")
        if not transaction_id:
            continue
        if bool(tx.get("gram_webhook_mode")):
            continue
        try:
            verified, _ = await verify_and_fulfill_gram_status(transaction_id)
            processed += int(bool(verified))
        except Exception as exc:
            logger.warning("Gram status check failed transaction_id=%s error_type=%s", transaction_id, type(exc).__name__)
    return processed


async def test_gateway_connection(scope: str, owner_id: int, gateway: str) -> dict:
    """Validate stored credentials without creating or charging a payment."""
    cfg = await get_gateway_config(scope, owner_id, decrypt=True)
    settings = (cfg.get("gateways") or {}).get(gateway) or {}
    mode = str(settings.get("mode") or "live").strip().lower()
    if mode not in {"test", "live"}:
        mode = "live"
    if gateway == "razorpay":
        key_id, key_secret = settings.get("key_id"), settings.get("key_secret")
        if not key_id or not key_secret:
            raise GatewayError("Razorpay Key ID or Key Secret is missing")
        auth = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
        await _request(
            "GET",
            "https://api.razorpay.com/v1/orders?count=1",
            headers={"Authorization": f"Basic {auth}"},
        )
        return {"ok": True, "gateway": gateway, "mode": mode}
    if gateway == "payu":
        if not settings.get("merchant_id"):
            raise GatewayError("PayU Merchant ID is missing")
        await _payu_access_token(settings, mode)
        return {"ok": True, "gateway": gateway, "mode": mode, "credentials_verified": True}
    if gateway == "instent":
        await _instent_token(settings)
        return {"ok": True, "gateway": gateway, "mode": "live", "credentials_verified": True}
    if gateway == "gram":
        if not str(settings.get("api_key") or "").strip():
            raise GatewayError("Gram API Key is missing")
        # Gram documents no non-transactional credential probe endpoint. Do not
        # create a live QR/order just to test; the first checkout verifies the key.
        return {"ok": True, "gateway": gateway, "mode": "test" if str(settings["api_key"]).startswith("test_") else "live", "credentials_verified": False}
    if gateway == "cashfree":
        # A missing test order should return 404 when authentication is valid.
        # Authentication failures return 401/403, so no real payment/order is created.
        probe_order = f"connection_test_{int(time.time())}"
        status, data = await _request_with_status(
            "GET",
            f"{_cashfree_base(mode)}/orders/{probe_order}",
            headers=_cashfree_headers(settings),
        )
        if status in {200, 404}:
            return {"ok": True, "gateway": gateway, "mode": mode}
        raise GatewayError(f"Cashfree authentication failed (HTTP {status}): {data}")
    raise GatewayError(f"Connection test for {gateway.title()} is not enabled in this launch version")


async def _get_transaction_gateway_config(transaction: dict, decrypt: bool = True) -> dict:
    """Load credentials from the transaction's own Owner or Seller scope."""
    return await get_gateway_config(
        str(transaction.get("scope") or "seller"),
        int(transaction.get("owner_id") or 0),
        decrypt=decrypt,
    )

async def create_checkout(transaction: dict) -> dict:
    cfg = await _get_transaction_gateway_config(transaction, decrypt=True)
    gateway = transaction["gateway"]
    settings = (cfg.get("gateways") or {}).get(gateway) or {}
    if not settings.get("enabled"):
        raise GatewayError(f"{gateway.title()} is disabled")
    if gateway == "razorpay":
        result = await _create_razorpay(transaction, settings)
    elif gateway == "cashfree":
        result = await _create_cashfree(transaction, settings)
    elif gateway == "payu":
        result = await _create_payu(transaction, settings)
    elif gateway == "instent":
        result = await _create_instent(transaction, settings)
    elif gateway == "gram":
        result = await _create_gram(transaction, settings)
        result["gram_webhook_mode"] = bool(settings.get("webhook_enabled") and settings.get("webhook_secret"))
        result["gram_poll_attempt"] = 0
    elif gateway == "phonepe":
        result = await _create_phonepe(transaction, settings)
    elif gateway == "paytm":
        result = await _create_paytm(transaction, settings)
    else:
        raise GatewayError("Unsupported gateway")
    await update_gateway_transaction(transaction["transaction_id"], **result)
    return result


async def _create_razorpay(tx: dict, s: dict) -> dict:
    key_id, key_secret = s.get("key_id"), s.get("key_secret")
    if not key_id or not key_secret:
        raise GatewayError("Razorpay credentials are incomplete")

    auth = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}", "Content-Type": "application/json"}
    mode = str(s.get("checkout_mode") or "payment_link").lower()

    if mode == "upi_qr":
        close_minutes = 30 if bool((tx.get("metadata") or {}).get("qr_prewarm")) else 20
        close_by = int((datetime.now(timezone.utc) + timedelta(minutes=close_minutes)).timestamp())
        payload = {
            "type": "upi_qr",
            "name": str(tx["metadata"].get("plan_name") or "Subscription Payment")[:100],
            "usage": "single_use",
            "fixed_amount": True,
            "payment_amount": int(round(float(tx["amount"]) * 100)),
            "description": str(tx["metadata"].get("description") or tx["purpose"])[:255],
            "close_by": close_by,
            "notes": {
                "transaction_id": str(tx["transaction_id"]),
                "plan_id": str(tx["metadata"].get("plan_id") or tx["reference_id"]),
                "owner_id": str(tx["owner_id"]),
            },
        }
        data = await _request(
            "POST",
            "https://api.razorpay.com/v1/payments/qr_codes",
            headers=headers,
            json=payload,
        )
        qr_id = str(data.get("id") or "")
        image_url = str(data.get("image_url") or "")
        image_content = str(data.get("image_content") or "")
        if not qr_id or (not image_url and not image_content):
            raise GatewayError("Razorpay QR Code was not returned by the API")
        returned_close_by = int(data.get("close_by") or close_by)
        return {
            "gateway_order_id": qr_id,
            "checkout_url": image_url,
            "qr_code_id": qr_id,
            "qr_image_url": image_url,
            "qr_image_content": image_content,
            "qr_close_by": returned_close_by,
            "checkout_mode": "upi_qr",
            "gateway_response": data,
            "status": "pending",
        }

    payload = {
        "amount": int(round(tx["amount"] * 100)),
        "currency": tx["currency"],
        "reference_id": tx["transaction_id"],
        "description": tx["metadata"].get("description", tx["purpose"]),
        "callback_url": f"{_base_url()}/payment/return/{tx['transaction_id']}",
        "callback_method": "get",
        "notes": {"transaction_id": tx["transaction_id"], "scope": tx["scope"], "owner_id": str(tx["owner_id"])},
    }
    data = await _request(
        "POST",
        "https://api.razorpay.com/v1/payment_links",
        headers=headers,
        json=payload,
    )
    return {
        "gateway_order_id": data.get("id", ""),
        "checkout_url": data.get("short_url", ""),
        "checkout_mode": "payment_link",
        "gateway_response": data,
        "status": "pending",
    }


async def _create_cashfree(tx: dict, s: dict) -> dict:
    mode = str(s.get("mode") or "live").strip().lower()
    if mode not in {"test", "live"}:
        mode = "live"
    base = _cashfree_base(mode)
    amount = round(float(tx["amount"]), 2)
    if amount <= 0:
        raise GatewayError("Cashfree amount must be greater than zero")

    metadata = tx.get("metadata") or {}
    raw_phone = "".join(ch for ch in str(metadata.get("phone", "")) if ch.isdigit())
    phone = raw_phone[-10:] if len(raw_phone) >= 10 else "9999999999"
    email = str(
        metadata.get("email")
        or f"telegram{tx['payer_user_id']}@example.com"
    ).strip()

    payload = {
        "order_id": tx["transaction_id"],
        "order_amount": amount,
        "order_currency": str(tx["currency"]).upper(),
        "customer_details": {
            "customer_id": str(tx["payer_user_id"]),
            "customer_phone": phone,
            "customer_email": email,
        },
        "order_meta": {
            "return_url": f"{_base_url()}/payment/return/{tx['transaction_id']}",
            "notify_url": f"{_base_url()}/webhooks/cashfree/{tx['scope']}/{tx['owner_id']}",
        },
        "order_note": metadata.get("description", tx["purpose"]),
    }
    data = await _request(
        "POST",
        f"{base}/orders",
        headers=_cashfree_headers(s, idempotency_key=tx["transaction_id"]),
        json=payload,
    )
    session_id = str(data.get("payment_session_id") or "")
    if not session_id:
        raise GatewayError("Cashfree payment session was not returned")

    checkout = f"{_base_url()}/checkout/cashfree/{tx['transaction_id']}"
    return {
        "gateway_order_id": tx["transaction_id"],
        "cashfree_cf_order_id": str(data.get("cf_order_id") or ""),
        "payment_session_id": session_id,
        "checkout_url": checkout,
        "gateway_response": data,
        "gateway_mode": mode,
        "status": "pending",
    }


async def _phonepe_token(s: dict) -> str:
    if not s.get("client_id") or not s.get("client_secret"):
        raise GatewayError("PhonePe credentials are incomplete")
    base = "https://api-preprod.phonepe.com/apis/pg-sandbox" if s.get("mode", "test") == "test" else "https://api.phonepe.com/apis/identity-manager"
    data = await _request("POST", f"{base}/v1/oauth/token", headers={"Content-Type": "application/x-www-form-urlencoded"}, data={"client_id": s["client_id"], "client_version": str(s.get("client_version", "1")), "client_secret": s["client_secret"], "grant_type": "client_credentials"})
    token = data.get("access_token")
    if not token:
        raise GatewayError(f"PhonePe token missing: {data}")
    return token


async def _create_phonepe(tx: dict, s: dict) -> dict:
    token = await _phonepe_token(s)
    base = "https://api-preprod.phonepe.com/apis/pg-sandbox" if s.get("mode", "test") == "test" else "https://api.phonepe.com/apis/pg"
    payload = {
        "merchantOrderId": tx["transaction_id"],
        "amount": int(round(tx["amount"] * 100)),
        "expireAfter": 1200,
        "paymentFlow": {"type": "PG_CHECKOUT", "merchantUrls": {"redirectUrl": f"{_base_url()}/payment/return/{tx['transaction_id']}"}},
        "disablePaymentRetry": False,
        "metaInfo": {"udf1": tx["transaction_id"], "udf2": tx["scope"], "udf3": str(tx["owner_id"]), "udf4": tx["purpose"]},
    }
    data = await _request("POST", f"{base}/checkout/v2/pay", headers={"Authorization": f"O-Bearer {token}", "Content-Type": "application/json"}, json=payload)
    return {"gateway_order_id": data.get("orderId", tx["transaction_id"]), "checkout_url": data.get("redirectUrl", ""), "gateway_response": data, "status": "pending"}


async def _create_paytm(tx: dict, s: dict) -> dict:
    mid, merchant_key = s.get("mid"), s.get("merchant_key")
    if not mid or not merchant_key:
        raise GatewayError("Paytm credentials are incomplete")
    host = "https://securestage.paytmpayments.com" if s.get("mode", "test") == "test" else "https://secure.paytmpayments.com"
    body = {
        "requestType": "Payment",
        "mid": mid,
        "websiteName": s.get("website_name") or ("WEBSTAGING" if s.get("mode", "test") == "test" else "DEFAULT"),
        "orderId": tx["transaction_id"],
        "callbackUrl": f"{_base_url()}/webhooks/paytm/{tx['scope']}/{tx['owner_id']}",
        "txnAmount": {"value": f"{tx['amount']:.2f}", "currency": tx["currency"]},
        "userInfo": {"custId": str(tx["payer_user_id"])},
    }
    signature = PaytmChecksum.generateSignature(json.dumps(body, separators=(",", ":")), merchant_key)
    data = await _request("POST", f"{host}/theia/api/v1/initiateTransaction?mid={mid}&orderId={tx['transaction_id']}", headers={"Content-Type": "application/json"}, json={"body": body, "head": {"signature": signature}})
    txn_token = (data.get("body") or {}).get("txnToken")
    if not txn_token:
        raise GatewayError(f"Paytm transaction token missing: {data}")
    return {"gateway_order_id": tx["transaction_id"], "txn_token": txn_token, "checkout_url": f"{_base_url()}/checkout/paytm/{tx['transaction_id']}", "gateway_response": data, "status": "pending", "paytm_host": host, "paytm_mid": mid}


async def verify_and_fulfill_cashfree_return(transaction_id: str) -> tuple[bool, str]:
    """Verify a Cashfree order from the browser return route.

    Cashfree webhooks can be delayed or blocked by dashboard configuration.
    The return route therefore performs the same server-side verification and
    idempotent fulfillment without trusting browser query parameters.
    """
    tx = await get_gateway_transaction(str(transaction_id))
    if not tx or tx.get("gateway") != "cashfree":
        return False, "transaction not found"
    if tx.get("status") == "fulfilled" or tx.get("fulfilled_at") is not None:
        return True, "already fulfilled"

    cfg = await get_gateway_config(tx["scope"], tx["owner_id"], decrypt=True)
    settings = (cfg.get("gateways") or {}).get("cashfree") or {}
    try:
        payment_id, verified_payload = await _verify_cashfree_payment(tx, settings)
    except GatewayError as exc:
        await update_gateway_transaction(
            tx["transaction_id"],
            status="verification_pending",
            verification_error=str(exc)[:500],
            verification_checked_at=time.time(),
        )
        return False, str(exc)

    await claim_transaction_success(
        tx["transaction_id"],
        str(payment_id),
        {"source": "cashfree_return", "server_verification": verified_payload},
    )
    work = await claim_transaction_fulfillment(tx["transaction_id"])
    if not work:
        current = await get_gateway_transaction(tx["transaction_id"])
        if current and (current.get("status") == "fulfilled" or current.get("fulfilled_at") is not None):
            return True, "already fulfilled"
        return True, "already processing"
    try:
        await fulfill_transaction(work)
    except Exception as exc:
        await mark_transaction_fulfillment_retry(tx["transaction_id"], str(exc))
        raise
    return True, "fulfilled"


async def _verify_razorpay_qr_payment(tx: dict, settings: dict) -> tuple[str, dict]:
    """Fetch the QR's payments and verify the exact expected amount/currency."""
    key_id, key_secret = settings.get("key_id"), settings.get("key_secret")
    qr_id = str(tx.get("qr_code_id") or tx.get("gateway_order_id") or "")
    if not key_id or not key_secret or not qr_id:
        raise GatewayError("Razorpay QR verification data is incomplete")
    auth = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}"}
    data = await _request(
        "GET",
        f"https://api.razorpay.com/v1/payments/qr_codes/{qr_id}/payments",
        headers=headers,
    )
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise GatewayError("Razorpay QR payment verification response is invalid")
    expected_amount = int(round(float(tx.get("amount") or 0) * 100))
    successful = next(
        (item for item in reversed(items)
         if str(item.get("status") or "").lower() == "captured"
         and int(item.get("amount") or 0) == expected_amount
         and str(item.get("currency") or tx.get("currency") or "INR").upper() == str(tx.get("currency") or "INR").upper()),
        None,
    )
    if not successful or not successful.get("id"):
        raise GatewayError("No matching captured Razorpay QR payment found")
    return str(successful["id"]), {"qr": {"id": qr_id}, "payment": successful}


async def verify_and_process_webhook(gateway: str, scope: str, owner_id: int, headers: dict[str, str], raw_body: bytes, payload: dict) -> tuple[bool, str]:
    cfg = await get_gateway_config(scope, owner_id, decrypt=True)
    s = (cfg.get("gateways") or {}).get(gateway) or {}
    if gateway == "razorpay":
        secret = s.get("webhook_secret", "")
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if not secret or not hmac.compare_digest(expected, headers.get("x-razorpay-signature", "")):
            return False, "invalid signature"
        await mark_valid_webhook_received(scope, owner_id, "razorpay")
        event = payload.get("event", "")
        entity = (((payload.get("payload") or {}).get("payment") or {}).get("entity") or {})
        order = (((payload.get("payload") or {}).get("payment_link") or {}).get("entity") or {})
        qr_entity = (((payload.get("payload") or {}).get("qr_code") or {}).get("entity") or {})
        qr_id = str(qr_entity.get("id") or "")
        txid = (
            qr_id if event == "qr_code.credited" and qr_id
            else (entity.get("notes") or {}).get("transaction_id")
            or order.get("reference_id")
            or (qr_entity.get("notes") or {}).get("transaction_id")
            or qr_id
        )
        success = event in {"payment.captured", "order.paid", "payment_link.paid", "qr_code.credited"}
        payment_id = entity.get("id", "")
        if not payment_id and order.get("payments"):
            payment_id = order.get("payments", [{}])[-1].get("payment_id", "")
        event_key = payload.get("account_id", "") + ":" + event + ":" + str(entity.get("id") or order.get("id") or qr_entity.get("id"))
    elif gateway == "cashfree":
        timestamp = headers.get("x-webhook-timestamp", "")
        signature = headers.get("x-webhook-signature", "")
        client_secret = str(s.get("client_secret", ""))
        if not client_secret or not timestamp or not signature:
            return False, "cashfree webhook credentials/headers missing"
        signed_payload = timestamp.encode("utf-8") + raw_body
        expected = base64.b64encode(
            hmac.new(client_secret.encode("utf-8"), signed_payload, hashlib.sha256).digest()
        ).decode("utf-8")
        if not hmac.compare_digest(expected, signature):
            return False, "invalid signature"
        data = payload.get("data") or {}
        order, payment = data.get("order") or {}, data.get("payment") or {}
        txid = order.get("order_id")
        payment_status = str(payment.get("payment_status", "")).upper()
        success = payment_status == "SUCCESS"
        payment_id = str(payment.get("cf_payment_id", ""))
        event_type = str(payload.get("type") or "PAYMENT_EVENT")
        event_key = (
            headers.get("x-idempotency-key")
            or f"{event_type}:{txid}:{payment_id}:{payment_status}"
            or hashlib.sha256(raw_body).hexdigest()
        )
    elif gateway == "phonepe":
        username = s.get("webhook_username", "")
        password = s.get("webhook_password", "")
        if not username or not password:
            return False, "webhook credentials not configured"
        expected = hashlib.sha256(f"{username}:{password}".encode()).hexdigest()
        if not hmac.compare_digest(expected.lower(), headers.get("authorization", "").replace("SHA256 ", "").lower()):
            return False, "invalid authorization"
        body = payload.get("payload") or payload
        txid = body.get("merchantOrderId") or ((body.get("metaInfo") or {}).get("udf1"))
        success = body.get("state") == "COMPLETED"
        payment_id = body.get("orderId", "")
        event_key = payload.get("event") or f"{txid}:{body.get('state')}"
    elif gateway == "paytm":
        checksum = payload.get("CHECKSUMHASH") or payload.get("checksumhash")
        params = {k: str(v) for k, v in payload.items() if k.upper() != "CHECKSUMHASH"}
        if not checksum or not PaytmChecksum.verifySignature(params, s.get("merchant_key", ""), checksum):
            return False, "invalid checksum"
        txid = payload.get("ORDERID") or payload.get("orderId")
        success = payload.get("STATUS") == "TXN_SUCCESS"
        payment_id = payload.get("TXNID", "")
        event_key = f"{txid}:{payment_id}:{payload.get('STATUS')}"
    else:
        return False, "unsupported gateway"

    if not txid:
        return False, "transaction not found"
    tx = await get_gateway_transaction(str(txid))
    if not tx:
        tx = await get_transaction_by_gateway_order(gateway, str(txid))
    if not tx:
        return False, "unknown transaction"
    if tx.get("gateway") != gateway:
        return False, "gateway mismatch"
    if tx.get("scope") != scope or int(tx.get("owner_id", -1)) != int(owner_id):
        return False, "payment scope mismatch"

    # A Gram order that has been locally expired must never be revived by a
    # delayed webhook or late payment notification.
    if gateway == "gram" and tx.get("status") == "expired":
        return False, "Gram QR transaction expired"

    if gateway == "razorpay" and event == "qr_code.credited" and success:
        try:
            verified_payment_id, verified_payload = await _verify_razorpay_qr_payment(tx, s)
        except GatewayError as exc:
            await update_gateway_transaction(
                tx["transaction_id"],
                status="verification_pending",
                verification_error=str(exc)[:500],
                last_gateway_event=payload,
            )
            return False, str(exc)
        payment_id = verified_payment_id
        payload = {**payload, "server_verification": verified_payload}
        await delete_razorpay_qr_pool_entry(str(tx.get("qr_code_id") or tx.get("gateway_order_id") or qr_id))

    if gateway == "cashfree" and success:
        try:
            verified_payment_id, verified_payload = await _verify_cashfree_payment(tx, s)
        except GatewayError as exc:
            await update_gateway_transaction(
                tx["transaction_id"],
                status="verification_pending",
                verification_error=str(exc)[:500],
                last_gateway_event=payload,
            )
            return False, str(exc)
        payment_id = verified_payment_id
        payload = {**payload, "server_verification": verified_payload}

    fresh_event = await reserve_webhook_event(
        gateway,
        str(event_key),
        payload,
    )
    if not success:
        if fresh_event:
            if gateway == "cashfree":
                # Cashfree permits multiple payment attempts for one order. A
                # failed attempt must not permanently close the Telegram order.
                await update_gateway_transaction(
                    tx["transaction_id"],
                    status="pending",
                    last_gateway_failure=payload,
                    failure_reason="Cashfree payment attempt failed",
                )
            else:
                await mark_transaction_failed(
                    tx["transaction_id"],
                    "gateway reported failure",
                    payload,
                )
        return True, "failure attempt recorded"

    if tx.get("status") == "fulfilled":
        return True, "already processed"

    await claim_transaction_success(
        tx["transaction_id"],
        str(payment_id),
        payload,
    )

    work = await claim_transaction_fulfillment(tx["transaction_id"])
    if not work:
        current = await get_gateway_transaction(tx["transaction_id"])
        if current and current.get("status") == "fulfilled":
            return True, "already processed"
        return True, "already processing"

    try:
        await fulfill_transaction(work)
    except Exception as exc:
        await mark_transaction_fulfillment_retry(
            tx["transaction_id"],
            str(exc),
        )
        raise
    return True, "processed"


async def cancel_previous_razorpay_qr_for_same_plan(
    bot, owner_id: int, payer_user_id: int, bot_id: int, plan_id: str
) -> int:
    """Remove the user's previous QR for the same plan before showing a new one.

    Different plans are intentionally untouched. The QR is also closed at
    Razorpay and its pool record is deleted so it cannot later trigger an
    unexpected subscription.
    """
    txs = await claim_active_razorpay_qr_transaction_for_cancel(
        int(owner_id), int(payer_user_id), int(bot_id), str(plan_id)
    )
    if not txs:
        return 0

    cfg = await get_gateway_config("seller", int(owner_id), decrypt=True)
    settings = (cfg.get("gateways") or {}).get("razorpay") or {}
    removed = 0
    for tx in txs:
        chat_id = int(tx.get("payment_message_chat_id") or payer_user_id)
        message_id = int(tx.get("payment_message_id") or 0)
        if message_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=message_id)
            except Exception:
                pass
        qr_id = str(tx.get("qr_code_id") or tx.get("gateway_order_id") or "")
        if qr_id:
            await _close_razorpay_qr(qr_id, settings)
            await delete_razorpay_qr_pool_entry(qr_id)
        removed += 1
    return removed


async def _close_razorpay_qr(qr_code_id: str, settings: dict) -> None:
    key_id, key_secret = settings.get("key_id"), settings.get("key_secret")
    if not key_id or not key_secret or not qr_code_id:
        return
    auth = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    try:
        await _request(
            "POST",
            f"https://api.razorpay.com/v1/payments/qr_codes/{qr_code_id}/close",
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
            json={},
        )
    except Exception:
        # The QR may already be closed by Razorpay. Local cleanup is still
        # required so expired pool records never accumulate.
        pass


async def prewarm_razorpay_qr_pool_job(target_per_plan: int = 5) -> int:
    """Keep a small, fresh QR pool ready for busy sellers.

    Pool QR codes are created with a 30-minute Razorpay lifetime, while users
    are only assigned codes having more than 20 minutes remaining. Work is
    bounded and concurrent so many sellers/plans do not make the scheduler
    block on one Razorpay request at a time.
    """
    created = 0
    owners = await list_razorpay_qr_pool_owners()
    target = max(1, min(int(target_per_plan), 5))
    from services.bot_manager import bot_manager
    sem = asyncio.Semaphore(4)

    async def ensure_plan(owner_id: int, bot_id: int, bot, plan: dict, settings: dict) -> int:
        plan_id = str(plan.get("plan_id") or "")
        amount = float(plan.get("price") or 0)
        if not plan_id or amount <= 0:
            return 0
        async with sem:
            made = 0
            available = await count_available_razorpay_qr_pool(
                owner_id, plan_id, amount, "INR", bot_id=bot_id,
                minimum_valid_seconds=20 * 60,
            )
            for _ in range(max(0, target - available)):
                try:
                    fake_tx = {
                        "transaction_id": "prewarm_" + uuid4().hex,
                        "owner_id": owner_id,
                        "amount": amount,
                        "currency": "INR",
                        "metadata": {
                            "plan_id": plan_id,
                            "plan_name": str(plan.get("name") or "Subscription")[:100],
                            "description": f"{str(plan.get('name') or 'Subscription')} subscription",
                            "qr_prewarm": True,
                        },
                        "purpose": "child_subscription",
                    }
                    checkout = await _create_razorpay(fake_tx, settings)
                    row = await create_razorpay_qr_pool_entry(
                        owner_id=owner_id,
                        bot_id=bot_id,
                        plan_id=plan_id,
                        amount=amount,
                        currency="INR",
                        qr_code_id=str(checkout.get("qr_code_id") or ""),
                        image_url=str(checkout.get("qr_image_url") or ""),
                        image_content=str(checkout.get("qr_image_content") or ""),
                        telegram_file_id="",
                        qr_close_by=int(checkout.get("qr_close_by") or 0),
                        gateway_response=checkout.get("gateway_response") or {},
                    )
                    made += 1
                except Exception as exc:
                    logger.exception(
                        "Razorpay QR prewarm/cache failed owner_id=%s bot_id=%s plan_id=%s",
                        owner_id, bot_id, plan_id,
                    )
                    error_text = str(exc).lower()
                    if "401" in error_text or "authentication failed" in error_text or "bad_request_error" in error_text:
                        try:
                            await save_gateway_config("seller", owner_id, "razorpay", {"qr_prewarm_paused": True})
                            logger.error("Razorpay QR prewarm paused after authentication failure owner_id=%s; replace credentials to retry", owner_id)
                        except Exception:
                            logger.exception("Could not pause failing Razorpay QR prewarm owner_id=%s", owner_id)
                    break
            # IMPORTANT: never send prewarmed QR images to the seller/owner chat.
            # The previous Telegram file_id cache implementation had to send a
            # temporary photo to obtain a file_id, which made clone bots visibly
            # post/delete QR images in the owner chat during background prewarming.
            # User checkout already builds the QR locally from image_content, so
            # no Telegram upload is needed here.
            return made

    async def ensure_owner(owner_id: int) -> int:
        try:
            cfg = await get_gateway_config("seller", owner_id, decrypt=True)
            settings = (cfg.get("gateways") or {}).get("razorpay") or {}
            if (not settings.get("enabled")
                    or settings.get("qr_prewarm_paused")
                    or str(settings.get("checkout_mode") or "payment_link").lower() != "upi_qr"):
                return 0
            plans = await get_plans(owner_id, True)
            bots = await get_bots(owner_id)
            tasks = []
            for br in bots:
                bot_id = int(br.get("bot_id") or 0)
                running = bot_manager.get_running(bot_id) if bot_id else None
                if not running:
                    continue
                bot = running.application.bot
                for plan in plans:
                    tasks.append(ensure_plan(owner_id, bot_id, bot, plan, settings))
            results = await asyncio.gather(*tasks, return_exceptions=True)
            total = 0
            for result in results:
                if isinstance(result, Exception):
                    logger.exception("Razorpay QR plan prewarm task failed owner_id=%s", owner_id, exc_info=result)
                else:
                    total += int(result or 0)
            return total
        except Exception:
            logger.exception("Razorpay QR pool refresh failed owner_id=%s", owner_id)
            return 0

    results = await asyncio.gather(*(ensure_owner(owner_id) for owner_id in owners), return_exceptions=True)
    for result in results:
        if not isinstance(result, Exception):
            created += int(result or 0)
    return created

async def cleanup_razorpay_qr_pool_job() -> int:
    """Close and delete every expired QR pool record, including assigned ones."""
    rows = await get_expired_razorpay_qr_pool_entries(limit=500)
    if not rows:
        return 0
    deleted = 0
    settings_cache: dict[int, dict] = {}
    for row in rows:
        owner_id = int(row.get("owner_id") or 0)
        if owner_id not in settings_cache:
            try:
                cfg = await get_gateway_config("seller", owner_id, decrypt=True)
                settings_cache[owner_id] = (cfg.get("gateways") or {}).get("razorpay") or {}
            except Exception:
                settings_cache[owner_id] = {}
        await _close_razorpay_qr(str(row.get("qr_code_id") or ""), settings_cache[owner_id])
        deleted += await delete_razorpay_qr_pool_entry(str(row.get("qr_code_id") or ""))
    return deleted


async def expire_razorpay_qr_transactions_job() -> int:
    """Expire local Razorpay QR screens and replace them with the plan menu."""
    rows = await expire_due_razorpay_qr_transactions(limit=100)
    if not rows:
        return 0

    from database.seller_data import get_plans, get_seller_settings
    from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup

    processed = 0
    for tx in rows:
        transaction_id = str(tx.get("transaction_id") or "")
        if not transaction_id:
            continue
        # A QR webhook may arrive just before this scheduler tick. Re-check the
        # transaction before editing the user's payment screen.
        current = await get_gateway_transaction(transaction_id)
        if not current or current.get("status") in {"paid", "fulfilled"}:
            continue
        expired = await mark_transaction_expired(transaction_id)
        if not expired:
            continue

        owner_id = int(expired.get("owner_id") or 0)
        user_id = int(expired.get("payer_user_id") or 0)
        plans = await get_plans(owner_id, True)
        settings = await get_seller_settings(owner_id)
        currency = str(settings.get("currency") or "INR").upper()
        lines = ["⏳ Payment QR Expired", "", "This payment QR code has expired.", "Please select a plan again.", ""]
        rows_kb = []
        for plan in plans:
            rows_kb.append([InlineKeyboardButton(
                f"Buy {plan['name']} - ₹{float(plan['price']):g}",
                callback_data=f"c_select_{plan['plan_id']}",
            )])
        rows_kb.append([InlineKeyboardButton("⬅ Back", callback_data="c_buy")])
        markup = InlineKeyboardMarkup(rows_kb)

        chat_id = int(expired.get("payment_message_chat_id") or user_id)
        message_id = int(expired.get("payment_message_id") or 0)
        if message_id:
            try:
                from services.bot_manager import bot_manager
                running = bot_manager.get_running(int((expired.get("metadata") or {}).get("bot_id") or 0))
                bot = running.application.bot if running else None
                owned_bot = None
                if bot is None:
                    token = await get_decrypted_bot_token(int((expired.get("metadata") or {}).get("bot_id") or 0))
                    if token:
                        owned_bot = Bot(token)
                        await owned_bot.initialize()
                        bot = owned_bot
                if bot:
                    if expired.get("payment_message_type") == "photo":
                        # Telegram cannot convert a photo message into a text-only
                        # message. Delete the expired QR photo and send the expired
                        # notice + the same plan menu as a fresh text message.
                        try:
                            await bot.delete_message(chat_id=chat_id, message_id=message_id)
                        except Exception:
                            pass
                        await bot.send_message(
                            chat_id=chat_id,
                            text="\n".join(lines),
                            reply_markup=markup,
                            disable_web_page_preview=True,
                        )
                    else:
                        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text="\n".join(lines), reply_markup=markup)
                if owned_bot:
                    await owned_bot.shutdown()
            except Exception:
                logger.exception("Could not replace expired Razorpay QR message transaction_id=%s", transaction_id)
        processed += 1
    return processed


async def _delete_pending_payment_message(tx: dict) -> None:
    """Remove the original payment screen using the bot that sent it."""
    chat_id = int(tx.get("payment_message_chat_id") or tx.get("payer_user_id") or 0)
    message_id = int(tx.get("payment_message_id") or 0)
    if not chat_id or not message_id or tx.get("payment_message_deleted_at"):
        return
    try:
        if str(tx.get("gateway") or "").strip().lower() == "gram":
            # Gram seller-plan QR messages are sent by the main SaaS bot
            # (scope="owner"), while clone subscription QR messages are sent
            # by the exact clone bot. Reuse the same resolver as the countdown.
            bot = await _get_gram_payment_screen_bot(tx)
            if bot is None:
                raise GatewayError("Telegram bot for the Gram payment screen is unavailable")
        else:
            from services.bot_manager import bot_manager
            data_owner_id = int((tx.get("metadata") or {}).get("data_owner_id") or tx.get("owner_id") or 0)
            bot_id = int((tx.get("metadata") or {}).get("bot_id") or 0)
            running = bot_manager.get_running(data_owner_id) or (bot_manager.get_running(bot_id) if bot_id else None)
            if not running:
                record = await get_bot_by_data_owner_id(data_owner_id)
                if record:
                    started = await bot_manager.start_bot(int(record.get("bot_id") or bot_id or 0))
                    running = (bot_manager.get_running(data_owner_id) or (bot_manager.get_running(bot_id) if bot_id else None)) if started else None
            if not running:
                raise GatewayError("Telegram bot for the payment screen is unavailable")
            bot = running.application.bot

        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        await update_gateway_transaction(
            tx["transaction_id"],
            payment_message_deleted_at=datetime.now(timezone.utc),
        )
    except Exception:
        logger.exception("Could not delete pending payment message transaction_id=%s", tx.get("transaction_id"))


async def fulfill_transaction(tx: dict) -> None:
    if tx["purpose"] == "seller_plan":
        plan_id = tx["metadata"]["plan_id"]
        plan = await get_paid_plan(plan_id)
        if not plan:
            raise GatewayError("Seller plan no longer exists")
        purchase = await process_verified_plan_purchase(
            tx["payer_user_id"],
            plan_id,
            int(plan.get("duration_days", 30)),
            source=f"gateway:{tx['gateway']}",
            amount=tx["amount"],
            payment_reference=tx["transaction_id"],
            approved_by=0,
        )
        payment_record = {
            "payment_id": tx.get("gateway_payment_id") or tx["transaction_id"],
            "plan": plan.get("name", plan_id),
            "amount": tx["amount"],
        }
        invoice = await create_invoice(0, tx["payer_user_id"], payment_record, "Platform Owner")
        await audit(
            "seller_plan_gateway_paid",
            tx["payer_user_id"],
            0,
            {
                "transaction_id": tx["transaction_id"],
                "gateway": tx["gateway"],
                "plan_id": plan_id,
                "request_type": tx.get("metadata", {}).get("request_type", "upgrade"),
                "invoice_no": invoice.get("invoice_no"),
            },
        )
        fulfilled = await mark_transaction_fulfilled(
            tx["transaction_id"],
            {
                "plan_id": plan_id,
                "expiry_date": purchase.get("expiry_date"),
                "purchase_status": purchase.get("status"),
                "payment_id": purchase.get("payment_id"),
                "invoice_no": invoice.get("invoice_no"),
            },
        )
        if not fulfilled:
            return

        # Remove the successful Gram QR payment screen before sending the
        # automatic payment verification receipt. Other gateways are unchanged.
        if str(tx.get("gateway") or "").strip().lower() == "gram":
            await _delete_pending_payment_message(tx)

        # All seller-plan messages are emitted here, after fulfillment is saved.
        # Separate atomic notification claims guarantee exactly one message for
        # each stage even when Razorpay sends payment.captured, order.paid and
        # payment_link.paid almost simultaneously.
        from keep_alive import send_runtime_message

        if await claim_transaction_notification(
            tx["transaction_id"], "seller_plan_payment_verified"
        ):
            try:
                duration_days = int(plan.get("duration_days", 30) or 30)
                status_line = (
                    "✅ Your seller plan has been extended successfully."
                    if purchase.get("decision") == "same_plan_extended"
                    else "✅ Your payment is secure. Please complete the plan decision below."
                )
                payment_text = (
                    "✅ Payment verified automatically\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📦 Plan Name: {plan.get('name', plan_id)}\n"
                    f"💰 Amount: ₹{float(tx.get('amount') or 0):g}\n"
                    f"💳 Gateway: {str(tx.get('gateway') or '').title() or '-'}\n"
                    f"🧾 Transaction ID: {tx.get('gateway_payment_id') or tx.get('transaction_id') or '-'}\n"
                    f"⌛ Duration: {duration_days} days\n"
                    f"🧾 Invoice: {invoice.get('invoice_no', '-')}\n"
                    "━━━━━━━━━━━━━━━━━━━━━━\n\n"
                    f"{status_line}"
                )
                await send_runtime_message(tx["payer_user_id"], payment_text)
                await complete_transaction_notification(
                    tx["transaction_id"],
                    "seller_plan_payment_verified",
                    {"purchase_status": purchase.get("status")},
                )
            except Exception as exc:
                await fail_transaction_notification(
                    tx["transaction_id"],
                    "seller_plan_payment_verified",
                    str(exc),
                )

        # A second message is needed only when the purchased plan differs from
        # the active plan. It is deliberately sent after the verified message.
        if purchase.get("status") == "decision_required" and await claim_transaction_notification(
            tx["transaction_id"], "seller_plan_change_detected"
        ):
            try:
                from handlers.seller import plan_change_text, plan_change_keyboard

                await send_runtime_message(
                    tx["payer_user_id"],
                    plan_change_text(purchase),
                    reply_markup=plan_change_keyboard(purchase["payment_id"]),
                )
                await complete_transaction_notification(
                    tx["transaction_id"],
                    "seller_plan_change_detected",
                    {"payment_id": purchase.get("payment_id")},
                )
            except Exception as exc:
                await fail_transaction_notification(
                    tx["transaction_id"],
                    "seller_plan_change_detected",
                    str(exc),
                )
        return
    if tx["purpose"] == "child_subscription":
        # Do not let a newer webhook steal capacity from an older paid purchase
        # that is still waiting in the fulfillment queue.
        if await has_earlier_paid_child_transaction(tx):
            await mark_transaction_fulfillment_retry(
                tx["transaction_id"],
                "Waiting for an earlier paid subscription transaction (FIFO)",
            )
            return

        seller_id = int((tx.get("metadata") or {}).get("data_owner_id") or tx["owner_id"])
        plan = await get_plan(seller_id, tx["metadata"]["plan_id"])
        if not plan:
            raise GatewayError("Child subscription plan no longer exists")
        tx_metadata = tx.get("metadata") or {}
        payment_amount = float(
            tx_metadata.get("plan_amount", tx.get("amount", 0)) or 0
        )
        stars_amount = int(tx_metadata.get("stars_amount") or 0)
        seller_account_id = int((tx.get('metadata') or {}).get('seller_account_id') or seller_id)
        scope_owner_id = int((tx.get('metadata') or {}).get('data_owner_id') or seller_id)
        limit_status = await seller_subscriber_limit_status(
            seller_account_id,
            int(tx["payer_user_id"]),
            scope_owner_id=scope_owner_id,
            group_id=str(plan.get("group_id") or ""),
        )
        if limit_status.get("at_limit") and not limit_status.get("already_active"):
            # Payment is already verified by the gateway. Do NOT mark it failed:
            # retain it as paid_unfulfilled so the recovery job can activate it
            # automatically as soon as subscriber capacity becomes available.
            await mark_transaction_fulfillment_retry(
                tx["transaction_id"], "Verified payment waiting for seller subscriber capacity"
            )

            # Replace the existing payment screen in the SAME clone bot chat.
            # Never use the main-bot runtime sender for clone subscription payments.
            if await claim_transaction_notification(tx["transaction_id"], "subscriber_limit_buyer"):
                try:
                    limit_text = (
                        "⚠️ Active Subscriber Limit Reached\n\n"
                        "✅ Your payment has been verified successfully.\n"
                        "Your subscription is waiting because the seller's active subscriber limit is full.\n\n"
                        "💾 Your payment and plan details are saved. You do not need to pay again or select the plan again.\n"
                        "🔔 Your subscription confirmation and group invite link will be sent automatically as soon as a slot becomes available."
                    )
                    from services.bot_manager import bot_manager
                    bot_id = int((tx.get("metadata") or {}).get("bot_id") or 0)
                    # Resolve the exact clone runtime first. Seller/data-owner IDs
                    # are not guaranteed to equal a clone bot ID.
                    running = bot_manager.get_running(bot_id) if bot_id else None
                    if not running:
                        record = await get_bot_by_data_owner_id(seller_id)
                        if record:
                            resolved_bot_id = int(record.get("bot_id") or bot_id or 0)
                            running = bot_manager.get_running(resolved_bot_id) if resolved_bot_id else None
                            if not running and resolved_bot_id:
                                started = await bot_manager.start_bot(resolved_bot_id)
                                if started:
                                    running = bot_manager.get_running(resolved_bot_id)
                    if not running:
                        raise GatewayError("Clone bot is unavailable for pending-limit notice")
                    bot = running.application.bot
                    chat_id = int(tx.get("payment_message_chat_id") or tx["payer_user_id"])
                    message_id = int(tx.get("payment_message_id") or 0)
                    edited = False
                    if message_id:
                        try:
                            if tx.get("payment_message_type") == "photo":
                                await bot.edit_message_caption(
                                    chat_id=chat_id, message_id=message_id,
                                    caption=limit_text, reply_markup=None,
                                )
                            else:
                                await bot.edit_message_text(
                                    chat_id=chat_id, message_id=message_id,
                                    text=limit_text, reply_markup=None,
                                )
                            edited = True
                        except Exception as edit_exc:
                            logger.warning(
                                "Could not edit payment screen for limit notice transaction=%s: %s",
                                tx["transaction_id"], edit_exc,
                            )
                    if not edited and str(tx.get("gateway") or "").lower() == "telegram_stars":
                        # Telegram's successful_payment update does not carry the
                        # original invoice message ID. For Stars, send one durable,
                        # idempotently-claimed notice rather than losing the warning.
                        await bot.send_message(chat_id=int(tx["payer_user_id"]), text=limit_text)
                        edited = True
                    if not edited:
                        # For external gateway checkout, preserve the existing
                        # single-message behavior: edit the original payment page.
                        raise GatewayError(
                            "Original payment page could not be edited; refusing to send a duplicate message"
                        )
                    await complete_transaction_notification(
                        tx["transaction_id"], "subscriber_limit_buyer",
                        {"status": "edited" if tx.get("payment_message_id") else "sent"},
                    )
                except Exception as exc:
                    await fail_transaction_notification(
                        tx["transaction_id"], "subscriber_limit_buyer", str(exc)
                    )
                    logger.exception("Buyer subscriber-limit notice failed transaction=%s", tx["transaction_id"])

            if await claim_transaction_notification(tx["transaction_id"], "subscriber_limit_seller"):
                try:
                    from services.bot_manager import bot_manager
                    notice = await bot_manager.notify_subscriber_limit(
                        seller_id,
                        int(tx["payer_user_id"]),
                        plan.get("name", "Subscription"),
                        tx.get("amount", 0),
                        plan=plan,
                        purchased=True,
                        bot_id=int((tx.get("metadata") or {}).get("bot_id") or 0),
                    )
                    await complete_transaction_notification(
                        tx["transaction_id"], "subscriber_limit_seller", notice
                    )
                    await audit(
                        "child_gateway_subscriber_limit",
                        tx["payer_user_id"],
                        seller_id,
                        {"transaction_id": tx["transaction_id"], **notice},
                    )
                except Exception as exc:
                    await fail_transaction_notification(
                        tx["transaction_id"], "subscriber_limit_seller", str(exc)
                    )
                    logger.exception("Subscriber-limit notification failed transaction=%s", tx["transaction_id"])
            return

        # Capacity is available now; remove the old pending/limit message before
        # sending the normal success receipt and private invite link.
        await _delete_pending_payment_message(tx)

        payment = await create_automatic_payment(
            seller_id, tx["payer_user_id"], plan, tx["gateway"],
            tx["transaction_id"], tx.get("gateway_payment_id", ""),
            stars_amount=stars_amount or None,
        )

        # Capture the state before activation so every payment method can show
        # whether this purchase created a new subscription or extended an active one.
        group_id = str(plan.get("group_id") or "").strip()
        # Use the target snapshot captured when checkout was created. A group
        # connected later must not be added to an older purchase.
        tx_metadata = tx.get("metadata") or {}
        target_chat_ids = [int(x) for x in (tx_metadata.get("target_chat_ids") or plan.get("target_chat_ids") or [])]
        now = datetime.now(timezone.utc)
        if group_id:
            existing_sub = await get_plan_group_subscription(seller_id, tx["payer_user_id"], group_id)
        else:
            existing_sub = await get_subscription(seller_id, tx["payer_user_id"])
        previous_expiry = (existing_sub or {}).get("expiry_date")
        if previous_expiry and previous_expiry.tzinfo is None:
            previous_expiry = previous_expiry.replace(tzinfo=timezone.utc)
        was_already_active = bool(
            existing_sub
            and existing_sub.get("active")
            and previous_expiry
            and previous_expiry > now
        )

        # Apply validity with the gateway transaction as the idempotency key.
        # Plan Group purchases are fulfilled in their own subscription collection,
        # so they cannot extend the clone-wide subscription or another group.
        if group_id:
            subscription_result = await fulfill_plan_group_subscription(
                seller_id, tx["payer_user_id"], f"gateway:{tx['transaction_id']}",
                group_id, plan["name"], plan["duration_minutes"], payment_amount,
                plan.get("duration_text"), target_chat_ids=target_chat_ids,
            )
        else:
            subscription_result = await fulfill_subscription_payment(
                seller_id,
                tx["payer_user_id"],
                f"gateway:{tx['transaction_id']}",
                plan["name"],
                plan["duration_minutes"],
                payment_amount,
                plan.get("duration_text"),
            )
        expiry = subscription_result.get("expiry_date")
        from database.seller_data import record_payment_subscription_snapshot
        await record_payment_subscription_snapshot(
            seller_id, tx["transaction_id"],
            (subscription_result.get("subscription") or {}).get("start_date") or datetime.now(timezone.utc),
            expiry,
        )

        invoice = await create_invoice(seller_id, tx["payer_user_id"], payment, "Seller")
        await audit("child_gateway_payment_paid", tx["payer_user_id"], seller_id, {"transaction_id": tx["transaction_id"], "gateway": tx["gateway"], "invoice_no": invoice.get("invoice_no"), "stars_amount": stars_amount})
        await mark_transaction_fulfilled(
            tx["transaction_id"],
            {"expiry_date": expiry, "invoice_no": invoice.get("invoice_no")},
        )

        # Fulfillment is already safely recorded. Invite delivery is best effort
        # and can be retried separately without charging or extending again.
        if await claim_transaction_notification(tx["transaction_id"], "subscriber_access"):
            try:
                from services.bot_manager import bot_manager
                delivery = await bot_manager.deliver_subscription_access(
                    seller_id,
                    tx["payer_user_id"],
                    success_details={
                        "plan_name": plan.get("name", "Subscription"),
                        "amount": payment_amount,
                        "stars_amount": stars_amount,
                        "gateway": tx.get("gateway", ""),
                        "transaction_id": tx.get("transaction_id", ""),
                        "payment_date": tx.get("paid_at") or tx.get("updated_at") or tx.get("created_at"),
                        "expiry_date": expiry,
                        "duration": plan.get("duration_text") or f"{plan.get('duration_minutes', 0)} minutes",
                        "was_already_active": was_already_active,
                        "previous_expiry": previous_expiry,
                        "group_id": group_id,
                        "target_chat_ids": target_chat_ids,
                        "group_id": group_id,
                    },
                    bot_id=int((tx.get("metadata") or {}).get("bot_id") or 0),
                )
                if delivery.get("error") or (
                    not delivery.get("receipt_sent")
                    and int(delivery.get("sent", 0) or 0) == 0
                    and int(delivery.get("already_member", 0) or 0) == 0
                ):
                    raise GatewayError(
                        delivery.get("error")
                        or "No invite link was delivered and the user is not a member"
                    )
                await complete_transaction_notification(tx["transaction_id"], "subscriber_access", delivery)
                await audit(
                    "child_gateway_access_delivery",
                    tx["payer_user_id"],
                    seller_id,
                    {"transaction_id": tx["transaction_id"], **delivery},
                )
            except Exception as exc:
                await fail_transaction_notification(tx["transaction_id"], "subscriber_access", str(exc))
                await audit(
                    "child_gateway_access_delivery_failed",
                    tx["payer_user_id"],
                    seller_id,
                    {"transaction_id": tx["transaction_id"], "error": str(exc)[:500]},
                )

        # Notify the seller/admins inside the same clone bot. This is kept
        # separate from invite delivery, so the seller is notified even when
        # the subscriber has already joined every connected chat.
        if await claim_transaction_notification(tx["transaction_id"], "seller_notice"):
            try:
                from services.bot_manager import bot_manager
                notice = await bot_manager.notify_automatic_payment_success(
                    seller_id,
                    tx["payer_user_id"],
                    {
                        "plan_name": plan.get("name", "Subscription"),
                        "amount": payment_amount,
                        "stars_amount": stars_amount,
                        "gateway": tx.get("gateway", ""),
                        "transaction_id": tx.get("gateway_payment_id") or tx.get("transaction_id", ""),
                        "payment_date": tx.get("paid_at") or tx.get("updated_at") or tx.get("created_at"),
                        "expiry_date": expiry,
                        "duration": plan.get("duration_text") or f"{plan.get('duration_minutes', 0)} minutes",
                        "invoice_no": invoice.get("invoice_no"),
                    },
                )
                await complete_transaction_notification(tx["transaction_id"], "seller_notice", notice)
                await audit(
                    "child_gateway_seller_notification",
                    tx["payer_user_id"],
                    seller_id,
                    {"transaction_id": tx["transaction_id"], **notice},
                )
            except Exception as exc:
                await fail_transaction_notification(tx["transaction_id"], "seller_notice", str(exc))
                await audit(
                    "child_gateway_seller_notification_failed",
                    tx["payer_user_id"],
                    seller_id,
                    {"transaction_id": tx["transaction_id"], "error": str(exc)[:500]},
                )
        return
    raise GatewayError("Unsupported transaction purpose")
