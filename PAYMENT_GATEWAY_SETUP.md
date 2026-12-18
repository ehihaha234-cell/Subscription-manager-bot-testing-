# Payment Gateway Setup

This patch adds automatic payments for both levels:

- **Owner gateways:** sellers buy/upgrade SaaS plans.
- **Seller gateways:** child-bot users buy subscriptions; money goes to that seller's configured merchant account.

Supported gateways:

- Razorpay
- Cashfree Payments
- PhonePe Payment Gateway
- Paytm Payment Gateway
- Manual UPI screenshot fallback

## Required Render environment variables

```env
PUBLIC_BASE_URL=https://YOUR-RENDER-SERVICE.onrender.com
SECRET_KEY=USE-A-LONG-RANDOM-SECRET-AND-NEVER-CHANGE-IT
```

`SECRET_KEY` encrypts stored merchant secrets. Changing it later makes previously saved gateway secrets unreadable.

## Owner setup

Open:

`Owner Dashboard -> Subscription Management -> Payment Setting -> Automatic Payment Gateways`

## Seller setup

Open:

`Seller Dashboard -> Child Bot Payment Gateways`

The same gateway settings are also available inside the child bot:

`/admin -> Payment Settings -> Automatic Gateways`

## Credential formats

```text
Razorpay:
KEY_ID | KEY_SECRET | WEBHOOK_SECRET

Cashfree:
CLIENT_ID | CLIENT_SECRET

PhonePe:
CLIENT_ID | CLIENT_VERSION | CLIENT_SECRET | WEBHOOK_USERNAME | WEBHOOK_PASSWORD

Paytm:
MID | MERCHANT_KEY | WEBSITE_NAME

PayU Payment Links:
CLIENT_ID | CLIENT_SECRET | MERCHANT_ID
```

## PayU Payment Links — no webhook required in this setup

PayU uses OAuth2 Client ID + Client Secret + Merchant ID. Merchant Salt is not used by this Payment Links integration.

This version does not require PayU Dashboard webhook registration. After the customer completes checkout, PayU redirects to the bot's success URL. The bot then polls PayU's Payment Links transactions API server-to-server, checks the transaction status and amount, and only then runs the existing idempotent subscription fulfillment flow. The return page retries status checks for up to two minutes.

Set `PUBLIC_BASE_URL` to the public HTTPS URL of the bot (for example, the Render service URL). Do not append `/webhooks/payu`; no PayU webhook URL needs to be registered.

Important limitation: if the customer closes the PayU checkout before PayU redirects back to the bot, the return-page polling will not run. The payment can be checked again when the customer returns to the bot/payment flow. No webhook-based background notification is available in this no-dashboard-webhook configuration.

Keep each merchant's Test credentials in Test Mode and Live credentials in Live Mode. Each seller uses their own Client ID, Client Secret, and Merchant ID.

## Test first

1. Set each gateway to **Test Mode**.
2. Enable only one gateway.
3. Make one seller-plan test payment.
4. Make one child-bot subscription test payment.
5. Confirm transaction status changes to `fulfilled` in Gateway History.
6. Confirm plan/subscription activates only after a verified webhook.
7. Switch to Live Mode only after merchant KYC and production credentials are approved.
