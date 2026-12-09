# For license information, please see license.txt

"""Consumer-facing REST endpoints for mobile-money payments.

No Frappe doctype knowledge is required from the caller: pass the document being
paid for and the customer's phone number, and the endpoint resolves the company's
Phone-channel payment gateway, creates the Payment Request, and submits it -
submitting is what fires the STK push (see mpesa_payment_flow.md).

HTTP surface (token auth, like any Frappe method):

	POST /api/method/payments.api.initiate_payment
		reference_name   document being paid for, e.g. a Sales Order name
		phone_number     customer mobile in local format, e.g. 07XXXXXXXX
		amount           optional, defaults to the reference document's grand total
		gateway          optional, only when a company has several Phone gateways

	GET|POST /api/method/payments.api.payment_status
		payment_request  name returned by initiate_payment, or
		reference_name   the document being paid for
"""

import frappe
from frappe import _
from frappe.utils import flt

# Customer-payable reference documents - a subset of ERPNext's
# ALLOWED_DOCTYPES_FOR_PAYMENT_REQUEST that makes sense for inward payments.
CONSUMER_REFERENCE_DOCTYPES = ("Sales Order", "Sales Invoice", "POS Invoice")


@frappe.whitelist(methods=["POST"])
def initiate_payment(reference_name, phone_number, amount=None, gateway=None):
	"""Create and submit a Phone-channel Payment Request, firing the STK push.

	Everything Frappe-specific (the Payment Request fields, the gateway account,
	the reference doctype) is resolved from the reference document and the
	company's configured gateways - the caller passes business values only.
	"""
	if not (reference_name or "").strip():
		frappe.throw(_("reference_name is required"))
	if not (phone_number or "").strip():
		frappe.throw(_("phone_number is required"))

	phone = _normalize_phone_number(phone_number)
	reference_doctype, reference = _resolve_reference(reference_name.strip())

	amount = flt(amount) if amount not in (None, "") else flt(reference.grand_total)
	if amount <= 0:
		frappe.throw(_("Amount must be greater than 0"))

	account = _resolve_gateway_account(reference.company, gateway)

	existing = _find_settled_or_open_payment_request(
		reference_doctype, reference.name, account.payment_account
	)
	if existing:
		# never stack duplicate requests for the same reference + account
		return _payment_response(existing, phone, amount, reused=True)

	pr = frappe.get_doc(
		{
			"doctype": "Payment Request",
			"payment_request_type": "Inward",
			"company": reference.company,
			"reference_doctype": reference_doctype,
			"reference_name": reference.name,
			"party_type": "Customer",
			"party": reference.customer,
			"currency": reference.currency,
			"grand_total": amount,
			"payment_gateway": account.parent,
			"payment_account": account.payment_account,
			"payment_channel": "Phone",
			# the STK prompt is sent to the number in email_to (see generate_stk_push)
			"email_to": phone,
			"phone_number": phone,
			"subject": _("Payment Request for {0}").format(reference.name),
		}
	)
	pr.insert()
	# submitting runs before_submit -> request_phone_payment -> the STK push;
	# a gateway failure surfaces here with its exact error message
	pr.submit()
	pr.reload()

	return _payment_response(pr, phone, amount, reused=False)


@frappe.whitelist()
def payment_status(payment_request=None, reference_name=None):
	"""Current status of a phone payment - by Payment Request name or by reference."""
	if not payment_request and not reference_name:
		frappe.throw(_("Provide payment_request or reference_name"))

	if payment_request:
		pr = frappe.get_doc("Payment Request", payment_request)
	else:
		rows = frappe.get_all(
			"Payment Request",
			filters={"reference_name": str(reference_name).strip()},
			fields=["name", "creation"],
		)
		if not rows:
			frappe.throw(_("No payment found for {0}").format(frappe.bold(reference_name)))
		rows.sort(key=lambda row: row.creation, reverse=True)
		pr = frappe.get_doc("Payment Request", rows[0].name)

	receipt = None
	if pr.reference_doctype and frappe.get_meta(pr.reference_doctype).has_field("mpesa_receipt_number"):
		receipt = frappe.db.get_value(pr.reference_doctype, pr.reference_name, "mpesa_receipt_number")

	return {
		"payment_request": pr.name,
		"status": pr.status,
		"amount": pr.grand_total,
		"currency": pr.currency,
		"gateway": pr.payment_gateway,
		"reference_doctype": pr.reference_doctype,
		"reference_name": pr.reference_name,
		"mpesa_receipt_number": receipt,
	}


def _normalize_phone_number(phone_number):
	"""Basic sanity only - provider-specific formatting (the 254 prefix etc.)
	happens in the gateway connector."""
	phone = str(phone_number).strip().replace(" ", "").replace("-", "").lstrip("+")
	if not phone.isdigit() or not 9 <= len(phone) <= 13:
		frappe.throw(
			_("{0} is not a valid phone number. Use a local number like 07XXXXXXXX.").format(
				frappe.bold(phone_number)
			)
		)
	return phone


def _resolve_reference(reference_name):
	"""Find which allowed document the reference name points at - the caller
	never names a doctype."""
	matches = [dt for dt in CONSUMER_REFERENCE_DOCTYPES if frappe.db.exists(dt, reference_name)]
	if not matches:
		frappe.throw(
			_("No {0} found with name {1}").format(
				" / ".join(CONSUMER_REFERENCE_DOCTYPES), frappe.bold(reference_name)
			)
		)
	if len(matches) > 1:
		frappe.throw(
			_("{0} is ambiguous - it exists as {1}").format(
				frappe.bold(reference_name), " and ".join(matches)
			)
		)

	reference_doctype = matches[0]
	reference = frappe.db.get_value(
		reference_doctype,
		reference_name,
		("company", "customer", "currency", "grand_total", "name"),
		as_dict=True,
	)
	if not reference.customer:
		frappe.throw(
			_("{0} {1} has no customer to collect payment from").format(
				frappe.bold(reference_doctype), frappe.bold(reference_name)
			)
		)
	return reference_doctype, reference


def _resolve_gateway_account(company, gateway=None):
	"""The company's Phone-channel gateway account; an explicit gateway wins."""
	if gateway:
		filters = {"parent": str(gateway).strip(), "payment_channel": "Phone"}
	else:
		filters = {"company": company, "payment_channel": "Phone"}

	rows = frappe.get_all(
		"Payment Gateway Account", filters=filters, fields=["parent", "payment_account", "is_default"]
	)
	if not rows:
		if gateway:
			frappe.throw(
				_("Gateway {0} has no Phone payment account configured").format(frappe.bold(gateway))
			)
		frappe.throw(
			_("No Phone payment gateway is configured for {0}. Save its settings first.").format(
				frappe.bold(company)
			)
		)

	if len(rows) > 1:
		defaults = [row for row in rows if row.is_default]
		rows = defaults or rows
	if len(rows) > 1:
		frappe.throw(
			_("Several Phone gateways are configured - pass gateway= one of: {0}").format(
				", ".join(frappe.bold(row.parent) for row in rows)
			)
		)
	return rows[0]


def _find_settled_or_open_payment_request(reference_doctype, reference_name, payment_account):
	"""Reuse an open (Requested) or settled (Paid) request for the same reference
	and account instead of stacking duplicates."""
	rows = frappe.get_all(
		"Payment Request",
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"payment_account": payment_account,
			"docstatus": 1,
			"status": ["in", ("Requested", "Paid")],
		},
		fields=["name", "creation"],
	)
	if not rows:
		return None
	rows.sort(key=lambda row: row.creation, reverse=True)
	return frappe.get_doc("Payment Request", rows[0].name)


def _payment_response(pr, phone, amount, reused):
	return {
		"success": True,
		"payment_request": pr.name,
		"status": pr.status,
		"amount": amount,
		"currency": pr.currency,
		"phone_number": phone,
		"gateway": pr.payment_gateway,
		"reference": f"{pr.reference_doctype} {pr.reference_name}",
		"reused_existing": bool(reused),
	}
