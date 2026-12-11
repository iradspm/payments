API_BASE_URL = "https://api.paystack.co"

# POST /transaction/initialize — hosted checkout; the response carries the
# authorization_url the customer pays on
INITIALIZE_PATH = "/transaction/initialize"

# GET /transaction/verify/{reference} — the server-side source of truth; the webhook
# body alone never moves money
VERIFY_PATH = "/transaction/verify/{reference}"

# Paystack signs webhook deliveries with an HMAC-SHA512 hex digest of the raw
# request body, keyed with the account's own secret key — there is no separate
# webhook hash like Flutterwave's. x-paystack-signature is the long-standing
# header; Paystack is transitioning to Paystack-Signature, so both are accepted.
WEBHOOK_SIGNATURE_HEADER = "x-paystack-signature"
WEBHOOK_SIGNATURE_HEADER_ALT = "Paystack-Signature"

# Transaction statuses that mean the money will never arrive. Anything else
# (ongoing, abandoned, unknown) is treated as in-flight and leaves the request alone.
TERMINAL_FAILURE_STATUSES = {"failed", "cancelled"}

# Webhook event types; the verified API status drives settlement, the event only
# selects the fast path for a definite failure
EVENT_CHARGE_SUCCESS = "charge.success"
EVENT_CHARGE_FAILED = "charge.failed"

# Paystack charges in a currency's subunit (KES cents): amounts cross the wire
# multiplied by these factors, and verified amounts come back in the same units
SUBUNIT_FACTORS = {"KES": 100}
