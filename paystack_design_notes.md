# Paystack Card Payments — Design Notes

Status: **implemented and verified end to end** (2026-12-11). 21/21 unit tests green
(14 settings + 7 POS/REST); initialize, verify, and the POS counter checkout confirmed
against the live Paystack API. The full live loop was then proven on the MedWin gateway:
real checkout → real payment → **signed webhook through the public ngrok tunnel →
server-side verify → Payment Request Paid → Payment Entry booked → replay redelivery
rejected as a no-op**. Forged and unsigned deliveries are logged `Rejected`. See
`paystack_test_run.md` for how to run the suite and `paystack_rest_api.md` for the
consumer endpoints.

Paystack is the **second** card gateway option, added alongside Flutterwave
(`flutterwave_design_notes.md`). It mirrors that connector's shape — same routing chain
and same settlement discipline — so this note only records what is Paystack-specific or
where the two differ. Nothing here imports or modifies shipped code paths.

## Relationship to Flutterwave

- Same routing chain: Mode of Payment → Payment Gateway Account → Payment Gateway
  (`Paystack-<name>`) → gateway_controller.
- Same settlement: webhook → signature verify → server-side re-verify → amount/currency
  match → `on_payment_authorized("Completed")`.
- The differences are all in the Paystack API contract, below.

## Mode of Payment type is `Phone`, not `General`

ERPNext sizes a Payment Request against a POS Invoice from that document's payment rows,
but `get_amount` only counts rows whose `type` is `Phone` — every other type sizes to
zero and the request is rejected with a misleading "Payment Entry is already created".
The row's `type` is copied from the Mode of Payment, so the Paystack MOP is created with
`payment_type="Phone"` (the same lever M-Pesa pulls).

This does **not** pull in the STK prompt or the desk phone flow: `create_payment_request`
(which pushes an STK and requires `contact_mobile`) fires only from the `request_for_payment`
button that M-Pesa injects, and Paystack never injects it. Paystack settles through its own
hosted-checkout QR flow instead.

## Paystack-specific contract

- **Subunit amounts.** Paystack charges in the currency's subunit: KES 100 crosses the
  wire as `10000`. `SUBUNIT_FACTORS` owns the conversion — initialize multiplies, and
  verify compares the returned subunit amount against the scaled request. Flutterwave
  uses major units.
- **One endpoint for test and live.** The key prefix (`sk_test_` / `sk_live_`) selects
  the environment; there is no separate sandbox URL (unlike Daraja). The `sandbox` flag
  is informational only.
- **Webhooks are signed with the secret key.** `x-paystack-signature` is an HMAC-SHA512
  signature of the raw body keyed with the account's own secret key — there is no
  separate webhook hash (Flutterwave has one). Paystack is transitioning the header to
  `Paystack-Signature`, so the receiver accepts either. `verify_webhook_signature` loops
  the configured settings and matches whichever key verifies the body (trying SHA512
  first, then the SHA256 variant as a legacy fallback). A SHA256-only verifier rejects
  **every real delivery** — found via a live payment whose webhook was logged `Rejected`
  despite the payment succeeding (2026-12-11).
- **Boolean status envelope.** Responses are `{"status": true/false, "message": …}`; on
  HTTP errors the same envelope sits on the exception's response and is surfaced
  verbatim (`paystack_error`).
- **`test_connection`** verifies a reference that cannot exist: 401/403 rejects the key,
  anything else (a 400 "not found") accepts it. Paystack has no zero-charge ping.

## The reference gotcha (found via live e2e, 2026-12-11)

Paystack **assigns its own transaction reference and does not echo the `ref` we send**.
Confirmed against the live API: initialize with `ref=E2EALPHA…` returned
`data.reference=T3878…`; `verify(E2EALPHA…)` → "Transaction reference not found";
`verify(T3878…)` → found.

Consequence: the webhook's `data.reference` is Paystack's reference, not our Integration
Request name, so the request **cannot** be resolved by reference alone. The fix: the IR
name travels in the initialize `metadata` (`metadata.integration_request`), which
Paystack echoes back in the webhook's `data.metadata`. `settle_webhook_event` and
`log_webhook` resolve the IR from the metadata (falling back to the reference if absent)
and verify with `data.reference` — Paystack's canonical reference, which the verify
endpoint does accept.

## Files

- `payments/payment_gateways/paystack/` — `connection.py` (connector), `constants.py`,
  `webhook.py` (receiver), `pos.py` (POS counter checkout + QR),
  `paystack_pos_custom_fields.py` (the trigger button), `__init__.py`
- `payments/payment_gateways/doctype/paystack_settings/` — settings doctype + tests
  (`test_paystack_settings.py`, `test_paystack_pos.py`)
- `payments/payment_gateways/doctype/paystack_payment_log/` — webhook log doctype
- `payments/public/js/paystack_pos_invoice.js` — the POS counter screen handler
- `payments/api.py` — `paystack_initiate_payment` / `paystack_check_payment_status` /
  `resolve_paystack_gateway_account` (the consumer REST surface)

## POS counter QR flow

The counter flow mirrors the M-Pesa phone flow's shape, not its mechanism: M-Pesa pushes an
STK prompt to the customer's handset, while Paystack hands the customer a hosted-checkout
link that the counter renders as a QR (plus a copy-link fallback). Both settle through a
Payment Request, so the webhook's verified settlement path is reused unchanged.

- `paystack_pos_custom_fields.py` injects a hidden `pay_with_paystack` Button on POS Invoice
  and a POS Settings `invoice_field` (the same slot M-Pesa's request button uses). A Frappe
  Button field auto-invokes the script handler named after the fieldname — no explicit
  click binding needed.
- `pos.py:create_pos_checkout` builds (or reuses) the Payment Request and returns its
  `payment_url`; `pos.py:get_checkout_qr` renders that URL as an inline SVG (pyqrcode, which
  writes bytes so the buffer must be binary). A stale checkout (> 1 h) is cancelled and
  replaced, the same retry rule M-Pesa applies to a dead STK prompt.
- Settlement publishes a `process_paystack_payment` realtime event scoped to the POS
  Invoice's owner; `paystack_pos_invoice.js` listens for it and closes the order. The
  Integration Request references a Payment Request (webform/desk) or the POS Invoice
  directly (counter), so `resolve_pos_invoice_name` follows both shapes.

## Verify-on-poll is not possible (found via live API test, 2026-12-11)

The M-Pesa `check_payment_status` pattern polls Daraja to settle a payment whose callback
has not landed. Paystack cannot support this: both `/transaction/verify` and the
transaction-list endpoint key off **Paystack's own T-reference**, which only arrives in the
webhook delivery. A lookup by the merchant `ref` we send returns 400 "Transaction reference
not found", and the list endpoint exposes no `ref` field to filter on. There is therefore no
safe way to settle from a poll. `paystack_check_payment_status` is deliberately **read-only**
(it reports what has been recorded: `Paid` once the webhook has settled the request,
`Requested` until then) and the signed webhook is the only settlement path.

## Settings fields

`payment_gateway_name` (autoname), `company` (required), `secret_key` (Password — also
signs webhooks), `sandbox` (informational), `base_url` (optional — the public base URL
Paystack's webhooks and the buyer's post-payment redirect land on; for sites behind a
proxy or reached internally, where the request-derived address is wrong; defaults to the
site address when empty), `webhook_url` (read-only, populated in `validate()` from
`base_url` with the exact URL to paste into the Paystack dashboard), and a
`test_connection` button (wired in `paystack_settings.js` — a Button field invokes the
script handler with the same fieldname, which calls the whitelisted server method).

## Out of scope / follow-ups

- Refunds (M-Pesa has no refund path either).
- Stuck-payment verify polling as a *recovery* addition is architecturally impossible (see
  "Verify-on-poll is not possible" above) — the webhook + replay guard are the only
  settlement path, and the read-only status endpoint is the best a poll can do.