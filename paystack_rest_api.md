# Paystack Card Payment REST API — End-User Guide

Direct REST endpoints for taking **card payments through Paystack**. The caller
never names a Frappe doctype: pass the document being paid for — the endpoint
resolves the company's Paystack gateway, creates and submits the Payment
Request, and hands back a **checkout URL** the customer pays on. When the
gateway has a `public_key` this is the site's own Inline JS checkout page;
otherwise it is Paystack's hosted page. Either way it is a card page, rendered
as a QR at the counter or opened on any device. There is no phone number and no
prompt: the payment is confirmed by Paystack's signed webhook.

Implemented in `payments/api.py`. The M-Pesa guide (`mpesa_rest_api.md`) covers
the STK-push loop; this is the card analogue. Both share `create_invoice` and
`create_customer`.

Verified live end to end (2026-12-11, MedWin gateway): checkout initiation →
payment → signed webhook through the public tunnel → server-side verify →
Payment Request `Paid` → Payment Entry booked → replayed webhook a no-op;
forged and unsigned deliveries logged `Rejected`.

Endpoints:

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/method/payments.api.paystack_initiate_payment` | POST | Start a payment — creates the checkout, returns its URL |
| `/api/method/payments.api.paystack_check_payment_status` | POST | Report the payment's current status (read-only) |
| `/api/method/payments.api.resolve_paystack_gateway_account` | GET/POST | Show which Paystack gateway a company resolves to |

Shared with the M-Pesa flow:

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/method/payments.api.create_invoice` | POST | Create + submit an invoice for a company and item (customer optional — defaults to the Walk In customer) |
| `/api/method/payments.api.create_customer` | POST | Create a customer, or return the existing one (idempotent on name) |

### Full test loop in three calls

```bash
# 1. create a payable invoice for an existing company, item and customer
curl -X POST http://localhost:8001/api/method/payments.api.create_invoice \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"company": "ChapChap", "item_code": "ChapChap Service", "customer": "Prestiga-Biz", "amount": 250}'
# → {"message": {"invoice": "ACC-SINV-2026-00004", ..., "status": "Unpaid"}}

# 2. start the Paystack checkout for it
curl -X POST http://localhost:8001/api/method/payments.api.paystack_initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"reference_name": "ACC-SINV-2026-00004"}'
# → {"message": {"success": true, "payment_request": "ACC-PRQ-2026-00047", "checkout_url": "https://<site>/paystack_checkout?token=...", ...}}

# 3. poll until Paid (the customer paying on the checkout page settles it via webhook)
curl -X POST http://localhost:8001/api/method/payments.api.paystack_check_payment_status \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"reference_name": "ACC-SINV-2026-00004"}'
```

---

## Prerequisites

1. **Paystack Settings** already saved for the company (this creates the
   Payment Gateway, its bank Account, and the Mode of Payment). The secret key
   is the one from the Paystack dashboard (`sk_test_…` or `sk_live_…` — the
   prefix selects the environment; there is no separate sandbox URL). Optionally
   set the **Public Key** (`pk_…`): when present, `paystack_initiate_payment`
   returns the site's own Inline JS checkout URL instead of Paystack's hosted
   page; when absent it falls back to the hosted checkout URL.
2. **A webhook configured in the Paystack dashboard.** Paystack posts payment
   results to the site; the exact URL to paste is shown on the settings record
   (`webhook_url`, read-only). Without it the payment can never settle — see
   [Webhook](#webhook-settlement-the-only-settlement-path).
3. **A reference document** exists — the order/invoice being paid for.
   Supported: `Sales Order`, `Sales Invoice`, `POS Invoice`. The endpoint finds
   the doctype automatically from the name. For testing, `create_invoice`
   creates one per call from an existing company, item and customer.
4. **An authenticated user** with permission to create/submit Payment Requests
   (standard Frappe permissions apply — e.g. Accounts role). Not a guest endpoint.

---

## Authentication

Generate an API key/secret for the user (**User → API Access → Generate Keys**),
then send on every call:

```
Authorization: token <api_key>:<api_secret>
Content-Type: application/json
```

---

## 1. Initiate a payment

`POST /api/method/payments.api.paystack_initiate_payment`

Creates (or reuses) the Payment Request for the reference document and returns
the checkout URL. Submitting the request runs ERPNext's
`set_payment_request_url`, which calls the gateway: with a `public_key` set it
hands out the site's own Inline JS checkout page, otherwise it gets a hosted
checkout link from Paystack's `transaction/initialize`.

```bash
curl -X POST http://localhost:8001/api/method/payments.api.paystack_initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"reference_name": "ACC-SINV-2026-00002"}'
```

With an explicit amount and gateway (only needed when a company has several
Paystack gateways):

```bash
curl -X POST http://localhost:8001/api/method/payments.api.paystack_initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{
    "reference_name": "ACC-SINV-2026-00002",
    "amount": 500,
    "gateway": "Paystack-ChapChap"
  }'
```

| Parameter | Required | Notes |
|---|---|---|
| `reference_name` | yes | Name of the document being paid for (Sales Order / Sales Invoice / POS Invoice). Doctype auto-detected. |
| `amount` | no | Defaults to the reference document's **outstanding amount**. An explicit amount is capped at the outstanding — a partially paid document is never billed its full grand total again. Must be > 0. |
| `gateway` | no | Only needed when a company has several Paystack gateways configured — pass the gateway name (the error message lists the options). It must belong to the reference document's company. |

Response:

```json
{
  "message": {
    "success": true,
    "payment_request": "ACC-PRQ-2026-00003",
    "status": "Requested",
    "amount": 500.0,
    "currency": "KES",
    "checkout_url": "https://checkout.paystack.com/mdp3t90fjvgy3ez",
    "gateway": "Paystack-ChapChap",
    "reference": "Sales Invoice ACC-SINV-2026-00002",
    "reused_existing": false
  }
}
```

- `checkout_url` is the page the customer pays on — hand it to the customer,
  render it as a QR, or open it on a kiosk. The POS counter flow
  (`pay_with_paystack`) does exactly this from the POS Invoice screen. It is the
  site's own Inline JS checkout page when the gateway has a `public_key`
  (`https://<site>/paystack_checkout?token=...`), otherwise Paystack's hosted
  page (`https://checkout.paystack.com/...`).
- `status: "Requested"` means the checkout exists and is waiting for the
  customer to pay on the checkout page.
- **Idempotent:** calling again for the same reference + gateway returns the
  existing open/settled Payment Request (`reused_existing: true`) with the same
  checkout URL, instead of stacking a duplicate. A `Paid` request is returned
  as-is; a `Requested` one keeps its link so the customer never loses it.
- If Paystack rejects the request (bad key, config problem), the call fails
  with the exact gateway error message and **no draft Payment Request is left
  behind** — retries start clean.

### ⚠️ Amounts are in the currency's subunit on the wire

KES 100 crosses the wire to Paystack as `10000` (cents). The conversion is
internal (`SUBUNIT_FACTORS`) — callers always pass **major units** (100), and
the webhook verification compares Paystack's subunit figure against the scaled
request. You never deal with subunits.

---

## 2. Check the payment status (read-only)

`POST /api/method/payments.api.paystack_check_payment_status`

Reports what the site has recorded. **This endpoint never settles a payment** —
see the warning below.

```bash
# by reference (finds the latest payment for that document)
curl -X POST http://localhost:8001/api/method/payments.api.paystack_check_payment_status \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"reference_name": "ACC-SINV-2026-00002"}'

# or by the Payment Request name returned by paystack_initiate_payment
curl -X POST http://localhost:8001/api/method/payments.api.paystack_check_payment_status \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"payment_request": "ACC-PRQ-2026-00003"}'
```

| Parameter | Notes |
|---|---|
| `payment_request` | The name returned by `paystack_initiate_payment`. |
| `reference_name` | The document being paid for — alternative lookup. The Payment Request's own name is also accepted. |

Response:

```json
{
  "message": {
    "payment_request": "ACC-PRQ-2026-00003",
    "status": "Requested",
    "amount": 500.0,
    "currency": "KES",
    "gateway": "Paystack-ChapChap",
    "reference_doctype": "Sales Invoice",
    "reference_name": "ACC-SINV-2026-00002",
    "checkout_url": "https://checkout.paystack.com/mdp3t90fjvgy3ez",
    "settled_now": false,
    "paystack_status": null
  }
}
```

`status` lifecycle: `Draft` → `Requested` (checkout live) → `Paid` (webhook
settled it). `Cancelled` if cancelled. `settled_now` is **always `false`** and
`paystack_status` **always `null`** — see below.

### ⚠️ Why there is no "ask Paystack directly" (the M-Pesa `check_payment_status` has no Paystack twin)

M-Pesa's `check_payment_status` (§3a of `mpesa_rest_api.md`) queries Daraja
about a stuck prompt and reconciles it. **Paystack cannot support that.** Both
`/transaction/verify` and the transaction-list endpoint key off **Paystack's own
T-reference** (e.g. `T3878…`), which only arrives in the webhook delivery:

- Looking up by the merchant `ref` we send returns HTTP 400 "Transaction
  reference not found" (verified against the live API, 2026-12-11).
- The list endpoint exposes no `ref` field, so there is nothing to filter on.

There is therefore no safe way to settle a payment from a poll, and this
endpoint deliberately does not try: it reports the recorded status (`Paid` once
the webhook has settled the request, `Requested` until then) and the **signed
webhook is the only settlement path**. If a webhook is lost, the recovery is to
fix the webhook delivery and have Paystack redeliver — not to poll.

---

## 3. Resolve the company's gateway (diagnostic)

`GET/POST /api/method/payments.api.resolve_paystack_gateway_account`

Shows which Paystack gateway a company's reference documents would settle into —
useful to confirm the settings were saved and to find the exact gateway name to
pass as `gateway=`.

```bash
curl "http://localhost:8001/api/method/payments.api.resolve_paystack_gateway_account?company=ChapChap" \
  -H "Authorization: token <api_key>:<api_secret>"
```

| Parameter | Required | Notes |
|---|---|---|
| `company` | yes | The company whose Paystack gateway to resolve. |
| `gateway` | no | Pin a specific gateway name (must exist and belong to the company). |

Response:

```json
{
  "message": {
    "gateway": "Paystack-ChapChap",
    "payment_account": "Paystack-ChapChap - ChapChap",
    "is_default": 1
  }
}
```

Errors name the problem: no settings saved for the company, a gateway with no
Email payment account, or several Paystack gateways (the message lists them —
pass one as `gateway=`).

---

## 4. Shared endpoints — invoice and customer

`create_invoice` and `create_customer` are identical to the M-Pesa flow and are
documented in full in `mpesa_rest_api.md` (§1 and §1b). Quick reference:

```bash
# create + submit an invoice (customer optional — defaults to the Walk In customer)
curl -X POST http://localhost:8001/api/method/payments.api.create_invoice \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"company": "ChapChap", "item_code": "ChapChap Service", "customer": "Prestiga-Biz", "amount": 250}'

# create (or fetch) a customer — idempotent on customer_name
curl -X POST http://localhost:8001/api/method/payments.api.create_customer \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"customer_name": "Jane Wanjiru", "company": "ChapChap"}'
```

The invoice name feeds straight into `paystack_initiate_payment` as
`reference_name`.

---

## Webhook settlement (the only settlement path)

Paystack posts payment results to the site. The receiver is
`payments.payment_gateways.paystack.webhook.paystack_webhook` — guest-callable,
POST-only.

1. **Signature.** Every delivery carries an HMAC-SHA512 signature of the raw body
   keyed with the account's **secret key** (there is no separate webhook hash), in
   the `x-paystack-signature` header or its successor `Paystack-Signature` — both
   are accepted. The receiver loops the configured Paystack settings and matches
   whichever key verifies the body; a forged or mis-signed delivery is logged and
   rejected with a 200 (so Paystack stops retrying).
2. **Resolution.** Paystack assigns its own transaction reference and does not
   echo the `ref` we send, so the webhook's `data.reference` is Paystack's
   reference — not ours. The Integration Request's name travels in the
   initialize `metadata` (`metadata.integration_request`), which Paystack echoes
   back in `data.metadata`; the receiver resolves the request from there
   (falling back to the reference if absent).
3. **Verification.** The verdict comes from Paystack's **verify API**
   (`/transaction/verify/<data.reference>`) — the webhook body alone never moves
   money. The amount, currency, and reference must match what was requested
   (amounts in subunits) before any money is acknowledged.
4. **Settlement.** A verified `charge.success` marks the Payment Request `Paid`
   (a Payment Entry is booked per the standard rules); a terminal failure marks
   the Integration Request failed; anything in-flight leaves the request alone —
   failing a payment that later succeeds is the direction that strands money. A
   redelivered webhook after settlement is a no-op (replay guard).

Every delivery is written to a **Paystack Payment Log** (raw payload, status
`Received` → `Processed` / `Failed` / `Rejected`) tied to the company before
settlement runs.

### Configuring the webhook (Paystack dashboard)

Each **Paystack Settings** record shows the exact URL to paste into the Paystack
dashboard's webhook section (`webhook_url`, read-only, computed in `validate()`):

```
<base_url>/api/method/payments.payment_gateways.paystack.webhook.paystack_webhook
```

`base_url` is an optional settings field — the public base URL Paystack's
webhooks and the buyer's post-payment redirect land on. When empty, the site's
request-derived address is used. For sites behind a proxy or reached internally,
set it to the public address, e.g. `https://pos.example.com`.

The buyer's post-payment redirect (`callback_url` sent to Paystack at
initialize) is `<base_url>/payment-success?doctype=…&docname=…` — a courtesy
"thank you" page; it does **not** settle anything (only the webhook does).

---

## What happens under the hood (for context)

```
paystack_initiate_payment(reference_name, amount?, gateway?)
  → auto-detect reference doctype, read company/customer/currency;
    cap the total at the document's outstanding amount
  → resolve the company's Email-channel Paystack gateway account
  → existing Requested/Paid request → returned as-is (reused_existing: true)
  → else create Payment Request (Inward, channel Email)
      submit → before_submit → set_payment_request_url → get_payment_url
        → Integration Request created (named after the IR itself)
        → public_key set?  (Inline JS checkout)
            payment_url = <base_url>/paystack_checkout?token=<IR name>
            (the page opens Paystack's popup client-side; no initialize call)
          : hosted checkout
            → Paystack /transaction/initialize
                ref = IR name, amount in subunits,
                metadata.integration_request = IR name,
                callback_url = <base_url>/payment-success?...
            → payment_url = data.authorization_url
      gateway failure → draft request deleted, exact error surfaced
Customer pays on the checkout page (site's Inline page or checkout.paystack.com/…)
  → Paystack POSTs the webhook → …webhook.paystack_webhook
      verifies the webhook signature (HMAC-SHA512 with the secret key)
      resolves the IR from data.metadata.integration_request
      verifies via /transaction/verify/<data.reference>
      amount/currency/reference must match (subunits)
      charge.success → Payment Request on_payment_authorized("Completed") → Paid
      POS counter screen closes the order via the process_paystack_payment
        realtime event
paystack_check_payment_status(...)   ← read-only at any time
  → reports the recorded status; never queries Paystack, never settles
```

---

## Notes & caveats

- **Permissions:** the endpoints run as the calling user — they need create +
  submit rights on Payment Requests and read access to the reference document.
- **Currency:** Paystack is configured **KES-only** in this app
  (`supported_currencies = ("KES",)`); a reference in another currency fails with
  the gateway's currency error.
- **Card payments have no phone step.** Unlike M-Pesa there is no `phone_number`
  parameter and no prompt to push — the customer types their card on the checkout
  page (the site's Inline JS page when a `public_key` is set, otherwise Paystack's
  hosted page). The endpoint surface stays two calls: initiate, then poll status.
- **Cancel** a submitted request with
  `POST /api/v2/document/<name>/method/cancel` if the customer abandons it.
- **POS counter flow.** The same checkout, rendered as a QR on the POS screen,
  is available from the POS Invoice's "Pay with Paystack" button — see
  `paystack_design_notes.md` ("POS counter QR flow"). The REST endpoints above
  are the programmatic equivalent.