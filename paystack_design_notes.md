# Paystack Card Payments — Design Notes

Status: **implemented** (2026-12-11). 12/12 unit tests green; initialize and verify
confirmed against the live Paystack API with a test key. Webhook settlement is covered
by unit tests; the live webhook delivery (the metadata echo below) is the one step that
needs a real payment to confirm end to end.

Paystack is the **second** card gateway option, added alongside Flutterwave
(`flutterwave_design_notes.md`). It mirrors that connector's shape — same routing chain
and same settlement discipline — so this note only records what is Paystack-specific or
where the two differ. Nothing here imports or modifies shipped code paths.

## Relationship to Flutterwave

- Same routing chain: Mode of Payment (type `General`) → Payment Gateway Account →
  Payment Gateway (`Paystack-<name>`) → gateway_controller.
- Same settlement: webhook → signature verify → server-side re-verify → amount/currency
  match → `on_payment_authorized("Completed")`.
- The differences are all in the Paystack API contract, below.

## Paystack-specific contract

- **Subunit amounts.** Paystack charges in the currency's subunit: KES 100 crosses the
  wire as `10000`. `SUBUNIT_FACTORS` owns the conversion — initialize multiplies, and
  verify compares the returned subunit amount against the scaled request. Flutterwave
  uses major units.
- **One endpoint for test and live.** The key prefix (`sk_test_` / `sk_live_`) selects
  the environment; there is no separate sandbox URL (unlike Daraja). The `sandbox` flag
  is informational only.
- **Webhooks are signed with the secret key.** `x-paystack-signature` is HMAC-SHA256 of
  the raw body keyed with the account's own secret key — there is no separate webhook
  hash (Flutterwave has one). `verify_webhook_signature` therefore loops the configured
  settings and matches whichever key verifies the body.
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
  `webhook.py` (receiver), `__init__.py`
- `payments/payment_gateways/doctype/paystack_settings/` — settings doctype + tests
- `payments/payment_gateways/doctype/paystack_payment_log/` — webhook log doctype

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
- POS counter button + QR (the Flutterwave notes' "option B"); v1 delivers cards through
  the checkout-link / webform flow.
- Stuck-payment verify polling (the `check_payment_status` pattern) as a recovery
  addition — the webhook + replay guard cover the happy path.