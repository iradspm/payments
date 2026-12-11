# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

from json import loads

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log
from frappe.model.document import Document
from frappe.utils import call_hook_method, flt, get_url

from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import create_mode_of_payment
from payments.payment_gateways.flutterwave.connection import (
	FlutterwaveConnector,
	is_successful,
	is_terminal_failure,
)
from payments.payment_gateways.flutterwave.constants import API_BASE_URL, VERIFY_PATH
from payments.utils import create_payment_gateway


class FlutterwaveSettings(Document):
	supported_currencies = ("KES",)

	def validate(self):
		# ERPNext registers a global "company" default, so Frappe pre-fills this field on every
		# new doc before validation runs - reqd alone never fires. Enforce it explicitly so the
		# gateway, its account, and the Mode of Payment are always built for the chosen company.
		if not self.company:
			frappe.throw(
				_("Company is required to set up Flutterwave. Select the company this gateway belongs to."),
				title=_("Company Required"),
			)

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. Flutterwave does not support transactions in currency '{0}'"
				).format(currency)
			)

	def on_update(self):
		# company is a required field, so it is always set by the time on_update runs
		company = self.company

		create_payment_gateway(
			"Flutterwave-" + self.payment_gateway_name,
			settings="Flutterwave Settings",
			controller=self.payment_gateway_name,
		)
		call_hook_method(
			"payment_gateway_enabled",
			gateway="Flutterwave-" + self.payment_gateway_name,
			payment_channel="Email",
			# without the company, the hook creates the gateway account under the default company
			company=company,
		)

		# the Mode of Payment is General (cards are not Phone) - the POS online-payment
		# trigger stays untouched; v1 delivers cards through the checkout-link flow
		create_mode_of_payment(
			"Flutterwave-" + self.payment_gateway_name, payment_type="General", company=company
		)

		frappe.db.commit()  # nosemgrep

	def on_trash(self):
		# the gateway and its account rows are derived from this settings doc - leaving them
		# behind orphans a Payment Gateway Account row that keeps hijacking the company's
		# default gateway resolution long after the settings are gone
		gateway = "Flutterwave-" + self.payment_gateway_name
		frappe.db.delete("Payment Gateway Account", {"parent": gateway})
		frappe.db.delete("Payment Gateway", gateway)

	@frappe.whitelist()
	def test_connection(self):
		"""Confirm the secret key authenticates against Flutterwave, without moving money.

		There is no zero-charge "ping" endpoint; verifying a transaction id that cannot
		exist distinguishes the two outcomes by status - 401/403 means the key was
		rejected, anything else (a 404 for the missing transaction) means it was accepted.
		"""
		secret_key = self.get_password("secret_key")
		if not secret_key:
			frappe.throw(_("Set the Secret Key before testing the connection."))

		from frappe.integrations.utils import make_get_request

		try:
			make_get_request(
				url=f"{API_BASE_URL}{VERIFY_PATH.format(transaction_id='0')}",
				headers={"Authorization": f"Bearer {secret_key}"},
			)
		except Exception as e:
			response = getattr(e, "response", None)
			status_code = getattr(response, "status_code", None)
			if status_code in (401, 403):
				frappe.throw(
					_("Flutterwave rejected the secret key (HTTP {0}). Check the key and whether it matches the environment.").format(status_code),
					title=_("Invalid Secret Key"),
				)
			frappe.msgprint(
				_("Flutterwave accepted the secret key (the transaction lookup returned {0}, as expected for a test id).").format(
					status_code or "no response"
				),
				indicator="green",
			)
			return
		frappe.msgprint(_("Flutterwave accepted the secret key."), indicator="green")

	def get_payment_url(self, **kwargs):
		"""Create a Standard Checkout payment and return Flutterwave's hosted checkout URL.

		This is the webform entry point (payments.overrides.payment_webform calls
		get_payment_url on the resolved controller). The Integration Request's name is
		used as the tx_ref, so a webhook delivery can resolve straight back to it.
		"""
		args = frappe._dict(kwargs)
		currency = args.currency or "KES"
		self.validate_transaction_currency(currency)

		amount = flt(args.amount)
		if amount <= 0:
			frappe.throw(_("Payment amount must be greater than 0."))

		integration_request = create_request_log(args, service_name="Flutterwave")
		tx_ref = integration_request.name

		try:
			data = FlutterwaveConnector(self.get_password("secret_key")).create_payment(
				tx_ref=tx_ref,
				amount=amount,
				currency=currency,
				redirect_url=f"{get_url()}/payment-success?doctype={args.reference_doctype}&docname={args.reference_docname}",
				customer_email=args.payer_email,
				customer_name=args.payer_name,
				title=args.title,
				description=args.description,
			)
		except Exception:
			# the request was logged before the call - mark it failed so it never
			# looks like a payment still in flight
			integration_request.handle_failure({"error": frappe.get_traceback()})
			raise

		return data.get("link")


def settle_webhook_event(settings, payload):
	"""Settle (or fail) an Integration Request from a signature-verified webhook.

	The webhook body only carries the transaction id - the verdict comes from
	Flutterwave's verify API, and the amount, currency, and tx_ref must match what
	was requested before any money is acknowledged.
	"""
	data = payload.get("data") or {}
	tx_ref = data.get("tx_ref")
	transaction_id = data.get("id")

	if not tx_ref:
		raise frappe.ValidationError("Webhook payload has no tx_ref")
	if not frappe.db.exists("Integration Request", tx_ref):
		raise frappe.ValidationError(f"No Integration Request found for tx_ref {tx_ref}")

	integration_request = frappe.get_doc("Integration Request", tx_ref)
	# a webhook redelivered after the transaction settled must not change it
	if integration_request.status != "Queued":
		return

	if not transaction_id:
		raise frappe.ValidationError("Webhook payload has no transaction id")

	verified = FlutterwaveConnector(settings.get_password("secret_key")).verify_transaction(
		transaction_id
	)
	status = (verified.get("status") or "").lower()

	if is_successful(status):
		request_data = frappe._dict(loads(integration_request.data or "{}"))
		_validate_verified_payment(verified, request_data, tx_ref)
		_settle_request(integration_request, verified)
	elif is_terminal_failure(status):
		integration_request.handle_failure(verified)
	# any other status is in-flight: leave the request alone, because failing a
	# payment that later succeeds is the direction that strands money
	else:
		frappe.log_error(
			title="Flutterwave: In-flight transaction",
			message=f"Webhook for {tx_ref} verified as '{verified.get('status')}' - request left open.",
		)


def _validate_verified_payment(verified, request_data, tx_ref):
	"""The verified transaction must match the request exactly - a webhook is not
	authority over what was charged, Flutterwave's API is."""
	mismatches = []
	if str(verified.get("tx_ref") or "") != str(tx_ref):
		mismatches.append(f"tx_ref {verified.get('tx_ref')!r} != {tx_ref!r}")
	if flt(verified.get("amount")) != flt(request_data.get("amount")):
		mismatches.append(f"amount {verified.get('amount')} != {request_data.get('amount')}")
	if (verified.get("currency") or "").upper() != (request_data.get("currency") or "").upper():
		mismatches.append(f"currency {verified.get('currency')!r} != {request_data.get('currency')!r}")

	if mismatches:
		frappe.log_error(
			title="Flutterwave: Verified payment mismatch",
			message="; ".join(mismatches),
		)
		frappe.throw(_("Verified payment does not match the request: ") + "; ".join(mismatches))


def _settle_request(integration_request, verified):
	if integration_request.reference_doctype and integration_request.reference_docname:
		try:
			frappe.get_doc(
				integration_request.reference_doctype, integration_request.reference_docname
			).run_method("on_payment_authorized", "Completed")
		except Exception:
			# the payment itself did not settle - record the failure before anything
			# else, so a later error cannot mask it and leave the request hanging
			integration_request.handle_failure(verified)
			frappe.log_error("Flutterwave: Failed to settle payment", frappe.get_traceback())
			return

	integration_request.handle_success(verified)
