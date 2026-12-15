# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

from json import loads

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log
from frappe.model.document import Document
from frappe.utils import call_hook_method, flt, get_url

from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import create_mode_of_payment
from payments.payment_gateways.paystack.connection import (
	PaystackConnector,
	is_successful,
	is_terminal_failure,
)
from payments.payment_gateways.paystack.constants import API_BASE_URL, SUBUNIT_FACTORS, VERIFY_PATH
from payments.utils import create_payment_gateway


class PaystackSettings(Document):
	supported_currencies = ("KES",)

	def validate(self):
		# ERPNext registers a global "company" default, so Frappe pre-fills this field on every
		# new doc before validation runs - reqd alone never fires. Enforce it explicitly so the
		# gateway, its account, and the Mode of Payment are always built for the chosen company.
		if not self.company:
			frappe.throw(
				_("Company is required to set up Paystack. Select the company this gateway belongs to."),
				title=_("Company Required"),
			)
		# read-only reference: the exact URL to paste into the Paystack dashboard webhook settings
		self.webhook_url = (
			f"{self.get_base_url()}/api/method/payments.payment_gateways.paystack.webhook.paystack_webhook"
		)

	def get_base_url(self):
		# the site may sit behind a proxy or only be reachable internally, where the
		# request-derived address is wrong - the settings can pin the public base URL
		# that Paystack's webhooks and the buyer's post-payment redirect land on
		return (self.base_url or "").strip().rstrip("/") or get_url()

	def validate_transaction_currency(self, currency):
		if currency not in self.supported_currencies:
			frappe.throw(
				_(
					"Please select another payment method. Paystack does not support transactions in currency '{0}'"
				).format(currency)
			)

	def on_update(self):
		# the POS counter QR flow needs its trigger button on POS Invoice / POS Settings
		if "erpnext" in frappe.get_installed_apps():
			from payments.payment_gateways.paystack.paystack_pos_custom_fields import (
				create_paystack_pos_fields,
			)

			create_paystack_pos_fields()

		# company is a required field, so it is always set by the time on_update runs
		company = self.company

		create_payment_gateway(
			"Paystack-" + self.payment_gateway_name,
			settings="Paystack Settings",
			controller=self.payment_gateway_name,
		)
		call_hook_method(
			"payment_gateway_enabled",
			gateway="Paystack-" + self.payment_gateway_name,
			payment_channel="Email",
			# without the company, the hook creates the gateway account under the default company
			company=company,
		)

		# ERPNext sizes a Payment Request against a POS Invoice from that document's
		# payment rows, but only counts rows whose type is Phone (get_amount ignores
		# every other type), so a General row would size to zero and the request would
		# be rejected. The type is copied from the Mode of Payment onto each row, hence
		# Phone here - the same lever M-Pesa pulls. It does not pull in the STK prompt:
		# that fires only from the request_for_payment button, which M-Pesa injects and
		# Paystack never does. Paystack settles through its own checkout QR flow.
		create_mode_of_payment(
			"Paystack-" + self.payment_gateway_name, payment_type="Phone", company=company
		)

		frappe.db.commit()  # nosemgrep

	def on_trash(self):
		# the gateway and its account rows are derived from this settings doc - leaving them
		# behind orphans a Payment Gateway Account row that keeps hijacking the company's
		# default gateway resolution long after the settings are gone
		gateway = "Paystack-" + self.payment_gateway_name
		frappe.db.delete("Payment Gateway Account", {"parent": gateway})
		frappe.db.delete("Payment Gateway", gateway)

	@frappe.whitelist()
	def test_connection(self):
		"""Confirm the secret key authenticates against Paystack, without moving money.

		There is no zero-charge "ping" endpoint; verifying a reference that cannot
		exist distinguishes the two outcomes by status - 401/403 means the key was
		rejected, anything else (a 400 for the missing transaction) means it was accepted.
		"""
		secret_key = self.get_password("secret_key")
		if not secret_key:
			frappe.throw(_("Set the Secret Key before testing the connection."))

		from frappe.integrations.utils import make_get_request

		try:
			make_get_request(
				url=f"{API_BASE_URL}{VERIFY_PATH.format(reference='paystack-test-nonexistent')}",
				headers={"Authorization": f"Bearer {secret_key}"},
			)
		except Exception as e:
			response = getattr(e, "response", None)
			status_code = getattr(response, "status_code", None)
			if status_code in (401, 403):
				frappe.throw(
					_("Paystack rejected the secret key (HTTP {0}). Check the key and whether it matches the environment.").format(status_code),
					title=_("Invalid Secret Key"),
				)
			frappe.msgprint(
				_(
					"Secret key accepted by Paystack - the lookup returned {0} for the deliberately nonexistent test reference, which is the expected result when the key is valid."
				).format(status_code or "no response"),
				indicator="green",
			)
			return
		frappe.msgprint(_("Paystack accepted the secret key."), indicator="green")

	def get_payment_url(self, **kwargs):
		"""Checkout entry point for Payment Requests; the Integration Request's
		name doubles as the transaction reference so a webhook delivery resolves
		straight back to it.

		With a public key the buyer pays on the site's own Inline JS checkout page
		(paystack_checkout); without one the flow falls back to Paystack's hosted
		checkout link.
		"""
		args = frappe._dict(kwargs)
		currency = args.currency or "KES"
		self.validate_transaction_currency(currency)

		amount = flt(args.amount)
		if amount <= 0:
			frappe.throw(_("Payment amount must be greater than 0."))

		# the checkout page resolves the gateway from the request it is handed, so
		# the settings name travels with the request data
		args.paystack_settings = self.name
		integration_request = create_request_log(args, service_name="Paystack")
		reference = integration_request.name

		public_key = (self.public_key or "").strip()
		if public_key:
			# Inline JS checkout: the page opens Paystack's popup with the public
			# key and the buyer never leaves this site. The transaction is
			# initialized in the browser, so there is no initialize call here -
			# the signed webhook settles against metadata.integration_request
			# exactly as it does for the hosted checkout.
			return f"{self.get_base_url()}/paystack_checkout?token={reference}"

		try:
			data = PaystackConnector(self.get_password("secret_key")).initialize_transaction(
				reference=reference,
				amount=amount,
				currency=currency,
				callback_url=f"{self.get_base_url()}/payment-success?doctype={args.reference_doctype}&docname={args.reference_docname}",
				customer_email=args.payer_email,
				customer_name=args.payer_name,
			)
		except Exception:
			# the request was logged before the call - mark it failed so it never
			# looks like a payment still in flight
			integration_request.handle_failure({"error": frappe.get_traceback()})
			raise

		return data.get("authorization_url")


def settle_webhook_event(settings, payload):
	"""Settle (or fail) an Integration Request from a signature-verified webhook.

	The verdict comes from Paystack's verify API - the webhook body alone never moves
	money - and the amount, currency, and reference must match what was requested
	before any money is acknowledged. Verified amounts are in the currency's subunit.
	"""
	data = payload.get("data") or {}
	reference = data.get("reference")

	if not reference:
		raise frappe.ValidationError("Webhook payload has no reference")

	# Paystack keys the transaction by its own reference, not the ref we sent, so the
	# Integration Request is found by the name carried in the initialize metadata
	metadata = data.get("metadata") or {}
	ir_name = metadata.get("integration_request") or reference

	if not frappe.db.exists("Integration Request", ir_name):
		raise frappe.ValidationError(f"No Integration Request found for reference {ir_name}")

	integration_request = frappe.get_doc("Integration Request", ir_name)
	# a webhook redelivered after the transaction settled must not change it
	if integration_request.status != "Queued":
		return

	verified = PaystackConnector(settings.get_password("secret_key")).verify_transaction(reference)
	status = (verified.get("status") or "").lower()

	if is_successful(status):
		request_data = frappe._dict(loads(integration_request.data or "{}"))
		validate_verified_payment(verified, request_data, reference)
		settle_request(integration_request, verified)
	elif is_terminal_failure(status):
		integration_request.handle_failure(verified)
	# any other status is in-flight: leave the request alone, because failing a
	# payment that later succeeds is the direction that strands money
	else:
		frappe.log_error(
			title="Paystack: In-flight transaction",
			message=f"Webhook for {reference} verified as '{verified.get('status')}' - request left open.",
		)


def validate_verified_payment(verified, request_data, reference):
	"""The verified transaction must match the request exactly - a webhook is not
	authority over what was charged, Paystack's API is. Paystack reports amounts in
	the currency's subunit, so the requested major-unit amount is scaled to compare.
	"""
	currency = (request_data.get("currency") or "").upper()
	factor = SUBUNIT_FACTORS.get(currency)

	mismatches = []
	if str(verified.get("reference") or "") != str(reference):
		mismatches.append(f"reference {verified.get('reference')!r} != {reference!r}")
	if not factor:
		mismatches.append(f"unsupported currency {currency!r}")
	elif flt(verified.get("amount")) != flt(request_data.get("amount")) * factor:
		mismatches.append(
			f"amount {verified.get('amount')} subunits != {flt(request_data.get('amount')) * factor} expected"
		)
	if (verified.get("currency") or "").upper() != currency:
		mismatches.append(f"currency {verified.get('currency')!r} != {request_data.get('currency')!r}")

	if mismatches:
		frappe.log_error(
			title="Paystack: Verified payment mismatch",
			message="; ".join(mismatches),
		)
		frappe.throw(_("Verified payment does not match the request: ") + "; ".join(mismatches))


def settle_request(integration_request, verified):
	# on_payment_authorized lives on the Payment Request, and the Integration Request
	# already points straight at it (ERPNext's get_payment_url passes
	# reference_doctype="Payment Request"), so authorization targets the request itself.
	if integration_request.reference_doctype and integration_request.reference_docname:
		try:
			frappe.get_doc(
				integration_request.reference_doctype, integration_request.reference_docname
			).run_method("on_payment_authorized", "Completed")
		except Exception:
			# the payment itself did not settle - record the failure before anything
			# else, so a later error cannot mask it and leave the request hanging
			integration_request.handle_failure(verified)
			frappe.log_error("Paystack: Failed to settle payment", frappe.get_traceback())
			publish_pos_payment_event(integration_request, success=False)
			return

	integration_request.handle_success(verified)
	publish_pos_payment_event(integration_request, success=True, verified=verified)


def resolve_pos_invoice_name(integration_request):
	"""The POS Invoice this settled payment belongs to, or None if there is none.

	The counter checkout builds the Integration Request against the POS Invoice
	directly, while a webform checkout's request references a Payment Request that
	in turn references the invoice - both shapes are followed so the counter screen
	is notified whichever path the payment took.
	"""
	dt, dn = integration_request.reference_doctype, integration_request.reference_docname
	if dt == "POS Invoice" and dn:
		return dn
	if dt == "Payment Request" and dn:
		pr = frappe.db.get_value(
			"Payment Request", dn, ["reference_doctype", "reference_name"], as_dict=True
		)
		if pr and pr.reference_doctype == "POS Invoice":
			return pr.reference_name
	return None


def publish_pos_payment_event(integration_request, success, verified=None):
	"""Tell an open POS counter screen that this payment finished.

	The counter's QR flow waits on a realtime event to close the order (the same
	shape as the M-Pesa `process_phone_payment` listener). It only fires when the
	settled payment's underlying document is a POS Invoice - desk/webform payments
	have no screen to close - and a failed publish must never undo a settlement
	that already landed.
	"""
	pos_invoice_name = resolve_pos_invoice_name(integration_request)
	if not pos_invoice_name:
		return

	try:
		pos_invoice = frappe.get_doc("POS Invoice", pos_invoice_name)
		owner = pos_invoice.owner
	except Exception:
		return

	message = {
		"success": bool(success),
		"amount": flt((verified or {}).get("amount") or 0) / (SUBUNIT_FACTORS.get("KES") or 100),
		"payment_request": integration_request.reference_docname,
		"failure_message": "" if success else _("Paystack reported the payment as failed."),
	}
	try:
		frappe.publish_realtime(
			event="process_paystack_payment",
			doctype="POS Invoice",
			docname=pos_invoice_name,
			user=owner,
			message=message,
		)
	except Exception:
		frappe.log_error("Paystack: Failed to publish POS payment event", frappe.get_traceback())
