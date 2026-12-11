# Paystack Card Payments — Running the Tests

How to run and verify the Paystack gateway test suite on the `payments-local` site.
The suite is fully mocked at the connector boundary — it exercises the plumbing
(Payment Request creation, checkout URL population, QR rendering, the POS realtime
event, and the REST request/response shapes), **not** Paystack's live API. No real
money moves and no network calls are made during a test run.

## Prerequisites

- Bench root: `/home/iradspm/tiberbu/tbb-projects-bench.5.31/tiberbu-apps` (run all
  `bench` commands from here — running from any other directory fails with a
  misleading `No such option: --site`).
- Site: `payments-local`.
- The `erpnext` app installed (the POS tests build POS Profiles / POS Invoices).
- A Chromium binary for PDF generation. The tests that submit a Sales Invoice render a
  print-format PDF, which needs Chromium. If `bench` reports it is downloading Chromium
  and the network is blocked, place a headless shell at
  `<bench>/chromium/chrome-linux/headless_shell` (frappe looks for exactly that path);
  a Playwright `chrome-headless-shell` binary works.

## Run the full Paystack suite

```bash
cd /home/iradspm/tiberbu/tbb-projects-bench.5.31/tiberbu-apps

# Settings + webhook + REST surface (14 tests)
bench --site payments-local run-tests \
  --module payments.payment_gateways.doctype.paystack_settings.test_paystack_settings

# POS counter QR flow + consumer REST endpoints (7 tests)
bench --site payments-local run-tests \
  --module payments.payment_gateways.doctype.paystack_settings.test_paystack_pos
```

Expected: `Ran 14 tests ... OK` and `Ran 7 tests ... OK` (21 total).

## Run a single test

```bash
bench --site payments-local run-tests \
  --module payments.payment_gateways.doctype.paystack_settings.test_paystack_settings \
  --test test_webhook_settles_sales_invoice_payment
```

## What each module covers

`test_paystack_settings.py` (14):

- Gateway artifact creation (Payment Gateway, Payment Gateway Account, Mode of Payment,
  webhook URL).
- `get_payment_url` checkout creation, subunit amount encoding, currency rejection.
- `base_url` overriding both the webhook URL and the checkout callback.
- Webhook settlement: success, terminal failure, in-flight (left alone), replay guard,
  amount-mismatch rejection, and signature rejection.
- `on_trash` removing the derived gateway rows.

`test_paystack_pos.py` (7):

- `create_pos_checkout` returns a checkout URL and reuses a live request.
- A non-Paystack mode of payment is rejected.
- `get_checkout_qr` renders an SVG.
- Settlement publishes the `process_paystack_payment` realtime event for a POS Invoice.
- `paystack_initiate_payment` creates a checkout; `paystack_check_payment_status` is
  read-only (`settled_now` is always `False`).

## Notes for whoever runs this

- **The Mode of Payment is created with type `Phone`.** ERPNext sizes a Payment Request
  against a POS Invoice only from `Phone`-type payment rows (`get_amount` ignores every
  other type), so a `General` row sizes to zero and the request fails with a misleading
  "Payment Entry is already created". This does not trigger the STK prompt — that fires
  only from the `request_for_payment` button M-Pesa injects, which Paystack never does.
- **Tests roll back per test**, but `create_paystack_settings` commits (the settings
  `on_update` commits), so `tearDown` deletes the derived `Paystack-_Test` gateway rows
  explicitly. The `_Test` settings/gateway are removed after every run — a leftover would
  hijack gateway resolution for the company.
- **Do not run the M-Pesa test module on this site carelessly** — its `tearDown` wipes
  all `Mpesa` Integration Requests and Callback Logs, including live records. The
  Paystack modules only touch `Paystack`-prefixed rows.
- **`paystack_test.md` and `mpesa_test.md` hold live test credentials** — never commit
  them. They are untracked and must stay that way.

## Lint

```bash
# ruff is not on PATH — run it through the bench venv interpreter
cd /home/iradspm/tiberbu/tbb-projects-bench.5.31/tiberbu-apps
env/bin/python -m ruff check \
  apps/payments/payments/api.py \
  apps/payments/payments/hooks.py \
  apps/payments/payments/payment_gateways/doctype/paystack_settings/ \
  apps/payments/payments/payment_gateways/paystack/
```

The pre-commit pin is ruff `v0.2.0`; the bench venv ships `0.14.10`. `ruff check` (lint)
passes on both. Don't chase `ruff format --check` differences on files you did not touch —
the version drift makes the newer formatter reflag pre-existing committed code.