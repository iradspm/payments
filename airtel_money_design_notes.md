# Airtel Money Integration — Design Notes

Status: design only (2026-12-09). Nothing implemented yet.
Companion to the shipped M-Pesa work (PR frappe/payments#319).

## Goal

Add Airtel Money as a second mobile-money Mode of Payment alongside M-Pesa,
without breaking the existing M-Pesa pipeline.

## Key insight: how providers are differentiated today

The Mode of Payment `type` field only has Cash / Bank / General / Phone.
Every mobile-money provider is `type: Phone` — the type does NOT differentiate
providers. Differentiation lives in the routing chain:

```
Mode of Payment  (name = brand, e.g. "Mpesa-AfyaKE" / "Airtel-AfyaKE")
  └─ type: Phone  (same for all mobile money)
  └─ Accounts child table -> ledger Account (per company)
       └─ Payment Gateway Account row  (matched by payment_account)
            └─ parent = Payment Gateway  ("Mpesa-AfyaKE" / "Airtel-AfyaKE")
                 ├─ gateway_settings = "Mpesa Settings" / "Airtel Settings"
                 └─ gateway_controller -> connector doc
```

The decisive hop is `POSInvoice.get_new_payment_request()`
(erpnext pos_invoice.py): it looks up the **Payment Gateway Account** by the
mode-of-payment row's `account` and takes that row's `parent` as the
`payment_gateway` on the Payment Request. Then
`payments.utils.get_payment_gateway_controller()` resolves
`gateway_settings` + `gateway_controller` to load the connector.

So a new provider is added at four levels:

1. **Mode of Payment name** — `Airtel-<gateway>` (branding only).
2. **Settings doctype + credentials** — a new `Airtel Settings` doc
   (client id/secret, API key, sandbox/prod flag) alongside `Mpesa Settings`.
3. **Gateway controller class** — an `AirtelConnector` implementing Airtel's
   Money API (endpoints, OAuth, payload shape differ from Daraja STK).
4. **Callback handling** — Daraja uses `stkCallback` with a token; Airtel
   responds differently (sync response + async notification), so the
   integration-request completion path is provider-specific.

## Proposed shape (mirror the M-Pesa pattern)

### New doctype: `Airtel Settings`

Mirror `Mpesa Settings`:

- Fields: `company` (Link, required, validate() guard — same reason as M-Pesa:
  ERPNext's global company default pre-fills the field so `reqd` alone never
  fires), `payment_gateway_name`, consumer key/secret or client id/secret,
  API key, `sandbox` checkbox, environment selection.
- `on_update`:
  - `create_payment_gateway("Airtel-" + name, settings="Airtel Settings", controller=name)`
  - `call_hook_method("payment_gateway_enabled", gateway="Airtel-" + name,
    payment_channel="Phone", company=company)`
  - `create_mode_of_payment("Airtel-" + name, payment_type="Phone", company=company)`
  - `ensure_pos_profile_for_company(company, "Airtel-" + name)` (reuse the
    M-Pesa helper or generalise it).
- Same idempotent, Error-Log-on-failure behaviour as M-Pesa.

### New controller: `AirtelConnector`

Lives next to `mpesa_connector.py`. Implements the Airtel Money API surface:

- Auth: Airtel uses OAuth2 client-credentials (different from Daraja's
  Basic-auth `/oauth/v1/generate`).
- Request: Airtel "collection"/"money transfer" API payload shape instead of
  Daraja STK `stk_push`.
- Response: Airtel returns a synchronous response plus an async notification;
  there is no `stkCallback`-style tokenised callback URL in the same form.

### Callback / settlement

Daraja path today: `verify_transaction()` (whitelisted, allow_guest) validates
a hashed callback token stored on the Integration Request, checks
`ResultCode == 0`, reads `CallbackMetadata.Item` for Amount +
MpesaReceiptNumber, calls `on_payment_authorized("Completed")` once
`total_paid >= grand_total`, and writes `mpesa_receipt_number` on the POS
Invoice. Airtel will need an equivalent settlement entry point suited to its
notification model — this is the piece with the least reusable code.

## POS behaviour

The POS Profile will list both `Mpesa-AfyaKE` and `Airtel-AfyaKE` as separate
modes. The cashier picks one. Both are `type: Phone`, so both enter the same
`request_phone_payment()` path; the gateway/account chain routes each to the
correct connector. No change needed to the `type` routing logic.

## Open questions

- Airtel sandbox availability and credential format (client id/secret vs
  API key) — confirm against Airtel's developer docs before scaffolding.
- Whether to generalise `ensure_pos_profile_for_company` / `create_mode_of_payment`
  into a shared helper, or duplicate per provider.
- Multi-currency: M-Pesa is KES-only (`supported_currencies = ("KES",)`);
  confirm Airtel's currency scope for the target companies.

## What is NOT needed

- No new Mode of Payment `type` value — Phone already covers it.
- No change to `pos_invoice.create_payment_request()` routing — it keys off
  `type == "Phone"` and the gateway chain, both provider-agnostic.