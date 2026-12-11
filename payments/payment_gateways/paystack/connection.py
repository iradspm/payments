import hashlib
import hmac

import frappe
from frappe import _
from frappe.integrations.utils import make_get_request, make_post_request
from frappe.utils import flt

from payments.payment_gateways.paystack.constants import (
	API_BASE_URL,
	INITIALIZE_PATH,
	SUBUNIT_FACTORS,
	TERMINAL_FAILURE_STATUSES,
	VERIFY_PATH,
)


class PaystackConnector:
	"""Thin client over Paystack's API (hosted checkout + transaction verify).

	Paystack serves test and live keys from the same endpoint; the key prefix
	(sk_test_ / sk_live_) selects the environment, so there is no separate
	sandbox URL like Daraja's. Amounts cross the wire in the currency's subunit
	(KES cents), which is the one numeric conversion this connector owns.
	"""

	def __init__(self, secret_key=None, base_url=API_BASE_URL):
		if not secret_key:
			frappe.throw(_("Paystack secret key is not set on the settings."))
		self.secret_key = secret_key
		self.base_url = base_url.rstrip("/")

	def headers(self):
		return {
			"Authorization": f"Bearer {self.secret_key}",
			"Content-Type": "application/json",
		}

	def initialize_transaction(
		self,
		reference,
		amount,
		currency,
		callback_url=None,
		customer_email=None,
		customer_name=None,
	):
		factor = SUBUNIT_FACTORS.get((currency or "").upper())
		if not factor:
			frappe.throw(_("Paystack does not support transactions in currency '{0}'").format(currency))

		payload = {
			"email": customer_email or "",
			# Paystack charges in the currency's subunit - KES 100 is 10000
			"amount": round(flt(amount) * factor),
			"currency": currency,
			"ref": reference,
			# Paystack assigns its own transaction reference and does not echo the
			# ref back, so the webhook carries the IR name in metadata to resolve by
			"metadata": {"integration_request": reference},
		}
		if callback_url:
			payload["callback_url"] = callback_url
		if customer_name:
			payload["metadata"]["customer_name"] = customer_name

		try:
			response = make_post_request(
				url=f"{self.base_url}{INITIALIZE_PATH}", json=payload, headers=self.headers()
			)
		except Exception as e:
			# the API's own message names the failure (bad key, invalid amount, ...);
			# surface it verbatim instead of a generic "could not initiate payment"
			frappe.throw(_("Paystack rejected the payment request: {0}").format(paystack_error(e)))

		if not isinstance(response, dict) or response.get("status") is not True:
			frappe.throw(
				_("Paystack could not initiate the payment: {0}").format(
					paystack_error(response)
				)
			)

		data = response.get("data") or {}
		link = data.get("authorization_url")
		if not link:
			frappe.throw(
				_("Paystack did not return a checkout link: {0}").format(
					data.get("message") or response.get("message") or "no authorization_url in response"
				)
			)
		return data

	def verify_transaction(self, reference):
		try:
			response = make_get_request(
				url=f"{self.base_url}{VERIFY_PATH.format(reference=reference)}",
				headers=self.headers(),
			)
		except Exception as e:
			frappe.throw(
				_("Could not verify Paystack transaction {0}: {1}").format(
					reference, paystack_error(e)
				)
			)

		if not isinstance(response, dict) or response.get("status") is not True:
			frappe.throw(
				_("Paystack could not verify transaction {0}: {1}").format(
					reference, paystack_error(response)
				)
			)
		return response.get("data") or {}


def verify_webhook_signature(raw_body, signature):
	"""Match an incoming webhook's signature header against every configured secret.

	Paystack signs webhooks with an HMAC-SHA512 signature of the raw request body,
	keyed with the account's own secret key - unlike Flutterwave there is no separate
	webhook hash. The HMAC-SHA256 variant is also accepted: the two cannot be told
	apart from the delivery alone, and verifying either proves possession of the same
	secret. The site can serve several company gateways, each with its own Paystack
	account, so the sender is identified by finding the settings whose key verifies
	the body. Returns the matching settings doc, or None when nothing verifies.
	"""
	if not raw_body or not signature:
		return None

	for name in frappe.get_all("Paystack Settings", pluck="name"):
		# the key is a Password field - only get_password returns it in plaintext
		secret = frappe.get_doc("Paystack Settings", name).get_password("secret_key")
		if not secret:
			continue
		for digest in (hashlib.sha512, hashlib.sha256):
			expected = hmac.new(secret.encode("utf-8"), raw_body, digest).hexdigest()
			if hmac.compare_digest(expected, signature.strip()):
				return frappe.get_doc("Paystack Settings", name)
	return None


def paystack_error(response):
	"""Pull the message out of a Paystack error payload or exception.

	Paystack's error envelope is {"status": false, "message": ...}; on HTTP errors the
	same envelope sits on the exception's response, so dig it out rather than surfacing
	the bare "401 Client Error" string.
	"""
	if isinstance(response, dict):
		return response.get("message") or response.get("error") or str(response)
	http_response = getattr(response, "response", None)
	if http_response is not None:
		try:
			body = http_response.json()
		except ValueError:
			body = None
		if isinstance(body, dict) and body.get("message"):
			return body["message"]
	return str(response)


def is_terminal_failure(status):
	"""Only a known terminal failure justifies failing the request.

	Same discipline as Daraja's STK Push Query: an in-flight or unknown status
	leaves the Integration Request alone, because failing a payment that later
	succeeds is the direction that strands money.
	"""
	return (status or "").lower() in TERMINAL_FAILURE_STATUSES


def is_successful(status):
	return (status or "").lower() == "success"
