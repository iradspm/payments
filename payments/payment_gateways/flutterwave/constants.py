API_BASE_URL = "https://api.flutterwave.com"

# GET /v3/transactions/{id}/verify — the server-side source of truth; the webhook
# body alone never moves money
VERIFY_PATH = "/v3/transactions/{transaction_id}/verify"

# Flutterwave signs webhook deliveries with this header: HMAC-SHA256 hex digest of
# the raw request body, keyed with the account's webhook secret hash
WEBHOOK_SIGNATURE_HEADER = "Signature"

# Transaction statuses that mean the money will never arrive. Anything else
# (pending, queued, unknown) is treated as in-flight and leaves the request alone.
TERMINAL_FAILURE_STATUSES = {"failed", "cancelled"}

# Webhook event types; the verified API status drives settlement, the event only
# selects the fast path for a definite failure
EVENT_CHARGE_COMPLETED = "charge.completed"
EVENT_CHARGE_FAILED = "charge.failed"
