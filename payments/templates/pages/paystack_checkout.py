# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

# Guest checkout page for Paystack Inline JS.
#
# The buyer lands here from the Payment Request's payment_url (or the POS counter
# QR) carrying the Integration Request name as ?token=. The page renders the amount
# and opens Paystack's popup - the card form itself is a Paystack-hosted iframe, so
# card data never touches this server. Settlement stays server-side: the popup
# carries metadata.integration_request and the signed webhook books the payment.
#
# Every read here goes through frappe.db.get_value, which skips permission checks -
# the page runs as Guest and the Payment Request behind the token is not
# guest-readable.

import json

import frappe
from frappe import _
from frappe.utils import flt, fmt_money

from payments.payment_gateways.paystack.constants import SUBUNIT_FACTORS

no_cache = 1


def get_context(context):
	context.no_cache = 1

	token = (frappe.form_dict.get("token") or "").strip()
	ir = frappe.db.get_value(
		"Integration Request",
		token,
		["status", "data", "reference_doctype", "reference_docname"],
		as_dict=True,
	)
	if not ir:
		frappe.redirect_to_message(
			_("Payment Link Not Valid"),
			_("This payment link is not valid. Please ask the merchant for a new payment link."),
			http_status_code=404,
			indicator_color="red",
		)
		frappe.local.flags.redirect_location = frappe.local.response.location
		raise frappe.Redirect

	context.token = token
	context.state = resolve_state(ir)
	if context.state != "ready":
		return

	try:
		data = json.loads(ir.data or "{}")
	except ValueError:
		data = {}

	public_key = resolve_public_key(data)
	currency = (data.get("currency") or "KES").upper()
	factor = SUBUNIT_FACTORS.get(currency)
	amount = flt(data.get("amount"))

	if not public_key or not factor or amount <= 0:
		# the gateway lost its public key after the link was issued, or the stored
		# request is not a payable Paystack charge - do not offer the popup
		context.state = "closed"
		return

	context.public_key = public_key
	context.currency = currency
	# Paystack charges in the currency's subunit - KES 100 crosses the wire as 10000
	context.amount_subunit = round(amount * factor)
	# the currency code is prefixed by hand; fmt_money's currency lookup would add the
	# Currency record's own symbol (e.g. "Sh") on top of it
	context.amount_display = f"{currency} {fmt_money(amount)}"
	context.payer_email = data.get("payer_email") or "customer@example.com"
	context.description = data.get("description") or data.get("title") or ""


def resolve_state(ir):
	"""Only a queued request with a live payment can still be paid.

	A settled or cancelled request must not offer the popup again: the webhook
	settles queued requests only, so re-charging against a completed or cancelled
	request would take money the site never books.
	"""
	if ir.status == "Completed":
		return "paid"
	if ir.status in ("Cancelled", "Failed"):
		return "closed"
	if ir.status != "Queued":
		return "closed"

	# the POS retry rule cancels the Payment Request while its Integration Request
	# can still sit Queued - follow the request's own status as well
	if ir.reference_doctype == "Payment Request" and ir.reference_docname:
		pr_status = frappe.db.get_value("Payment Request", ir.reference_docname, "status")
		if pr_status == "Paid":
			return "paid"
		if pr_status == "Cancelled":
			return "closed"

	return "ready"


def resolve_public_key(data):
	"""The settings the checkout belongs to, then its public key.

	get_payment_url stamps the settings name onto the request data; requests created
	before that stamp resolve the same settings through the gateway they named.
	"""
	name = data.get("paystack_settings")
	if not (name and frappe.db.exists("Paystack Settings", name)):
		gateway = data.get("payment_gateway")
		if gateway:
			controller = frappe.db.get_value("Payment Gateway", gateway, "gateway_controller")
			if controller and frappe.db.exists("Paystack Settings", controller):
				name = controller

	if not name:
		return ""

	return (frappe.db.get_value("Paystack Settings", name, "public_key") or "").strip()
