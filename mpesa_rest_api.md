# M-Pesa Payment REST API — End-User Guide

Direct REST endpoints for triggering M-Pesa (STK) payments. The caller never
names a Frappe doctype: pass the document being paid for and the customer's
phone number — the endpoint resolves the company's gateway, creates the
Payment Request, and submits it, which fires the STK push automatically.

Implemented in `payments/api.py`. Verified live on `payments-local` (2026-12-09):
create_invoice → initiate → STK dispatch → status polling → idempotent re-call
→ gateway-failure cleanup → validation errors.

Three endpoints:

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/method/payments.api.create_invoice` | POST | Create + submit an invoice for a company (test helper) |
| `/api/method/payments.api.initiate_payment` | POST | Start a payment — sends the STK prompt |
| `/api/method/payments.api.payment_status` | GET/POST | Poll the payment status |

### Full test loop in three calls

```bash
# 1. create a payable invoice for the company (customer/service auto-provisioned)
curl -X POST http://localhost:8001/api/method/payments.api.create_invoice \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"company": "ChapChap", "amount": 250}'
# → {"message": {"invoice": "ACC-SINV-2026-00004", ..., "status": "Unpaid"}}

# 2. push the STK prompt for it
curl -X POST http://localhost:8001/api/method/payments.api.initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"reference_name": "ACC-SINV-2026-00004", "phone_number": "0712345678"}'
# → {"message": {"success": true, "payment_request": "ACC-PRQ-2026-00047", "status": "Requested", ...}}

# 3. poll until Paid (the customer approving the prompt settles it via callback)
curl "http://localhost:8001/api/method/payments.api.payment_status?reference_name=ACC-SINV-2026-00004" \
  -H "Authorization: token <api_key>:<api_secret>"
```

---

## Prerequisites

1. **Mpesa Settings** already saved for the company (this creates the Payment
   Gateway, its bank Account, the Mode of Payment, and the POS Profile).
   See `mpesa_payment_flow.md` §2.
2. **A reference document** exists — the order/invoice being paid for.
   Supported: `Sales Order`, `Sales Invoice`, `POS Invoice`. The endpoint
   finds the doctype automatically from the name. For testing,
   `create_invoice` (§1) provisions one per call.
3. **An authenticated user** with permission to create/submit Payment Requests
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

## 1. Create an invoice for a company

`POST /api/method/payments.api.create_invoice`

Creates and submits a Sales Invoice so the pay loop can be exercised end to
end without desk access. The customer and the billed service are provisioned
on first use, so a bare company name is enough.

```bash
curl -X POST http://localhost:8001/api/method/payments.api.create_invoice \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"company": "ChapChap", "amount": 250}'
```

With an explicit customer (existing or new — created if it does not exist):

```bash
curl -X POST http://localhost:8001/api/method/payments.api.create_invoice \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"company": "ChapChap", "customer": "Prestiga-Biz", "amount": 750}'
```

| Parameter | Required | Notes |
|---|---|---|
| `company` | yes | Must exist. Its Mpesa Settings must be saved first (see prerequisites). |
| `customer` | no | Defaults to `M-Pesa Test Customer`; created if missing. |
| `amount` | no | Defaults to 100. Must be > 0. |

Response:

```json
{
  "message": {
    "invoice": "ACC-SINV-2026-00004",
    "company": "ChapChap",
    "customer": "M-Pesa Test Customer",
    "amount": 250.0,
    "currency": "KES",
    "status": "Unpaid"
  }
}
```

The returned `invoice` name feeds straight into `initiate_payment` as
`reference_name`. The company's default income account is used for the line;
companies without a chart of accounts get a `Sales` income account created
under their Income root.

---

## 2. Initiate a payment

`POST /api/method/payments.api.initiate_payment`

```bash
curl -X POST http://localhost:8001/api/method/payments.api.initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{
    "reference_name": "ACC-SINV-2026-00002",
    "phone_number": "0712345678"
  }'
```

With an explicit amount and gateway (only needed when a company has several
Phone gateways):

```bash
curl -X POST http://localhost:8001/api/method/payments.api.initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{
    "reference_name": "ACC-SINV-2026-00002",
    "phone_number": "0712345678",
    "amount": 500,
    "gateway": "Mpesa-ChapChap Mpesa"
  }'
```

```json
{
  "reference_name": "ACC-SINV-2026-00002",
  "phone_number": "0712345678"
}
```

| Parameter | Required | Notes |
|---|---|---|
| `reference_name` | yes | Name of the document being paid for (Sales Order / Sales Invoice / POS Invoice). Doctype auto-detected. |
| `phone_number` | yes | Customer mobile, **local format** (`07XXXXXXXX` or `7XXXXXXXX`). |
| `amount` | no | Defaults to the reference document's grand total. Must be > 0. |
| `gateway` | no | Only needed when a company has several Phone gateways configured — pass the gateway name (the error message lists the options). It must belong to the reference document's company. |

Response:

```json
{
  "message": {
    "success": true,
    "payment_request": "ACC-PRQ-2026-00003",
    "status": "Requested",
    "amount": 500.0,
    "currency": "KES",
    "phone_number": "0712345678",
    "gateway": "Mpesa-ChapChap Mpesa",
    "reference": "Sales Invoice ACC-SINV-2026-00002",
    "reused_existing": false
  }
}
```

- `status: "Requested"` means the STK prompt was sent — the customer now enters
  their M-Pesa PIN on their phone.
- **Idempotent:** calling again for the same reference + gateway returns the
  existing open/settled Payment Request (`reused_existing: true`) instead of
  stacking a duplicate or double-pushing.
- If Daraja rejects the request (bad number, config problem), the call fails
  with the exact gateway error message and no draft Payment Request is left
  behind — retries start clean.

### ⚠️ Phone number format

Put the number in **local format**:

- ✅ `"0712345678"` or `"712345678"` → sanitized to `254712345678`
- ❌ `"254712345678"` → would become `254254712345678` (double country code)

The rule (`sanitize_mobile_number`): `"254" + number.lstrip("0")`. Verified:
`0712345678` → `254712345678`.

---

## 3. Poll the payment status

`GET /api/method/payments.api.payment_status?payment_request=ACC-PRQ-2026-00003`

```bash
curl "http://localhost:8001/api/method/payments.api.payment_status?payment_request=ACC-PRQ-2026-00003" \
  -H "Authorization: token <api_key>:<api_secret>"
```

or by reference (finds the latest payment for that document):

`GET /api/method/payments.api.payment_status?reference_name=ACC-SINV-2026-00002`

```bash
curl "http://localhost:8001/api/method/payments.api.payment_status?reference_name=ACC-SINV-2026-00002" \
  -H "Authorization: token <api_key>:<api_secret>"
```

| Parameter | Notes |
|---|---|
| `payment_request` | The name returned by `initiate_payment`. |
| `reference_name` | The document being paid for — alternative lookup. |

Response:

```json
{
  "message": {
    "payment_request": "ACC-PRQ-2026-00003",
    "status": "Requested",
    "amount": 500.0,
    "currency": "KES",
    "gateway": "Mpesa-ChapChap Mpesa",
    "reference_doctype": "Sales Invoice",
    "reference_name": "ACC-SINV-2026-00002",
    "mpesa_receipt_number": null
  }
}
```

`status` lifecycle: `Draft` → `Requested` (STK sent) → `Paid` (customer entered
PIN, callback settled). `Cancelled` if cancelled. `mpesa_receipt_number` is
filled once settled (for POS Invoice references it lands on the invoice).

The customer does **not** call anything — after they approve the prompt, Daraja
calls back the site (`payments.callback.mpesa_stk_callback`), which logs the
callback and settles the Payment Request to `Paid` automatically. Poll until
`Paid` (or your own timeout).

---

## 4. Callback URLs (Mpesa Settings)

Daraja posts payment results back to the site. Each **Mpesa Settings** record
pins the public base URL its callbacks live on, under **Callback URLs**:

| Field | Used for |
|---|---|
| `STK Callback Base URL` | STK payment results → `payments.callback.mpesa_stk_callback` |
| `Balance Callback Base URL` | Account balance results → `payments.callback.mpesa_balance_callback` |

When empty, the site's request-derived address is used. For local/dev sites
that Daraja cannot reach, set the base URL to a public tunnel, e.g.:

```
https://<your-tunnel>.ngrok-free.app
```

The receivers (`payments/callback.py`) are guest-callable (Daraja cannot
authenticate), validate a per-request callback token, and write every callback
to an **Mpesa Callback Log** — tied to the company of the Mpesa Settings that
started the request — before handing it to the settlement logic. The log keeps
the raw payload, result code/description, and a status
(`Received` → `Processed` / `Failed` / `Rejected`).

Verified live 2026-12-09 through an ngrok tunnel: a real Daraja sandbox STK
push accepted the tunnel callback URL, and a Daraja-shaped callback delivered
through it authenticated, logged (company `ChapChap`), and settled the Payment
Request to `Paid`.

---

## What happens under the hood (for context)

```
create_invoice(company, customer?, amount?)
  → provisions customer + test service on first use
  → creates + submits a Sales Invoice for the company
  → returns the invoice name for initiate_payment

initiate_payment(reference_name, phone_number)
  → auto-detect reference doctype, read company/customer/currency/grand_total
  → resolve the company's Phone-channel Payment Gateway Account
  → create Payment Request (Inward, channel Phone, email_to = phone)
  → submit → before_submit → request_phone_payment()
      splits amount if over transaction_limit
      generates a callback token (sha256-stored)
  → generate_stk_push() → Daraja /mpesa/stkpush/v1/processrequest
  → Integration Request created (named after CheckoutRequestID)
Customer enters PIN on phone
  → Daraja POSTs stkCallback → payments.callback.mpesa_stk_callback
      logs the callback (Mpesa Callback Log, tied to the company)
      validates the callback token, guards against replay
      ResultCode 0 → Payment Request on_payment_authorized("Completed") → Paid
      writes mpesa_receipt_number, updates the POS screen in realtime
```

Full detail: `mpesa_payment_flow.md`.

---

## Notes & caveats

- **Permissions:** the endpoint runs as the calling user — they need create +
  submit rights on Payment Requests and read access to the reference document.
- **Currency:** M-Pesa is KES-only; a reference in another currency fails with
  the gateway's currency error.
- **Partial/large amounts** above the settings' `transaction_limit` are split
  into multiple STK requests; the Payment Request is only `Paid` once the total
  meets `grand_total`.
- **Cancel** a submitted request with
  `POST /api/v2/document/<name>/method/cancel` if the customer abandons it.

---

## Appendix — the low-level (generic) flow

The endpoints above wrap the generic Frappe flow, which remains available for
advanced use (e.g. gateways other than the company default):

1. `POST /api/resource/Payment Request` with `payment_request_type: "Inward"`,
   `reference_doctype`/`reference_name`, `payment_gateway`, `payment_account`,
   `payment_channel: "Phone"`, `email_to` = phone (local format), `currency`,
   `grand_total`, `company`, `party_type`/`party`.
2. `POST /api/v2/document/Payment Request/<name>/method/submit` — fires the STK
   push. (`frappe.client.submit` also works but is **deprecated** since
   2026-12-03, removal planned v18.)
3. `GET /api/resource/Payment Request/<name>` — poll `status`.

Verified 2026-12-09: `payment_channel: "Phone"` is accepted through the API
despite being `read_only` in the UI, and the STK target is the `email_to` field.