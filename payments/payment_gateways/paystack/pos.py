# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

# POS-counter entry point for Paystack card payments.

# The counter flow mirrors the M-Pesa phone flow's shape, not its mechanism: M-Pesa
# pushes an STK prompt to the customer's handset, while Paystack hands the customer a
# checkout link that the counter renders as a QR (plus a copy-link fallback). That link
# is the site's own Inline JS checkout page when the gateway has a public key, otherwise
# Paystack's hosted page. Both settle through a Payment Request, so the webhook's
# verified settlement path is reused unchanged - this module only builds the request and
# returns its payment_url.

import frappe
from frappe import _
from frappe.utils import flt


@frappe.whitelist()
def get_checkout_qr(checkout_url):
	"""Render a Paystack checkout link as a QR code SVG the counter screen can display.

	Paystack has no native QR endpoint and the POS bundle ships no QR library, so the
	image is generated server-side (pyqrcode) and handed back as an inline SVG data URI
	- the dialog drops it straight into an <img> with no client dependency.
	"""
	if not checkout_url:
		frappe.throw(_("checkout_url is required"))

	try:
		import io

		import pyqrcode
	except ImportError:
		frappe.throw(_("QR rendering is unavailable on this site (pyqrcode is not installed)."))

	# pyqrcode.svg writes bytes, so the buffer must be binary
	buf = io.BytesIO()
	pyqrcode.create(str(checkout_url), error="M").svg(buf, scale=4)
	svg = buf.getvalue().decode("utf-8")
	return {"qr_svg": svg, "checkout_url": checkout_url}


def get_paystack_gateway_account(company, mode_of_payment):
	"""Resolve the Paystack Payment Gateway Account a POS mode of payment points at.

	The mode of payment carries the gateway's bank account (created by the settings'
	on_update); the gateway account row is found by that account, exactly like the POS
	Invoice phone-payment hop. Only Paystack accounts resolve - a Cash/Bank mode has
	no gateway account and yields None so the caller can fall through.
	"""
	if not mode_of_payment:
		return None

	payment_account = frappe.db.get_value(
		"Mode of Payment Account",
		{"parent": mode_of_payment, "company": company},
		"default_account",
	)
	if not payment_account:
		return None

	row = frappe.db.get_value(
		"Payment Gateway Account",
		{"payment_account": payment_account},
		["parent", "payment_account"],
		as_dict=True,
	)
	if not row:
		return None

	# confirm the gateway is actually a Paystack one - a generic account of the same
	# shape must not be mistaken for a card gateway
	if not str(row.parent).startswith("Paystack-"):
		return None

	return row


@frappe.whitelist()
def create_pos_checkout(pos_invoice, mode_of_payment):
	"""Build (or reuse) the Paystack hosted-checkout for a POS Invoice's Paystack mode.

	Returns the checkout URL the counter renders as a QR, alongside the Payment Request
	name so the screen can poll or wait on the realtime settlement event. A failed or
	cancelled prior request is replaced; a live or paid one is reused, never stacked.
	"""
	invoice = frappe.get_doc("POS Invoice", pos_invoice)
	amount = flt(invoice.outstanding_amount or invoice.grand_total)
	if amount <= 0:
		frappe.throw(_("Nothing to collect on this POS Invoice."))

	account = get_paystack_gateway_account(invoice.company, mode_of_payment)
	if not account:
		frappe.throw(
			_("No Paystack gateway is configured for mode of payment {0}.").format(
				frappe.bold(mode_of_payment)
			)
		)

	existing = find_reusable_payment_request(invoice.name, account.payment_account)
	if existing:
		return {
			"payment_request": existing.name,
			"checkout_url": existing.payment_url,
			"amount": existing.grand_total,
			"currency": existing.currency,
			"reused_existing": True,
		}

	from payments.utils import erpnext_app_import_guard

	with erpnext_app_import_guard():
		from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request

	pr = make_payment_request(
		dt="POS Invoice",
		dn=invoice.name,
		amount=amount,
		currency=invoice.currency,
		payment_gateway=account.parent,
		payment_account=account.payment_account,
		mode_of_payment=mode_of_payment,
		mute_email=1,
		submit_doc=1,
		return_doc=1,
	)
	# make_payment_request returns the submitted request; before_submit ->
	# set_payment_request_url already populated payment_url with the checkout link
	if not pr.payment_url:
		pr.reload()
	if not pr.payment_url:
		frappe.throw(_("Paystack did not return a checkout link for this payment."))

	return {
		"payment_request": pr.name,
		"checkout_url": pr.payment_url,
		"amount": pr.grand_total,
		"currency": pr.currency,
		"reused_existing": False,
	}


def find_reusable_payment_request(reference_name, payment_account):
	"""The latest live-or-paid Paystack request for this invoice + account.

	A paid request is returned as-is (the customer already paid); a Requested one is
	reused only while its checkout link is still valid - a stale one is cancelled so a
	fresh checkout is generated instead, the same retry rule the M-Pesa consumer flow
	applies to a dead STK prompt.
	"""
	rows = frappe.get_all(
		"Payment Request",
		filters={
			"reference_doctype": "POS Invoice",
			"reference_name": reference_name,
			"payment_account": payment_account,
			"docstatus": 1,
			"status": ["in", ("Requested", "Paid")],
		},
		fields=["name", "status", "payment_url", "grand_total", "currency", "creation"],
		order_by="creation desc",
	)
	if not rows:
		return None

	latest = rows[0]
	if latest.status == "Paid":
		return frappe.get_doc("Payment Request", latest.name)

	# a Requested request whose link is too old to be answerable is replaced
	if is_checkout_stale(latest.creation):
		frappe.get_doc("Payment Request", latest.name).cancel()
		return None

	return frappe.get_doc("Payment Request", latest.name)


# A hosted checkout stays payable for as long as Paystack keeps the transaction open;
# this window only guards against handing the customer a dead link after a long pause.
CHECKOUT_STALE_SECONDS = 3600


def is_checkout_stale(creation, stale_seconds=CHECKOUT_STALE_SECONDS):
	if not creation:
		return False
	age = (frappe.utils.now_datetime() - frappe.utils.get_datetime(creation)).total_seconds()
	return age > stale_seconds
