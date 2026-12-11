import hashlib
import hmac

import frappe
from frappe import _
from frappe.integrations.utils import make_get_request, make_post_request

from payments.payment_gateways.flutterwave.constants import (
	API_BASE_URL,
	TERMINAL_FAILURE_STATUSES,
	VERIFY_PATH,
)


class FlutterwaveConnector:
	"""Thin client over Flutterwave's v3 API (Standard Checkout + transaction verify).

	Flutterwave serves test and live keys from the same endpoint; the key prefix
	(FLWSECK-TEST- / FLWSECK-) selects the environment, so there is no separate
	sandbox URL like Daraja's.
	"""

	def __init__(self, secret_key=None, base_url=API_BASE_URL):
		if not secret_key:
			frappe.throw(_("Flutterwave secret key is not set on the settings."))
		self.secret_key = secret_key
		self.base_url = base_url.rstrip("/")

	def _headers(self):
		return {
			"Authorization": f"Bearer {self.secret_key}",
			"Content-Type": "application/json",
		}

	def create_payment(
		self,
		tx_ref,
		amount,
		currency,
		redirect_url=None,
		customer_email=None,
		customer_name=None,
		title=None,
		description=None,
	):
		payload = {
			"tx_ref": tx_ref,
			"amount": amount,
			"currency": currency,
			"customer": {"email": customer_email or "", "name": customer_name or ""},
			"customizations": {"title": title or "", "description": description or ""},
		}
		if redirect_url:
			payload["redirect_url"] = redirect_url

		try:
			response = make_post_request(
				url=f"{self.base_url}/payments", json=payload, headers=self._headers()
			)
		except Exception as e:
			# the API's own message names the failure (bad key, invalid amount, ...);
			# surface it verbatim instead of a generic "could not create payment"
			frappe.throw(_("Flutterwave rejected the payment request: {0}").format(flutterwave_error(e)))

		if not isinstance(response, dict) or response.get("status") != "success":
			frappe.throw(
				_("Flutterwave could not initiate the payment: {0}").format(
					flutterwave_error(response)
				)
			)

		data = response.get("data") or {}
		link = data.get("link")
		if not link:
			frappe.throw(
				_("Flutterwave did not return a checkout link: {0}").format(
					data.get("message") or response.get("message") or "no link in response"
				)
			)
		return data

	def verify_transaction(self, transaction_id):
		try:
			response = make_get_request(
				url=f"{self.base_url}{VERIFY_PATH.format(transaction_id=transaction_id)}",
				headers=self._headers(),
			)
		except Exception as e:
			frappe.throw(
				_("Could not verify Flutterwave transaction {0}: {1}").format(
					transaction_id, flutterwave_error(e)
				)
			)

		if not isinstance(response, dict) or response.get("status") != "success":
			frappe.throw(
				_("Flutterwave could not verify transaction {0}: {1}").format(
					transaction_id, flutterwave_error(response)
				)
			)
		return response.get("data") or {}


def verify_webhook_signature(raw_body, signature):
	"""Match an incoming webhook's Signature header against every configured secret.

	Flutterwave signs webhooks with HMAC-SHA256 over the raw request body using the
	secret hash configured on the dashboard account. The site can serve several
	company gateways, each with its own Flutterwave account and secret, so the
	sender is identified by finding the settings whose secret verifies the body.
	Returns the matching settings doc, or None when nothing verifies.
	"""
	if not raw_body or not signature:
		return None

	for name in frappe.get_all("Flutterwave Settings", pluck="name"):
		# the secret is a Password field - only get_password returns it in plaintext
		secret = frappe.get_doc("Flutterwave Settings", name).get_password("webhook_secret_hash")
		if not secret:
			continue
		expected = hmac.new(
			secret.encode("utf-8"), raw_body, hashlib.sha256
		).hexdigest()
		if hmac.compare_digest(expected, signature.strip()):
			return frappe.get_doc("Flutterwave Settings", name)
	return None


def flutterwave_error(response):
	"""Pull the message out of a Flutterwave error payload or exception."""
	if isinstance(response, dict):
		return response.get("message") or response.get("error") or str(response)
	return str(response)


def is_terminal_failure(status):
	"""Only a known terminal failure justifies failing the request.

	Same discipline as Daraja's STK Push Query: an in-flight or unknown status
	leaves the Integration Request alone, because failing a payment that later
	succeeds is the direction that strands money.
	"""
	return (status or "").lower() in TERMINAL_FAILURE_STATUSES


def is_successful(status):
	return (status or "").lower() == "successful"
