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
| `/api/method/payments.api.create_invoice` | POST | Create + submit an invoice for a company and item (customer optional — defaults to the company's Walk In customer) |
| `/api/method/payments.api.create_customer` | POST | Create a customer, or return the existing one (idempotent on name) |
| `/api/method/payments.api.initiate_payment` | POST | Start a payment — sends the STK prompt |
| `/api/method/payments.api.payment_status` | GET/POST | Poll the payment status |
| `/api/method/payments.api.check_payment_status` | POST | Ask Daraja about a stuck prompt and reconcile it — settle, release, or leave alone (§3a) |

### Full test loop in three calls

```bash
# 1. create a payable invoice for an existing company, item and customer
curl -X POST http://localhost:8001/api/method/payments.api.create_invoice \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"company": "ChapChap", "item_code": "ChapChap Service", "customer": "Prestiga-Biz", "amount": 250}'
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
   `create_invoice` (§1) creates one per call from an existing company,
   item and customer.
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
end without desk access. The company and the item being billed must already
exist — the endpoint validates each and returns a specific error naming the
one that is missing. The customer is **optional**: when omitted, the invoice
is billed to the company's **Walk In customer** (see §1a), so a walk-in sale
with no known customer is a one-call flow.

```bash
curl -X POST http://localhost:8001/api/method/payments.api.create_invoice \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"company": "ChapChap", "item_code": "ChapChap Service", "customer": "Prestiga-Biz", "amount": 250}'
```

Bill a walk-in customer (no `customer` passed):

```bash
curl -X POST http://localhost:8001/api/method/payments.api.create_invoice \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"company": "ChapChap", "item_code": "ChapChap Service", "amount": 250}'
```

| Parameter | Required | Notes |
|---|---|---|
| `company` | yes | Must exist. Its Mpesa Settings must be saved first (see prerequisites). |
| `item_code` | yes | Item to bill; must exist. |
| `customer` | no | Must exist when supplied. Omit to bill the company's Walk In customer (§1a). |
| `amount` | no | Defaults to 100. Must be > 0. |

Response:

```json
{
  "message": {
    "invoice": "ACC-SINV-2026-00004",
    "company": "ChapChap",
    "customer": "Prestiga-Biz",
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

## 1a. Walk In customers (anonymous sales)

A walk-in customer is one you do not know — a retail sale with no named party.
Each company has **exactly one** Walk In customer, named `Walk In - <Company
Abbr>`, created automatically the first time the company's M-Pesa POS Profile
is ensured (i.e. on the first Mpesa Settings save, or via the migrate patch).
It is the POS Profile's default customer, and `create_invoice` falls back to
it when no `customer` is passed.

- **Idempotent per company.** The Walk In customer is anchored by a unique
  `walk_in_company` field on Customer, so repeated calls never stack a second
  one — even if two companies share the same `abbr` (which is not unique).
- The field is hidden and internal; you do not pass it. It exists only so the
  "one per company" guarantee holds at the database level.

If you need to register a **named** customer instead (e.g. a walk-in who later
gives their name, or a business customer), use `create_customer` (§1b) and pass
that customer to `create_invoice`.

---

## 1b. Create a customer

`POST /api/method/payments.api.create_customer`

Creates a customer, or returns the existing one when a customer with that name
already exists. **Idempotent on `customer_name`** (globally unique in ERPNext):
a repeat call returns the existing customer with `created: false` instead of
stacking a duplicate.

```bash
curl -X POST http://localhost:8001/api/method/payments.api.create_customer \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"customer_name": "Jane Wanjiru", "company": "ChapChap"}'
```

| Parameter | Required | Notes |
|---|---|---|
| `customer_name` | yes | The customer's name. Must be unique across the site. |
| `company` | no | Validated only — the customer is **not** stamped with it, so this never interferes with a company's Walk In customer. |

Response:

```json
{
  "message": {
    "customer": "CUST-00042",
    "customer_name": "Jane Wanjiru",
    "company": "ChapChap",
    "created": true
  }
}
```

`created: false` means the customer already existed under that name — the
existing `customer` is returned so you can use it immediately.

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

A company that runs **both** a till and a paybill gateway can select by mode
instead of naming the gateway:

```bash
curl -X POST http://localhost:8001/api/method/payments.api.initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{
    "reference_name": "ACC-SINV-2026-00002",
    "phone_number": "0712345678",
    "payment_mode": "Paybill"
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
| `amount` | no | Defaults to the reference document's **outstanding amount**. An explicit amount is capped at the outstanding — a partially paid document is never billed its full grand total again. Must be > 0. |
| `gateway` | no | Only needed when a company has several Phone gateways configured — pass the gateway name (the error message lists the options). It must belong to the reference document's company. |
| `payment_mode` | no | `Till` or `Paybill` (case-insensitive) — selects the company's M-Pesa gateway saved for that mode, for companies that run both. Passing it together with a contradicting `gateway` is rejected; an unknown mode or a mode the company has no gateway for is a specific error. |
| `cash_amount` | no | Cash portion of a split payment (§2a): booked as a submitted Payment Entry in the Cash mode of payment, and the STK prompt covers only the remainder. Capped at the outstanding. |
| `retry` | no | `true` re-pushes a stuck prompt — see [Retrying failed payments](#retrying-failed-payments). |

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
    "reused_existing": false,
    "cash_amount": 0.0
  }
}
```

- `status: "Requested"` means the STK prompt was sent — the customer now enters
  their M-Pesa PIN on their phone.
- `amount` is the M-Pesa portion (total minus `cash_amount`); `cash_amount`
  echoes the cash half booked in the same call (0 when not splitting).
- **Idempotent:** calling again for the same reference + gateway returns the
  existing open/settled Payment Request (`reused_existing: true`) instead of
  stacking a duplicate or double-pushing. A stuck prompt is the exception —
  pass `retry: true` once the prompt window has passed.
- If Daraja rejects the request (bad number, config problem), the call fails
  with the exact gateway error message and no draft Payment Request — and no
  booked cash entry — is left behind; retries start clean.

### ⚠️ Phone number format

Put the number in **local format**:

- ✅ `"0712345678"` or `"712345678"` → sanitized to `254712345678`
- ❌ `"254712345678"` → would become `254254712345678` (double country code)

The rule (`sanitize_mobile_number`): `"254" + number.lstrip("0")`. Verified:
`0712345678` → `254712345678`.

---

## 2a. Split payment — cash + M-Pesa in one call

A customer who pays part of the bill in cash and the rest on M-Pesa is a
single call: pass `cash_amount` and the endpoint books the cash portion as a
submitted **Payment Entry** in the company's Cash mode of payment, then pushes
the STK prompt for the remainder only.

```bash
# invoice of 1000 - collect 400 cash, push 600 via M-Pesa
curl -X POST http://localhost:8001/api/method/payments.api.initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{
    "reference_name": "ACC-SINV-2026-00002",
    "phone_number": "0712345678",
    "cash_amount": 400
  }'
```

```json
{
  "message": {
    "success": true,
    "payment_request": "ACC-PRQ-2026-00047",
    "status": "Requested",
    "amount": 600.0,
    "currency": "KES",
    "phone_number": "0712345678",
    "gateway": "Mpesa-ChapChap Mpesa",
    "reference": "Sales Invoice ACC-SINV-2026-00002",
    "reused_existing": false,
    "cash_amount": 400.0
  }
}
```

The invoice now owes exactly 600; the customer's M-Pesa PIN entry settles the
remainder and the invoice goes `Paid` like any single-tender payment.

Rules:

- **Capped at the outstanding.** `cash_amount` may not exceed what is owed,
  and the total (`amount` if passed, else the outstanding) is capped the same
  way — the two halves can never over-collect. Cash covering the whole debt is
  rejected with a specific error before anything is created (book the cash
  Payment Entry directly instead).
- **A retry never books the cash twice.** If the M-Pesa half fails and the
  caller retries with the same `cash_amount`, the cash portion is not booked
  again — the re-push collects the remainder the outstanding still shows, and
  the response echoes `cash_amount: 0`.
- **Gateway failure rolls the cash back.** If Daraja rejects the prompt after
  the cash entry was booked, the cash Payment Entry is cancelled and the draft
  request dropped, so the call leaves no trace.
- The cash entry uses the company's default **Cash** account and a Cash mode
  of payment; the company must have both (standard ERPNext setup).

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
| `reference_name` | The document being paid for — alternative lookup. The Payment Request's own name is also accepted. |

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
filled once settled — it is recorded on the Payment Request itself, so it is
returned for every reference type (for POS Invoice references it also lands on
the invoice).

The customer does **not** call anything — after they approve the prompt, Daraja
calls back the site (`payments.callback.mpesa_stk_callback`), which logs the
callback and settles the Payment Request to `Paid` automatically. Poll until
`Paid` (or your own timeout).

---

## 3a. Checking a stuck payment — asking Daraja directly

`payment_status` (§3) only reports what the site knows. If Daraja's callback
never arrived, the request stays `Requested` forever — even when the customer
did pay. `check_payment_status` closes that gap: it asks Daraja about the
pending STK push (**STK Push Query**, `POST /mpesa/stkpushquery/v1/query`) and
reconciles the answer.

POST only — it changes state, and Frappe rolls back non-POST transactions.

```bash
# by reference (finds the latest payment for that document)
curl -X POST http://localhost:8001/api/method/payments.api.check_payment_status \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"reference_name": "ACC-SINV-2026-00002"}'

# or by the Payment Request name returned by initiate_payment
curl -X POST http://localhost:8001/api/method/payments.api.check_payment_status \
  -H "Authorization: token <api_key>:<api_secret>" \
  -H "Content-Type: application/json" \
  -d '{"payment_request": "ACC-PRQ-2026-00003"}'
```

| Parameter | Notes |
|---|---|
| `payment_request` | The name returned by `initiate_payment`. |
| `reference_name` | The document being paid for — alternative lookup. The Payment Request's own name is also accepted. |

Response:

```json
{
  "message": {
    "payment_request": "ACC-PRQ-2026-00003",
    "status": "Paid",
    "amount": 500.0,
    "currency": "KES",
    "gateway": "Mpesa-ChapChap Mpesa",
    "reference_doctype": "Sales Invoice",
    "reference_name": "ACC-SINV-2026-00002",
    "mpesa_receipt_number": null,
    "settled_now": true,
    "daraja_result": "The service request has been processed successfully."
  }
}
```

What the call does:

- **Not `Requested`** → nothing to check: the current status is returned as-is
  (`settled_now: false`) and Daraja is not queried.
- **`Requested`, prompt still within its 120s window** → never reconciled: the
  prompt may still be answerable on the phone, and Daraja's verdict on a live
  prompt cannot be trusted with a release. `daraja_result` says so — poll
  again shortly. (The same rule the `retry` flag applies.)
- **`Requested`, prompt past its window** → the latest push still awaiting a
  callback is found and Daraja is asked its outcome:
  - **Success (`ResultCode 0`)** → the payment settles right here: the pushed
    amount is read back from the stored request payload and the Payment
    Request goes `Paid` — a Payment Entry is booked for consumer Sales Invoice
    references, the same rules as the callback path. `settled_now: true`.
  - **Failure (terminal code: `1032` user cancelled, `1037` timeout, …)** →
    the Integration Request is marked failed and the stuck Payment Request
    released — a plain `initiate_payment` re-call then pushes a fresh prompt
    (see [Retrying failed payments](#retrying-failed-payments)).
  - **Pending (any other non-zero code, e.g. the sandbox's `4999` "still
    under processing")** → Daraja is still working on the transaction: state
    left untouched, so a later poll can still reconcile it. Unknown codes
    count as pending — failing a payment that later succeeds is the direction
    that strands money.
  - **No `ResultCode` at all** (unknown id, query refused) → a Daraja-side
    error: same — state left untouched (`daraja_result` explains), and a
    later poll can still reconcile it.

Caveats:

- Daraja's query response carries **no amount and no receipt number** — only
  the processing verdict. The amount is therefore read from the request's own
  stored payload, and `mpesa_receipt_number` stays `null` for payments settled
  this way (only the callback delivers a receipt). The settled Integration
  Request records `SettledVia: "stkpushquery"` in its output, so the two
  settlement paths stay distinguishable.
- A callback landing while the query is in flight wins: the request is
  re-checked before any mutation, and one no longer `Queued` is left alone.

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
create_invoice(company, item_code, customer?, amount?)
  → validates company and item exist; customer optional
  → no customer → bills the company's Walk In customer (created on demand, idempotent)
  → creates + submits a Sales Invoice for the company
  → returns the invoice name for initiate_payment

initiate_payment(reference_name, phone_number, amount?, cash_amount?, retry?, payment_mode?)
  → auto-detect reference doctype, read company/customer/currency;
    cap the total at the document's outstanding amount
  → payment_mode (Till/Paybill) → the company's M-Pesa gateway saved for
    that mode; an explicit gateway still wins but must not contradict it
  → resolve the company's Phone-channel Payment Gateway Account
  → cash_amount > 0 → book a submitted Payment Entry (Cash mode) first
  → existing Requested request older than 120s + retry → cancel it, then
    create a fresh Payment Request (Inward, channel Phone, email_to = phone)
  → submit → before_submit → request_phone_payment()
      splits amount if over transaction_limit
      generates a callback token (sha256-stored)
  → generate_stk_push() → Daraja /mpesa/stkpush/v1/processrequest
  → Integration Request created (named after CheckoutRequestID)
  → gateway failure → cash entry cancelled, draft request deleted
Customer enters PIN on phone
  → Daraja POSTs stkCallback → payments.callback.mpesa_stk_callback
      logs the callback (Mpesa Callback Log, tied to the company)
      validates the callback token, guards against replay
      ResultCode 0 → Payment Request on_payment_authorized("Completed") → Paid
      writes mpesa_receipt_number, updates the POS screen in realtime
check_payment_status(reference_name? / payment_request?)   ← the callback lost?
  → not Requested → return the current status, Daraja not queried
  → latest Queued Integration Request for the Payment Request
      younger than 120s → "still within its window", no query
  → query_stk_push_status() → Daraja /mpesa/stkpushquery/v1/query
  → reconcile_stk_query_result()
      ResultCode 0 → settle from the stored request_amount (Payment Entry for
                     consumer SIs + on_payment_authorized) → handle_success
                     with the SettledVia: "stkpushquery" marker
      terminal failure code (1032, 1037, …) → handle_failure + release the
                     Payment Request for a fresh push
      pending/unknown code or no ResultCode → state untouched, poll again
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

## Retrying failed payments

A customer who never completes the STK prompt (it expires on the phone after
~60s, or is cancelled on it) leaves the Payment Request stuck in `Requested`.
Two mechanisms recover from that — both consumer-side, no desk rights needed:

**1. Failure-callback release (automatic).** When Daraja reports the failure
back (non-zero ResultCode — cancelled, insufficient balance, expired prompt),
the callback handler cancels the stuck Payment Request, provided nothing was
collected against it (a split request whose other halves succeeded stays
open). The next plain `initiate_payment` call then pushes a fresh prompt — no
flag needed:

```bash
curl -X POST http://localhost:8001/api/method/payments.api.initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" -H "Content-Type: application/json" \
  -d '{"reference_name": "ACC-SINV-2026-00003", "phone_number": "0742665816"}'
```

**2. `retry: true` (when the failure callback never arrives).** If Daraja's
failure callback is lost, the request stays stuck in `Requested` and a plain
re-call would reuse it without pushing. Pass `retry: true` instead: once the
request is older than the prompt window (120s — the ~60s phone expiry plus a
callback-delay buffer), the call cancels it and creates a fresh one with a new
STK push, all in one call:

```bash
curl -X POST http://localhost:8001/api/method/payments.api.initiate_payment \
  -H "Authorization: token <api_key>:<api_secret>" -H "Content-Type: application/json" \
  -d '{
    "reference_name": "ACC-SINV-2026-00003",
    "phone_number": "0742665816",
    "retry": true
  }'
```

**When in doubt, ask Daraja.** If you are not sure whether the callback
arrived, `check_payment_status` (§3a) actively queries Daraja about the stuck
prompt — it settles the request when the customer already paid, releases it
when the prompt died, and leaves it alone while Daraja is still processing.

Guarantees:

- A `Requested` request **younger than 120s is never re-pushed** — the call
  returns it with `reused_existing: true`, so a live prompt is never
  double-pushed while the customer can still answer it.
- `Paid` requests are never touched.
- The cancel runs server-side with the endpoint's own permissions.
- With a `cash_amount` split, the retry re-pushes only the M-Pesa remainder —
  the cash booked by the failed attempt is never booked twice (§2a).
- Re-settling an *already-delivered* callback is deliberately not a retry
  path — Daraja does not re-send callbacks and the settlement replay guard
  ignores any Integration Request not in `Queued`. A payment that failed to
  settle is collected again via a fresh STK push; the failed Integration
  Request stays as the audit trail.
- If Daraja rejected the push *before* any prompt went out (bad number, config
  error), there is nothing to cancel: the draft request and any booked cash
  are cleaned up on gateway failure, so a plain re-call retries cleanly.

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