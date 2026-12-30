# M-Pesa Payment Flow — End to End

Status: documentation for review (2026-12-09). Traced against the working tree
of `apps/payments` (fork of frappe/payments, commit `c17e304`) and the
ERPNext app on the same bench. Verified end-to-end on site `payments-local`.

Updated 2026-12-30 for **paybill collection** (branch `feat/mpesa-paybill-stk`):
mode guards in §2, mode-dependent STK fields in §4, the new §4a paybill flow,
and the callback receiver wiring in §1/§6. Line references were re-anchored
where the update touched them and are historical elsewhere.

---

## 1. Architecture at a glance

```
POS Invoice (payments row, type = "Phone")
   │  create_payment_request()                      [erpnext pos_invoice.py:843]
   ▼
Payment Request (Inward, party = Customer)
   │  on submit: request_phone_payment()            [erpnext payment_request.py:370→524]
   ▼
MpesaSettings (the gateway controller doc)
   │  request_for_payment()                         [mpesa_settings.py:79]
   │  generate_stk_push()                           [mpesa_settings.py:142]
   ▼
MpesaConnector.stk_push()                           [mpesa_connector.py]
   │  POST /mpesa/stkpush/v1/processrequest         (Daraja STK Push)
   ▼
Customer's phone — STK prompt, enters M-Pesa PIN
   │
   ▼  Daraja calls back
payments.callback.mpesa_stk_callback?token=...      [callback.py]
   │  logs the callback (Mpesa Callback Log) → verify_transaction()
   │  token check → Integration Request → Payment Request → Paid
   ▼
POS Invoice marked paid + mpesa_receipt_number written
```

The gateway routing chain that connects a Mode of Payment to the controller:

```
Mode of Payment "Mpesa-<name>"  (type: Phone)
  └─ Accounts child table → ledger Account (per company)
       └─ Payment Gateway Account row (matched by payment_account)
            └─ parent = Payment Gateway "Mpesa-<name>"
                 ├─ gateway_settings = "Mpesa Settings"
                 └─ gateway_controller = <name>  → loads the Mpesa Settings doc
```

---

## 2. Phase 0 — One-time setup (Mpesa Settings save)

Before `on_update` runs, `validate()` enforces the gateway's **payment mode**
configuration, so a half-configured gateway can never reach Daraja:

- **Paybill** mode requires a **Paybill Number** (from the Mpesa Paybill
  directory, §4a) and an **Account Number** (≤ 12 chars — Daraja's
  AccountReference limit, sent as-is).
- **Till** mode requires a **Till Number**.
- A **live** gateway (sandbox unchecked) requires the **Business Shortcode**
  its online passkey belongs to — without it Daraja rejects every push with
  an opaque `Invalid BusinessShortCode`, so the save refuses. A legacy doc
  missing it also gets the missing setting named at push/query time.

`MpesaSettings.on_update` (`mpesa_settings.py:43`) fires on every save. With
the company-scoping fix (PR frappe/payments#319), it does four things, all
scoped to the **selected company**:

1. **Company guard** — `validate()` (`mpesa_settings.py:25`) throws if
   `company` is empty. ERPNext registers a global `company` default that
   Frappe pre-fills on every new doc *before* validation, so `reqd: 1` alone
   never fires; the explicit guard is what enforces it.

2. **Payment Gateway** — `create_payment_gateway("Mpesa-" + name,
   settings="Mpesa Settings", controller=name)` (`payments/utils/utils.py:49`).
   Idempotent: skipped if the gateway already exists.

3. **Payment Gateway Account** — `call_hook_method("payment_gateway_enabled",
   gateway=..., payment_channel="Phone", company=company)`. ERPNext's handler
   (`erpnext/accounts/utils.py` `create_payment_gateway_account`) creates the
   bank Account and the gateway-account child row **under the selected
   company**. Without `company=` it would silently fall back to Global
   Defaults' default company — the bug PR #319 fixes.

4. **Mode of Payment + POS Profile** —
   `create_mode_of_payment("Mpesa-" + name, payment_type="Phone", company=company)`
   (`mpesa_settings.py:393`) and
   `ensure_pos_profile_for_company(company, "Mpesa-" + name)`
   (`mpesa_settings.py:431`), which creates/extends the "<Company> M-Pesa"
   POS Profile from Company defaults. POS Profile failures are caught and
   logged to Error Log so they never block the gateway save.

Result after setup, for company X:

| Record | Name | Company |
|---|---|---|
| Payment Gateway | `Mpesa-<name>` | — |
| Payment Gateway Account | `Mpesa-<name>` row | X |
| Account (ledger) | `Mpesa-<name> - X` | X |
| Mode of Payment | `Mpesa-<name>` (type Phone) | X |
| POS Profile | `X M-Pesa` | X |

---

## 3. Phase 1 — Cashier initiates the sale

1. A **POS Invoice** is created in the POS Profile. Its `payments` table has a
   row for the M-Pesa Mode of Payment; that row's `type` is `Phone`.

2. `POSInvoice.create_payment_request()` (`pos_invoice.py:843`, whitelisted
   POST) loops the payments rows and processes **only** `pay.type == "Phone"`:
   - amount must be > 0
   - `contact_mobile` must be set (the STK prompt goes to this number)

3. `get_new_payment_request(mop)` (`pos_invoice.py:880`):
   - looks up the **Payment Gateway Account** by `mop.account` and takes its
     `parent` as `payment_gateway`, plus the `payment_account`
     (this is the hop that ties the Mode of Payment to the right gateway+company)
   - reuses an existing open Payment Request via `get_existing_payment_request()`
     (`pos_invoice.py:907`) when one exists, otherwise builds a new one
   - the Payment Request is **submitted** (Inward, party_type Customer)

---

## 4. Phase 2 — Payment Request triggers the STK push

4. On submit, `payment_request.py:370`: if the request is `Inward` and has a
   `payment_gateway`, it calls `request_phone_payment()`
   (`payment_request.py:524`).

5. `request_phone_payment()`:
   - resolves the controller: `_get_payment_gateway_controller(self.payment_gateway)`
     → `payments.utils.get_payment_gateway_controller()` (`utils.py:15`) loads
     the **Mpesa Settings** doc via `gateway_settings` + `gateway_controller`
   - builds a `payment_record` (reference doctype/docname = the Payment
     Request, amount, sender = `email_to`, currency, gateway, `phone_number`)
   - `controller.validate_transaction_currency(currency)` — M-Pesa is
     **KES-only** (`supported_currencies = ("KES",)`, `mpesa_settings.py:22`)
   - calls `controller.request_for_payment(**payment_record)`

6. `MpesaSettings.request_for_payment()` (`mpesa_settings.py:79`):
   - `split_request_amount_according_to_transaction_limit()`
     (`mpesa_settings.py:91`) — if the amount exceeds the configured
     `transaction_limit`, it is split into several STK requests (e.g. 480 with
     limit 150 → 150 + 150 + 150 + 30)
   - for each slice:
     - generates a `callback_token` (random hash) and stores only its
       **sha256 hash** (`get_callback_token_hash`, `mpesa_settings.py:254`) on
       the payload — M-Pesa callbacks are unsigned, so the token in the
       callback URL is what authenticates them
     - `generate_stk_push(...)`:
       - callback URL = the settings' **STK Callback Base URL** (the site
         address when unset) +
         `/api/method/payments.callback.mpesa_stk_callback?token=<callback_token>`
       - env = `production` unless the `sandbox` checkbox is set. The
         authenticating **BusinessShortCode is always the merchant's own** —
         the shortcode the online passkey belongs to (the till number stands
         in for it in sandbox), never the third-party paybill
       - mode-dependent destination fields:
         - **Till**: `PartyB` = till number, `AccountReference` = till number,
           `TransactionType` left to the connector (sandbox
           `CustomerPayBillOnline` / live `CustomerBuyGoodsOnline`)
         - **Paybill**: `PartyB` = the selected paybill, `AccountReference` =
           the settings' **Account Number** (sent to Daraja as-is),
           `TransactionType` = `CustomerPayBillOnline`
       - phone sanitized to `254…` (`sanitize_mobile_number`)
       - `MpesaConnector.stk_push(...)` (`mpesa_connector.py`):
         - OAuth: `GET /oauth/v1/generate?grant_type=client_credentials`
           with HTTP Basic (consumer key / secret) → access token
         - `POST /mpesa/stkpush/v1/processrequest` with BusinessShortCode,
           base64(shortcode + passkey + timestamp), Amount, PhoneNumber,
           CallBackURL, PartyB, AccountReference, TransactionType
     - `handle_api_response("CheckoutRequestID", ...)`
       (`mpesa_settings.py:124`) — creates an **Integration Request** named
       after the `CheckoutRequestID` (via `create_request_log`), storing the
       payload incl. the token hash; throws `errorMessage` on API error

---

## 4a. Paybill collection (CustomerPayBillOnline)

A gateway configured for **Paybill** mode collects into a paybill instead of
a till — the customer still answers an STK prompt, but the money lands in a
paybill account:

- **Mpesa Paybill** (`payments/payment_gateways/doctype/mpesa_paybill/`) is a
  pure **directory** of supported paybills — number, name, bank, description.
  It is seeded (idempotently, via `after_migrate`) with the common Kenyan
  bank paybills: Equity 247247, KCB 522522, NCBA 400200, Co-op 880100, Absa
  303030, Family 222111, StanChart 329329, I&M 542542. No gateway-specific
  configuration lives on it.
- **Mpesa Settings** carries the gateway configuration: `payment_mode`
  (Till/Paybill, default Till), `paybill_number` (Link to Mpesa Paybill) and
  `account_number` (mandatory in Paybill mode).
- The paybill is typically a **third party's** (the bank's): the merchant's
  own shortcode authenticates the request (`BusinessShortCode` + its passkey)
  while the paybill travels as `PartyB`. The payment is booked against the
  configured **Account Number** (`AccountReference`, sent as-is) — a number
  the paybill owner recognizes, which is what makes the payment bookable.
- **Money settlement is external**: Safaricom/bank sweeps move the funds; the
  system records them. The account number is the reconciliation key, and each
  push still carries its own `CheckoutRequestID` / `MpesaReceiptNumber` for
  tying callbacks to Payment Requests.
- A company collecting both ways runs **two Mpesa Settings** (one per mode,
  same Daraja credentials), each with its own gateway account and ledger.
- Over REST, `initiate_payment` accepts a `payment_mode` selector
  (Till/Paybill) that resolves to the company's gateway saved for that mode
  — see `mpesa_rest_api.md` §2.

---

## 5. Phase 3 — Customer pays on their phone

7. The customer's handset receives the **STK prompt** and enters their M-Pesa
   PIN. Daraja processes the payment and, on completion, POSTs the result to
   the `CallBackURL` registered in step 6 — the settings' STK Callback Base
   URL + `/api/method/payments.callback.mpesa_stk_callback?token=...`.

---

## 6. Phase 4 — Callback and settlement

8. The receiver (`payments/callback.py`, whitelisted with `allow_guest=True`
   — Daraja is an anonymous caller) writes an **Mpesa Callback Log** row tied
   to the settings' company, then hands the payload to
   `verify_transaction(**kwargs)` (`mpesa_settings.py`, whitelisted with
   `allow_guest=True`). Every callback is acknowledged with 200 once logged —
   a forged or stale retry gets no value from repeated deliveries, and the
   log keeps the evidence:
   - parses `Body.stkCallback`, reads `CheckoutRequestID`, loads the matching
     **Integration Request**
   - `validate_callback_token()` (`mpesa_settings.py:258`) — compares
     sha256(URL `token`) against the stored hash using
     `hmac.compare_digest`; mismatch → `AuthenticationError` (forged callbacks
     rejected; verified 2026-12-09)
   - **replay guard** — if the Integration Request status is not `Queued`
     (already settled), return immediately; a replayed callback changes
     nothing (verified 2026-12-09)
   - **success path** (`ResultCode == 0`):
     - reads `CallbackMetadata.Item` → `Amount` + `MpesaReceiptNumber`
     - `get_completed_integration_requests_info()`
       (`mpesa_settings.py:268`) sums the amounts of already-completed
       Integration Requests for the same Payment Request (handles the
       split-amount case from step 6)
     - `total_paid = amount + completed payments`; once
       `total_paid >= pr.grand_total` →
       `pr.run_method("on_payment_authorized", "Completed")` marks the
       **Payment Request as Paid**
     - writes the comma-joined `mpesa_receipt_number` onto the **Payment
       Request** (custom field added by `get_payments_erpnext_custom_fields`),
       and — for POS references — onto the **POS Invoice** as well (custom
       field added by `mpesa_custom_fields.py`)
     - `integration_request.handle_success(transaction_response)`
   - **failure path** — any other `ResultCode`, or an exception in the success
     path → `integration_request.handle_failure(...)`, error logged
   - finally `frappe.publish_realtime("process_phone_payment", ...)` pushes
     `{amount, success, failure_message}` to the open POS screen for the
     invoice's owner — the cashier's UI updates live

**Net result:** POS Invoice paid, `mpesa_receipt_number` recorded, Payment
Request → Paid, cashier notified in real time.

---

## 7. Security properties (verified on payments-local, 2026-12-09)

| Property | Mechanism | Verified |
|---|---|---|
| Callback authenticity | sha256 token in callback URL vs stored hash, constant-time compare | forged callback → `AuthenticationError`, Integration Request stays `Queued` |
| Callback audit trail | every callback logged to Mpesa Callback Log (company, settings, integration request) before settlement; acknowledged 200 once logged | forged callback logged as `Rejected`, changes nothing |
| Replay protection | settlement only when status is `Queued` | replay after settlement is a no-op |
| Partial payment | per-request amounts summed; settle only at `>= grand_total` | split-amount path covered by tests |
| Company scoping | `company=` passed to the gateway hook (PR #319) | gateway account + Mode of Payment + POS Profile all under the selected company |
| Currency | KES-only enforced before any API call | `validate_transaction_currency` throws otherwise |

---

## 8. Key file map

| File | Role |
|---|---|
| `payments/payment_gateways/doctype/mpesa_settings/mpesa_settings.py` | Settings doctype, controller methods, mode guards, STK generation, callback handler |
| `payments/payment_gateways/doctype/mpesa_settings/mpesa_connector.py` | Daraja HTTP client (OAuth, STK push, STK push query, account balance) |
| `payments/payment_gateways/doctype/mpesa_settings/mpesa_settings.json` | Settings fields incl. required `company`, `payment_mode`, `paybill_number`, `account_number` |
| `payments/payment_gateways/doctype/mpesa_paybill/` | Paybill directory doctype (seeded bank paybills, §4a) |
| `payments/callback.py` | Daraja callback receivers — log to Mpesa Callback Log, then settle |
| `payments/payment_gateways/doctype/mpesa_settings/mpesa_custom_fields.py` | `mpesa_receipt_number` field on POS Invoice |
| `payments/utils/utils.py` | `create_payment_gateway`, `get_payment_gateway_controller`, `mpesa_receipt_number` field on Payment Request, `seed_mpesa_paybills` (after_migrate) |
| `erpnext/.../pos_invoice/pos_invoice.py:843,880,907` | Payment Request creation from POS |
| `erpnext/.../payment_request/payment_request.py:370,524` | Submit → `request_phone_payment` |
| `erpnext/accounts/utils.py` `create_payment_gateway_account` | Hook target that creates the gateway account (company-scoped since PR #319) |

---

## 9. Known gaps / notes for the next provider (Airtel Money)

- Phase 4 is Daraja-specific: the tokenised `stkCallback` model has no direct
  equivalent in Airtel's sync-response + async-notification scheme. This is
  the least reusable part of the pipeline for a second provider.
- Phases 0–3 are provider-agnostic except for the connector class and the
  settings doc — see `airtel_money_design_notes.md`.
- `create_mode_of_payment` still has its own `get_default_company()` fallback
  for callers that pass no company; the M-Pesa `on_update` path always passes
  the company explicitly.
- A customer who never completes the STK prompt used to leave the Payment
  Request stuck in `Requested`; that gap is closed on M-Pesa — a failure
  callback releases the stuck request, a `retry: true` re-push covers the
  case where the callback never lands, and `check_payment_status` actively
  queries Daraja (STK Push Query) to settle or release a stuck prompt without
  a re-push (see `mpesa_rest_api.md` § "Retrying failed payments" and §3a).
  Airtel's async-notification flow will need the same treatment.