import asyncio
import html
import hashlib
import hmac
import json
import os
import platform
import sys
import time
from threading import Thread

from flask import Flask, jsonify, make_response, request

app = Flask(__name__)
_runtime_loop = None
_main_bot = None
_started_monotonic = time.monotonic()
_started_at_unix = time.time()

SERVICE_VERSION = os.getenv("APP_VERSION", "2.2-runtime-stability")


def configure_runtime(loop, main_bot):
    global _runtime_loop, _main_bot
    _runtime_loop = loop
    _main_bot = main_bot


def _run(coro, timeout=45):
    if _runtime_loop is None:
        raise RuntimeError("Bot runtime is not ready")
    return asyncio.run_coroutine_threadsafe(
        coro,
        _runtime_loop,
    ).result(timeout=timeout)


def _memory_mb():
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return round(usage / (1024 * 1024), 2)
        return round(usage / 1024, 2)
    except Exception:
        return None


async def _runtime_health():
    from database.mongo import (
        ensure_database,
        get_database_health,
        ping_database,
    )
    from scheduler import scheduler_health
    from database.health_monitoring import record_health_snapshot
    from services.bot_manager import bot_manager

    mongo_ok = await ping_database(timeout=4, log_failure=False)

    if not mongo_ok:
        try:
            await ensure_database(max_attempts=2, ping_timeout=4)
            mongo_ok = await ping_database(
                timeout=4,
                log_failure=False,
            )
        except Exception:
            mongo_ok = False

    database = get_database_health()
    database["status"] = "connected" if mongo_ok else "disconnected"

    # ZIP 28 exposes ``runtime_health()``. Older patch builds used
    # ``get_runtime_status()``, so support both names without changing the
    # clone-bot manager API or breaking existing installations.
    clone_status_method = (
        getattr(bot_manager, "runtime_health", None)
        or getattr(bot_manager, "get_runtime_status", None)
    )

    if callable(clone_status_method):
        clone_bots = clone_status_method()
        if asyncio.iscoroutine(clone_bots):
            clone_bots = await clone_bots
    else:
        running = getattr(bot_manager, "_running", {})
        clone_bots = {
            "active": len(running),
            "running": len(running),
            "offline": 0,
            "unhealthy": 0,
            "recovery_attempts_total": 0,
        }

    scheduler = scheduler_health()

    raw_healthy = bool(
        mongo_ok
        and scheduler.get("running")
        and _runtime_loop is not None
    )
    monitor = await record_health_snapshot(
        source="http_health",
        raw_healthy=raw_healthy,
        details={
            "database_ok": bool(mongo_ok),
            "scheduler_running": bool(scheduler.get("running")),
            "runtime_ready": _runtime_loop is not None,
            "clone_offline": int(clone_bots.get("offline", 0) or 0),
            "clone_unhealthy": int(clone_bots.get("unhealthy", 0) or 0),
        },
    )

    return {
        "status": monitor["status"],
        "service": "Telegram Subscription SaaS Bot",
        "version": SERVICE_VERSION,
        "runtime_ready": _runtime_loop is not None,
        "uptime_seconds": int(time.monotonic() - _started_monotonic),
        "started_at_unix": int(_started_at_unix),
        "health_monitor": monitor,
        "database": database,
        "scheduler": scheduler,
        "clone_bots": clone_bots,
        "system": {
            "memory_mb": _memory_mb(),
            "python": platform.python_version(),
            "platform": platform.system(),
        },
    }


@app.route("/")
def home():
    return {
        "status": "online",
        "service": "Telegram Subscription SaaS Bot",
        "version": SERVICE_VERSION,
    }


@app.route("/health")
def health():
    if _runtime_loop is None:
        payload = {
            "status": "starting",
            "service": "Telegram Subscription SaaS Bot",
            "version": SERVICE_VERSION,
            "runtime_ready": False,
            "uptime_seconds": int(
                time.monotonic() - _started_monotonic
            ),
        }
        return jsonify(payload), 503

    try:
        payload = _run(_runtime_health(), timeout=15)
        # A transient failure is reported as "degraded" but still returns 200.
        # External monitors should mark the service down only after the configured
        # consecutive-failure threshold changes the state to "unhealthy".
        status_code = 503 if payload.get("status") == "unhealthy" else 200
        return jsonify(payload), status_code
    except Exception as exc:
        return jsonify(
            {
                "status": "unhealthy",
                "service": "Telegram Subscription SaaS Bot",
                "version": SERVICE_VERSION,
                "runtime_ready": True,
                "error": type(exc).__name__,
                "uptime_seconds": int(
                    time.monotonic() - _started_monotonic
                ),
            }
        ), 503


@app.route("/payment/return/<transaction_id>", methods=["GET", "POST"])
def payment_return(transaction_id):
    from database.payment_gateways import get_gateway_transaction

    tx = _run(get_gateway_transaction(transaction_id))
    verified = False
    message = "Payment status is being verified"
    if tx and tx.get("gateway") == "cashfree":
        try:
            from services.payment_gateways import verify_and_fulfill_cashfree_return

            verified, result = _run(verify_and_fulfill_cashfree_return(transaction_id), timeout=60)
            message = (
                "Payment verified. Your subscription and private invite link have been sent in Telegram."
                if verified
                else "Payment is still being verified. Please return to Telegram; automatic recovery will continue."
            )
        except Exception:
            message = "Payment is being verified. Please return to Telegram; automatic recovery will continue."
    elif tx and tx.get("gateway") == "payu":
        # Without webhook dashboard access, verify the Payment Link server-to-server
        # when PayU redirects the customer back to this return page.
        try:
            from services.payment_gateways import verify_and_fulfill_payu_status
            verified, result = _run(verify_and_fulfill_payu_status(transaction_id), timeout=60)
            message = (
                "Payment verified. Your subscription and private invite link have been sent in Telegram."
                if verified else
                "Payment is not confirmed yet. Keep this page open briefly; it will check again automatically."
            )
        except Exception:
            message = "Payment status could not be confirmed yet. Please return to Telegram and try Check Payment again."

    title = "Payment verified" if verified else "Payment status is being verified"
    return (
        "<html><body style='font-family:sans-serif;text-align:center;padding:40px'>"
        f"<h2>{title}</h2>"
        f"<p>Transaction: {html.escape(str(transaction_id))}</p>"
        f"<p id='payment-status'>{message}</p>"
        + (f"<script>let n=0;const poll=async()=>{{if(n++>=24)return;try{{const r=await fetch('/payment/payu/check/{html.escape(str(transaction_id))}');const d=await r.json();if(d.verified){{document.getElementById('payment-status').textContent='Payment verified. Please return to Telegram for your subscription link.';return;}}}}catch(e){{}}setTimeout(poll,5000);}};setTimeout(poll,3000);</script>" if tx and tx.get("gateway") == "payu" and not verified else "")
        + "</body></html>"
    )




@app.route("/webhooks/gram/<scope>/<int:owner_id>", methods=["POST"])
def gram_webhook(scope, owner_id):
    """Authenticate Gram events, then verify the order server-to-server before fulfillment."""
    if scope not in {"owner", "seller"}:
        return "invalid scope", 404
    raw_body = request.get_data(cache=True)
    timestamp = request.headers.get("X-Gram-Timestamp", "")
    signature = request.headers.get("X-Gram-Signature", "")
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        return "invalid timestamp", 401
    if abs(time.time() - ts) > 300:
        return "stale webhook", 401
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return "invalid json", 400
    try:
        from database.payment_gateways import get_gateway_config, get_transaction_by_gateway_order
        cfg = _run(get_gateway_config(scope, owner_id, decrypt=True))
        gram = (cfg.get("gateways") or {}).get("gram") or {}
        secret = str(gram.get("webhook_secret") or "").strip()
        if not secret:
            return "webhook secret not configured", 401
        expected = "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return "bad signature", 401
        event = str(payload.get("event") or request.headers.get("X-Gram-Event") or "")
        order_id = str(payload.get("order_id") or "").strip()
        from database.payment_gateways import mark_valid_webhook_received, update_gateway_transaction
        _run(mark_valid_webhook_received(scope, owner_id, "gram"))
        if event == "test":
            return "ok", 200
        if event == "payment.expired":
            # The QR countdown worker owns expiry UI and performs the one-time
            # final API fallback exactly at the local QR deadline.
            return "ok", 200
        if event != "payment.success" or not order_id:
            return "ignored", 200
        tx = _run(get_transaction_by_gateway_order("gram", order_id))
        if not tx or tx.get("scope") != scope or int(tx.get("owner_id") or 0) != int(owner_id):
            return "unknown order", 404
        expected_amount = tx.get("gram_amount") or tx.get("amount")
        try:
            if abs(float(payload.get("amount") or 0) - float(expected_amount or 0)) > 0.01:
                return "amount mismatch", 400
        except (TypeError, ValueError):
            return "amount mismatch", 400
        from services.payment_gateways import verify_and_fulfill_gram_status
        _run(verify_and_fulfill_gram_status(tx["transaction_id"]), timeout=60)
        return "ok", 200
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("Gram webhook processing failed (%s)", type(exc).__name__)
        return "temporary error", 500


@app.route("/webhooks/instent/<scope>/<int:owner_id>", methods=["POST"])
def instent_webhook(scope, owner_id):
    """Accept final Instent payin notifications, then independently verify status."""
    if scope not in {"owner", "seller"}:
        return "invalid scope", 404
    try:
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return "invalid payload", 400
        order_id = str(payload.get("order_id") or "").strip()
        if not order_id:
            return "missing order_id", 400
        from database.payment_gateways import get_transaction_by_gateway_order
        tx = _run(get_transaction_by_gateway_order("instent", order_id))
        if not tx or tx.get("scope") != scope or int(tx.get("owner_id") or 0) != int(owner_id):
            return "unknown order", 404
        # Callback fields are not trusted for fulfillment. The API status endpoint
        # must confirm order ID, exact amount and SUCCESS before subscription delivery.
        from services.payment_gateways import verify_and_fulfill_instent_status
        _run(verify_and_fulfill_instent_status(str(tx["transaction_id"])), timeout=60)
        return "ok", 200
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("Instent webhook processing failed (%s)", type(exc).__name__)
        return "temporary error", 500


@app.route("/payment/payu/check/<transaction_id>", methods=["GET"])
def payu_payment_check(transaction_id):
    try:
        from services.payment_gateways import verify_and_fulfill_payu_status
        verified, result = _run(verify_and_fulfill_payu_status(transaction_id), timeout=60)
        return jsonify({"verified": bool(verified), "message": str(result)}), 200
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("PayU status polling failed")
        return jsonify({"verified": False, "message": "Payment is still being checked"}), 200


@app.route("/checkout/cashfree/<transaction_id>")
def cashfree_checkout(transaction_id):
    from database.payment_gateways import get_gateway_transaction

    tx = _run(get_gateway_transaction(transaction_id))
    if (
        not tx
        or tx.get("gateway") != "cashfree"
        or not tx.get("payment_session_id")
        or tx.get("status") in {"failed", "fulfilled"}
    ):
        return "Invalid or expired Cashfree payment session", 404

    mode = (
        "sandbox"
        if tx.get("gateway_mode", "test") == "test"
        else "production"
    )
    session_id = json.dumps(str(tx["payment_session_id"]))
    safe_transaction_id = html.escape(str(transaction_id))

    page = f"""
<!doctype html>
<html>
<head>
<meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>Cashfree Secure Checkout</title>
<script src='https://sdk.cashfree.com/js/v3/cashfree.js'></script>
</head>
<body style='font-family:sans-serif;text-align:center;padding:30px'>
<h2>Cashfree Secure Checkout</h2>
<p>Transaction: {safe_transaction_id}</p>
<button id='pay' style='padding:14px 24px;font-size:18px'>Pay Now</button>
<p id='error' style='color:#b00020'></p>
<script>
const cashfree = Cashfree({{mode: {json.dumps(mode)}}});
const button = document.getElementById('pay');
button.onclick = async () => {{
  button.disabled = true;
  document.getElementById('error').textContent = '';
  try {{
    await cashfree.checkout({{
      paymentSessionId: {session_id},
      redirectTarget: '_self'
    }});
  }} catch (error) {{
    document.getElementById('error').textContent =
      'Unable to open checkout. Please return to Telegram and try again.';
    button.disabled = false;
  }}
}};
</script>
</body>
</html>
"""
    response = make_response(page, 200)
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.route("/checkout/paytm/<transaction_id>")
def paytm_checkout(transaction_id):
    from database.payment_gateways import get_gateway_transaction

    tx = _run(get_gateway_transaction(transaction_id))
    if not tx or not tx.get("txn_token"):
        return "Invalid or expired payment session", 404

    host = tx.get(
        "paytm_host",
        "https://securestage.paytmpayments.com",
    )
    mid = tx.get("paytm_mid", "")
    token = tx["txn_token"]
    amount = f"{float(tx.get('amount', 0)):.2f}"
    action = (
        f"{host}/theia/api/v1/showPaymentPage"
        f"?mid={mid}&orderId={transaction_id}"
    )

    return f"""
<!doctype html><html><body onload='document.forms[0].submit()'>
<form method='post' action='{action}'>
<input type='hidden' name='mid' value='{mid}'><input type='hidden' name='orderId' value='{transaction_id}'>
<input type='hidden' name='txnToken' value='{token}'><input type='hidden' name='amount' value='{amount}'>
</form><p>Opening Paytm secure checkout...</p></body></html>"""


async def _notify_success(transaction_id):
    from database.payment_gateways import get_gateway_transaction

    tx = await get_gateway_transaction(transaction_id)
    if not tx or tx.get("status") != "fulfilled":
        return

    if tx.get("purpose") == "seller_plan":
        # Seller-plan notifications are sent inside fulfill_transaction() in a
        # strict order with atomic one-time claims. Keeping this notifier silent
        # prevents webhook/return callbacks from repeating those messages.
        return

    if tx.get("purpose") == "child_subscription":
        # services.payment_gateways.fulfill_transaction() already activates the
        # subscription and calls deliver_subscription_access(), which sends the
        # single success message and fresh invite link(s). Sending from this
        # return/webhook notifier as well creates duplicate links.
        return


@app.route(
    "/webhooks/<gateway>/<scope>/<int:owner_id>",
    methods=["POST"],
)
def gateway_webhook(gateway, scope, owner_id):
    from services.payment_gateways import verify_and_process_webhook

    if gateway not in {"razorpay", "cashfree", "phonepe", "paytm"}:
        return jsonify({"ok": False, "error": "Unsupported gateway"}), 404
    if scope not in {"owner", "seller"}:
        return jsonify({"ok": False, "error": "Invalid payment scope"}), 404

    raw = request.get_data(cache=True)
    if len(raw) > 1_000_000:
        return jsonify({"ok": False, "error": "Webhook body too large"}), 413

    if request.is_json:
        payload = request.get_json(silent=True) or {}
    else:
        payload = request.form.to_dict(flat=True)

    try:
        ok, message = _run(
            verify_and_process_webhook(
                gateway,
                scope,
                owner_id,
                {
                    key.lower(): value
                    for key, value in request.headers.items()
                },
                raw,
                payload,
            )
        )

        txid = payload.get("ORDERID") or payload.get("orderId")

        if not txid and gateway == "razorpay":
            razorpay_payload = payload.get("payload") or {}
            payment = (
                (razorpay_payload.get("payment") or {})
                .get("entity")
                or {}
            )
            payment_link = (
                (razorpay_payload.get("payment_link") or {})
                .get("entity")
                or {}
            )
            txid = (
                (payment.get("notes") or {})
                .get("transaction_id")
                or payment_link.get("reference_id")
            )

        if not txid and isinstance(payload.get("data"), dict):
            txid = (
                ((payload.get("data") or {}).get("order") or {})
                .get("order_id")
            )

        if not txid and isinstance(payload.get("payload"), dict):
            body = payload.get("payload") or {}
            txid = (
                body.get("merchantOrderId")
                or (body.get("metaInfo") or {}).get("udf1")
            )

        # Notify only when this webhook performed the first successful
        # fulfillment. Duplicate webhook deliveries return "already processed"
        # or "already processing" and must not send another success message.
        if txid and ok and message == "processed":
            try:
                _run(_notify_success(str(txid)), timeout=30)
            except Exception:
                pass

        return (
            jsonify({"ok": ok, "message": message}),
            200 if ok else 401,
        )
    except Exception as exc:
        return jsonify(
            {"ok": False, "error": str(exc)}
        ), 500


def run():
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
        debug=False,
        use_reloader=False,
    )


def keep_alive():
    Thread(
        target=run,
        daemon=True,
        name="health-server",
    ).start()

async def send_runtime_message(chat_id: int, text: str, **kwargs):
    """Send through the configured main bot from webhook/service code."""
    if _main_bot is None:
        raise RuntimeError("Bot runtime is not ready")
    return await _main_bot.send_message(chat_id=chat_id, text=text, **kwargs)
