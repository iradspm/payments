# M-Pesa Payment REST API — End-User Guide

Direct REST endpoints for triggering M-Pesa (STK) payments. The caller never
names a Frappe doctype: pass the document being paid for and the customer's
phone number — the endpoint resolves the company's gateway, creates the
Payment Request, and submits it, which fires the STK push automatically.

Implemented in `payments/api.py`. Verified live on `payments-local` (2026-12-09):
initiate → STK dispatch → status polling → idempotent re-call → validation errors.

Two endpoints:

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/method/payments.api.initiate_payment` | POST | Start a payment — sends the STK prompt |
| `/api/method/payments.api.payment_status` | GET/POST | Poll the payment status |

---

## Prerequisites

1. **Mpesa Settings** already saved for the company (this creates the Payment
   Gateway, its bank Account, the Mode of Payment, and the POS Profile).
   See `mpesa_payment_flow.md` §2.
2. **A reference document** exists — the order/invoice being paid for.
   Supported: `Sales Order`, `Sales Invoice`, `POS Invoice`. The endpoint
   finds the doctype automatically from the name.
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

## 1. Initiate a payment

`POST /api/method/payments.api.initiate_payment`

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
| `gateway` | no | Only needed when a company has several Phone gateways configured — pass the gateway name (the error message lists the options). |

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
  with the exact gateway error message.

### ⚠️ Phone number format

Put the number in **local format**:

- ✅ `"0712345678"` or `"712345678"` → sanitized to `254712345678`
- ❌ `"254712345678"` → would become `254254712345678` (double country code)

The rule (`sanitize_mobile_number`): `"254" + number.lstrip("0")`. Verified:
`0712345678` → `254712345678`.

---

## 2. Poll the payment status

`GET /api/method/payments.api.payment_status?payment_request=ACC-PRQ-2026-00003`

or by reference (finds the latest payment for that document):

`GET /api/method/payments.api.payment_status?reference_name=ACC-SINV-2026-00002`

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
calls back the site (`verify_transaction`), which marks the Payment Request
`Paid` automatically. Poll until `Paid` (or your own timeout).

---

## What happens under the hood (for context)

```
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
  → Daraja POSTs stkCallback → verify_transaction()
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