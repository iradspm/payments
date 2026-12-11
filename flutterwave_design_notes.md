# Flutterwave Card Payments — Design Notes

Status: **implemented** (2026-12-11) on `feat/flutterwave-card-payments` — 10/10 unit tests
green; live-HTTP webhook verification passed on payments-local; real-key sandbox e2e pending
Flutterwave test credentials. See **Implementation status** below for deviations from this plan.
Provider decision: **Flutterwave first** (user, 2026-12-11); Paystack held as the alternative.
POS trigger decision: **option A** — webform/checkout-link first (user, 2026-12-11); the POS
button + QR (option B) is a planned follow-up.
Companion to the shipped M-Pesa work (`mpesa_payment_flow.md`) and `airtel_money_design_notes.md`.

## Implementation status (2026-12-11)

Built independence-first: **all-new files, zero edits to shipped M-Pesa code**. Deviations
from the plan above:

1. **Webhook receiver lives in `payments/payment_gateways/flutterwave/webhook.py`**, not in
   `payments/callback.py` — adding to callback.py would have touched a shipped file; a
   sibling module keeps the connector fully additive. Everything else about the receiver
   follows the callback.py pattern (log-first, commit-immediately, hand to handler).
2. **No POS Profile creation in v1.** `ensure_pos_profile_for_company` hardcodes the
   "{company} M-Pesa" profile name, so it was deliberately not reused; option A delivers
   cards through the checkout-link/webform flow with no POS Profile. The option B POS
   button will bring its own profile handling.
3. **Key discovery — ERPNext does the glue for free.** `PaymentRequest.set_payment_request_url`
   (`payment_request.py:589`) calls the gateway's `get_payment_url(**{amount, currency,
   payer_email, reference_doctype, reference_docname, ...})` on PR save, so a card Payment
   Request gets its checkout URL + Integration Request automatically. No consumer-facing
   API was needed for the basic flow.
4. `create_mode_of_payment` is imported from `mpesa_settings.py` as a generic helper (it
   has no M-Pesa specifics); the `payments/utils` move was not done — out of scope.
5. `check_payment_status` verify-polling extension deferred to the follow-up (webhooks are
   the v1 settlement path).
6. Webhook payload parsing is defensive (`event` or `type` key); the verify API is the
   source of truth, so the exact webhook shape is not load-bearing.

## Goal

Add card payments as a new Mode of Payment alongside M-Pesa, without breaking the
existing M-Pesa pipeline. Stripe is not available in Kenya; Flutterwave is live there
with local card acquiring.

## Provider decision (2026-12-11)

Verified from the providers' own sites on 2026-12-11
(`paystack.com/ke/pricing`, `flutterwave.com/ke/pricing`):

| Provider | Kenya | Local card | Intl card | Mobile money | Settlement | Verdict |
|---|---|---|---|---|---|---|
| Stripe | ❌ unsupported | — | — | — | — | ruled out |
| **Flutterwave** | ✅ primary market, local contacts | 3.2% | 4.8% | 2.9% | T+1, KES default | **chosen** |
| Paystack | ✅ (secondary market) | 2.9% | 3.8% | 1.5% | T+2, KES or USD | alternative — revisit if USD billing becomes a priority |
| Paymob | ❌ MENA-only | — | — | — | — | connector already bundled in this app is hardcoded Egypt/MENA — dead end for Kenya |
| DPO / Pesapal / IntaSend | ✅ local KE | unquoted | — | — | — | get quotes only if fees become decisive |

Two consequences of the decision:

- **M-Pesa stays on direct Daraja.** Flutterwave's mobile-money rail (2.9%) is more
  expensive than the shipped direct integration; Flutterwave is added for **cards only**.
- The M-Pesa-vs-card choice is about **card economics, settlement speed, and support**,
  not about which provider also does mobile money.

## Key insight: the decisive difference from M-Pesa is the POS routing gate

The routing chain is provider-agnostic and transfers unchanged:

```
Mode of Payment  (name = brand, e.g. "Flutterwave-<name>")
  └─ type: General  (cards are NOT Phone — there is no Card type)
  └─ Accounts child table -> ledger Account (per company)
       └─ Payment Gateway Account row  (matched by payment_account)
            └─ parent = Payment Gateway  ("Flutterwave-<name>")
                 ├─ gateway_settings = "Flutterwave Settings"
                 └─ gateway_controller -> connector doc
```

But the POS entry point is **not** provider-agnostic:

- `POSInvoice.create_payment_request()` (`pos_invoice.py:843`) only processes payments
  with `type == "Phone"`; `check_phone_payments` (`pos_invoice.py:404`) likewise.
- `PaymentRequest.request_phone_payment()` (`payment_request.py:523`) requires
  `contact_mobile` and passes `phone_number` into the controller.
- Mode of Payment `type` options are Cash / Bank / General / Phone
  (`mode_of_payment.py:26`) — cards must be `type: General`.

Consequence: a card mode added via the M-Pesa pattern would be **silently skipped** by
POS `create_payment_request`. M-Pesa works because STK is push-based (customer needs no
UI beyond their PIN); a card is pull-based (the customer must open a hosted checkout
page). This is the one piece of the design that does not transfer — see **POS trigger**
below.

## What transfers cleanly from M-Pesa

- Settings doctype + `on_update` auto-creation chain (company-required guard, hook with
  explicit company, mode of payment, POS Profile, `on_trash` cleanup) — mirror
  `MpesaSettings`.
- Integration Request as the transaction record; the `payments/callback.py` receiver
  pattern (log-first, commit-immediately, then hand to handler); idempotent
  `on_payment_authorized("Completed")` settlement.
- The `check_payment_status` polling endpoint (`api.py:469`, built for Daraja STK Query)
  as the template for stuck-payment recovery.
- `payment_success` / `payment_cancel` redirect template pages.

## Proposed shape

### New doctype: `Flutterwave Settings`

Mirror `MpesaSettings`:

- `company` (Link, required — `validate()` guard for the same reason as M-Pesa: ERPNext
  registers a global company default, so the field is pre-filled and `reqd` alone never
  fires).
- `payment_gateway_name` (Data).
- `secret_key` (Password) — API secret key (`sk_live_…` / `sk_test_…`).
- `webhook_secret_hash` (Password) — verifies the webhook `Signature` header.
- `sandbox` (Check) — test-mode flag; test and live keys separated by it.
- `supported_currencies = ("KES",)` + `validate_transaction_currency()` mirror.
- `on_update`:
  - `create_payment_gateway("Flutterwave-" + name, settings="Flutterwave Settings", controller=name)`
  - `call_hook_method("payment_gateway_enabled", gateway="Flutterwave-" + name,
    payment_channel="Email", company=company)` — **company must be passed explicitly**
    (known pitfall: the hook falls back to Global Defaults otherwise). `"Email"` follows
    the Stripe precedent — Payment Gateway Account channels are Email / Phone / Other,
    and a card checkout is URL/email-driven, not phone-driven.
  - `create_mode_of_payment("Flutterwave-" + name, payment_type="General", company=company)`
  - `ensure_pos_profile_for_company(company, "Flutterwave-" + name)`
  - `on_trash`: same derived-row cleanup as `MpesaSettings.on_trash`.
- Note: `create_mode_of_payment` / `ensure_pos_profile_for_company` currently live in
  `mpesa_settings.py` (lines 622, 715) — candidate for moving to `payments/utils` during
  scaffolding (same open question flagged in the Airtel notes).

### Checkout flow (pull-based, hosted)

1. Initiation → connector creates the payment: `POST https://api.flutterwave.com/v3/payments`
   (Bearer secret key; `tx_ref` = Payment Request reference, `amount` in KES major units,
   `currency`, `redirect_url` → the app's payment-success/cancel pages, `customer`
   email/name, `customizations` title/description) → the response carries the hosted
   checkout URL. **Verify the exact response field (`data.link` vs
   `meta.authorization.link`) and payload shape against current Flutterwave docs — the
   docs site returned 404 to automated fetches on 2026-12-11.**
2. Customer completes payment on Flutterwave's hosted page; 3DS is handled by them.
   **No card data touches the server** — PCI scope stays minimal.
3. `redirect_url` brings the customer back to the app (`payment_success` /
   `payment_cancel` template pages exist). The redirect is for the customer's eyes only —
   settlement never trusts it.

### Settlement — webhook, not STK callback

- New receiver in `payments/callback.py` (per the callback.py receivers pattern):
  `flutterwave_webhook`, `allow_guest` POST.
- Authentication: Flutterwave signs webhooks — `Signature` header = HMAC-SHA256 of the
  **raw request body** with the webhook secret hash. Verify against the raw body
  (`frappe.request.data`, not re-serialized JSON) with `hmac.compare_digest`. This is
  stronger than M-Pesa's URL token (Daraja callbacks are unsigned) — the token mechanism
  does not transfer; the HMAC does the job.
- The webhook body alone never moves money: after signature verification, re-verify
  server-side via `GET /v3/transactions/{id}/verify` (Bearer key) and require
  status `successful` + amount + currency + `tx_ref` match before settling — the same
  discipline as M-Pesa's ResultCode/amount checks in `verify_transaction`.
- Log every webhook to a new `Flutterwave Payment Log` doctype mirroring
  `Mpesa Callback Log` (company, settings, transaction id, Integration Request, Payment
  Request, raw payload, status Received → Processed / Failed / Rejected, commit
  immediately). Do **not** generalise the M-Pesa log in this change — touching shipped
  settlement code is out of scope; note generalisation as future work.
- Idempotency / replay: processed `tx_ref` guard + the existing once-only
  `on_payment_authorized("Completed")` when `total_paid >= grand_total`.
- Clear `frappe.local.message_log` before returning (known leak pitfall); guest errors
  stay generic.

### Stuck payments — verify polling

- Webhooks can be missed. Extend the `check_payment_status` pattern (`api.py:469`) with
  a Flutterwave branch that polls `GET /v3/transactions/{id}/verify`.
- The terminal-state discipline from the STK Query work applies verbatim: only a known
  terminal failure state justifies releasing the Payment Request; any other non-terminal
  state leaves it alone (the 4999 lesson — failing a payment that later succeeds is the
  direction that strands money).

### POS trigger — decided: option A (2026-12-11)

- **A. Webform / checkout-link first (selected for v1):** use the existing payment
  webform override path; the checkout link/QR is generated outside the POS Invoice; the
  webhook settles; the invoice is marked paid through the Payment Request like M-Pesa.
  No ERPNext-side change at all.
- **B. POS button + QR (planned follow-up):** mirror the M-Pesa custom POS field pattern
  (`mpesa_custom_fields.py` already injects a hidden `request_for_payment` button and a
  POS Settings field) — add a card-request button calling a new whitelisted method
  (e.g. `request_card_payment`) that creates the Payment Request and returns the checkout
  URL for QR display at the counter. The `type == "Phone"` gate stays untouched because
  the new button calls its own method. More work, better cashier UX.
- **C. Reuse `type == "Phone"` for cards — rejected:** `contact_mobile` would be
  required, `check_phone_payments` semantics are STK-shaped, and it lies about the
  payment type.

Decision: **ship A now; B once the webhook settlement path is proven end to end.**

### Amount splitting

M-Pesa splits by `transaction_limit` (STK cap). A card charge has no such low cap in
practice; **v1 = single charge**. If Flutterwave imposes a per-transaction limit, reuse
`split_request_amount_according_to_transaction_limit`. Open question.

### Refunds

Out of scope for v1 unless requested — Flutterwave exposes a refund API
(`POST /v3/transactions/{id}/refund`, verify against docs). M-Pesa has no refund path
today either; consistency argues for deferring.

## POS behaviour

The POS Profile will list `Mpesa-<name>` and `Flutterwave-<name>` as separate modes; the
cashier picks one. M-Pesa rides the existing Phone routing; cards ride the
checkout-link flow (option A — for v1 the link/QR is generated outside the POS Invoice).
Both settle through `on_payment_authorized` into Payment Entries; the
gateway/account chain routes each to the correct connector.

## Security properties

- Webhook HMAC-SHA256 verified against the raw body before any payload is trusted;
  constant-time comparison.
- Server-side verify + amount/currency match before settlement — the webhook body alone
  never moves money.
- Replay guard (processed tx_refs) + idempotent `on_payment_authorized`.
- Secrets (API key, webhook hash) in Password fields; `sandbox` flag separates test/live.
- No card data stored or handled anywhere — hosted checkout keeps PCI scope minimal.
- Guest endpoints: generic errors; `frappe.local.message_log` cleared; whitelist
  rejections never exposed to callers.
- Redirect URLs constrained to the app's payment-success/cancel pages.

## File map (as built)

- `payments/payment_gateways/flutterwave/constants.py` — API base, verify path, terminal
  failure statuses, event names
- `payments/payment_gateways/flutterwave/connection.py` — `FlutterwaveConnector`
  (create_payment → `POST /payments`, verify_transaction → `GET /v3/transactions/{id}/verify`)
  + `verify_webhook_signature` (matches the `Signature` header against every configured
  settings secret; Password fields need `get_password`, not `db.get_value`) + error helpers
- `payments/payment_gateways/flutterwave/webhook.py` — `flutterwave_webhook` guest POST
  receiver (deviation 1 above)
- `payments/payment_gateways/doctype/flutterwave_settings/` —
  `flutterwave_settings.json` / `.py` (+ module-level `settle_webhook_event`) +
  `test_flutterwave_settings.py` (10 tests)
- `payments/payment_gateways/doctype/flutterwave_payment_log/` — webhook log doctype
  (mirrors `Mpesa Callback Log`)

Not built in v1 (follow-ups): `payments/callback.py` receiver, `api.py` verify polling,
`payments/utils` helper move, option B POS fields module.

## Test plan

- Unit: webhook signature (valid / invalid / tampered body), verify-endpoint mocks
  (match / mismatched amount, currency, status), replay rejection, idempotent
  settlement, `on_update` auto-creation per company, hook called with explicit company.
- Sandbox e2e: `sk_test_` keys + Flutterwave test cards; cards only, no STK.
- payments-local cautions: snapshot/restore around test runs (the M-Pesa test module
  wipes the site's live M-Pesa records); never run bench tests concurrently on one site
  (MariaDB deadlock).

## Open questions

- Exact API shapes: `data.link` confirmed by implementation + tests; the webhook payload
  event key is parsed defensively and the verify API decides settlement, so neither is
  load-bearing. Real-key sandbox e2e still pending — note (verified 2026-12-11 from
  Flutterwave's help center): **there is no separate test-account signup**; test mode is a
  toggle in an existing dashboard account (Settings → API Keys → toggle on the Merchant
  ID), and the webhook secret hash is set under Settings → Webhooks with separate hashes
  possible for test/live.
- Card-present (physical terminal) is out of scope — confirm the counter flow is
  QR/link-to-customer-phone.
- Refunds in v1? (recommended: no)
- Gateway fee accounting: book the 3.2% card fee to an expense account, or ignore as
  M-Pesa does?
- Cash + card split in one call (extends the split cash+M-Pesa design) — v2?
- USD / international billing: revisit Paystack (USD settlement) if it becomes a
  priority.

## What is NOT needed

- No new Mode of Payment `type` — `General` covers cards; the Phone-only POS gate is
  handled by the chosen trigger option, not by an ERPNext core change.
- No change to the M-Pesa pipeline (settlement, callback log, connector) — Flutterwave
  is additive.
- No card data handling anywhere in the app.
- No Paymob reuse — its connector is hardcoded for Egypt/MENA.