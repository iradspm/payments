# For license information, please see license.txt

"""Consumer-facing REST endpoints for mobile-money payments.

See mpesa_rest_api.md for the full HTTP surface.
"""

import functools

import frappe
from frappe import _
from frappe.utils import flt, strip_html
from pydantic import BaseModel

# Customer-payable reference documents - a subset of ERPNext's
# ALLOWED_DOCTYPES_FOR_PAYMENT_REQUEST that makes sense for inward payments.
CONSUMER_REFERENCE_DOCTYPES = ("Sales Order", "Sales Invoice", "POS Invoice")


class InitiatePaymentResponse(BaseModel):
	success: bool = True
	payment_request: str
	status: str
	amount: float
	currency: str
	phone_number: str
	gateway: str
	reference: str
	reused_existing: bool


class PaymentStatusResponse(BaseModel):
	payment_request: str
	status: str
	amount: float
	currency: str
	gateway: str
	reference_doctype: str
	reference_name: str
	mpesa_receipt_number: str | None = None


class PhoneNumberResponse(BaseModel):
	phone_number: str


class ReferenceResponse(BaseModel):
	name: str
	reference_doctype: str
	company: str
	customer: str
	currency: str
	grand_total: float


class GatewayAccountResponse(BaseModel):
	gateway: str
	payment_account: str
	is_default: int | None = None


class PaymentRequestSummary(BaseModel):
	name: str
	status: str
	amount: float
	currency: str
	gateway: str
	reference_doctype: str
	reference_name: str


class CreateInvoiceResponse(BaseModel):
	invoice: str
	company: str
	customer: str
	amount: float
	currency: str
	status: str


class ApiError(BaseModel):
	success: bool = False
	message: str


def api_response(response_model):
	"""Validate the dispatched endpoint's return against response_model and render
	failures as a typed ApiError payload - consumers never see Frappe's raw
	exception blob, and stale _server_messages from earlier requests never leak.

	Nested (in-process) calls bypass the rendering entirely: errors propagate as
	plain exceptions and results are handed back untouched, so endpoints can
	compose these functions safely.
	"""

	def decorator(fn):
		dotted_name = f"{fn.__module__}.{fn.__name__}"

		@functools.wraps(fn)
		def wrapper(*args, **kwargs):
			is_api_call = frappe.local.form_dict.get("cmd") == dotted_name
			try:
				result = fn(*args, **kwargs)
				if not is_api_call:
					return result
				frappe.local.message_log = []
				if result is None:
					return None
				return frappe._dict(response_model.model_validate(result).model_dump())
			except Exception as e:
				if not is_api_call:
					raise
				frappe.local.message_log = []
				frappe.response.http_status_code = 400 if isinstance(e, frappe.ValidationError) else 500
				return frappe._dict(ApiError(message=strip_html(str(e))).model_dump())

		return wrapper

	return decorator


@frappe.whitelist(methods=["POST"])
@api_response(InitiatePaymentResponse)
def initiate_payment(reference_name, phone_number, amount=None, gateway=None):
	if not (reference_name or "").strip():
		frappe.throw(_("reference_name is required"))
	if not (phone_number or "").strip():
		frappe.throw(_("phone_number is required"))

	phone = normalize_phone_number(phone_number).phone_number
	reference = resolve_reference(reference_name.strip())

	amount = flt(amount) if amount not in (None, "") else flt(reference.grand_total)
	if amount <= 0:
		frappe.throw(_("Amount must be greater than 0"))

	account = resolve_gateway_account(reference.company, gateway)

	existing = find_settled_or_open_payment_request(
		reference.reference_doctype, reference.name, account.payment_account
	)
	if existing:
		# never stack duplicate requests for the same reference + account
		return {
			"success": True,
			"payment_request": existing.name,
			"status": existing.status,
			"amount": amount,
			"currency": existing.currency,
			"phone_number": phone,
			"gateway": existing.gateway,
			"reference": f"{existing.reference_doctype} {existing.reference_name}",
			"reused_existing": True,
		}

	pr = frappe.get_doc(
		{
			"doctype": "Payment Request",
			"payment_request_type": "Inward",
			"company": reference.company,
			"reference_doctype": reference.reference_doctype,
			"reference_name": reference.name,
			"party_type": "Customer",
			"party": reference.customer,
			"currency": reference.currency,
			"grand_total": amount,
			"payment_gateway": account.gateway,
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
	try:
		pr.submit()
	except Exception:
		# the gateway rejected the request before any prompt went out, so drop
		# the draft - retries must not stack up dead payment requests. A failed
		# cleanup must not mask the gateway's error message.
		try:
			pr.delete(ignore_permissions=True)
		except Exception:
			frappe.log_error("Could not delete draft payment request after gateway error")
		raise
	pr.reload()

	return {
		"success": True,
		"payment_request": pr.name,
		"status": pr.status,
		"amount": amount,
		"currency": pr.currency,
		"phone_number": phone,
		"gateway": pr.payment_gateway,
		"reference": f"{pr.reference_doctype} {pr.reference_name}",
		"reused_existing": False,
	}


@frappe.whitelist(methods=["POST"])
@api_response(CreateInvoiceResponse)
def create_invoice(company=None, customer=None, amount=None):
	"""Create and submit a Sales Invoice so the pay loop can be exercised end to
	end over REST. The customer and the billed service are provisioned on first
	use, so a bare company name is enough to get a payable invoice.
	"""
	if not (company or "").strip():
		frappe.throw(_("company is required"))
	company = company.strip()
	if not frappe.db.exists("Company", company):
		frappe.throw(_("Company {0} does not exist").format(frappe.bold(company)))

	amount = flt(amount) if amount not in (None, "") else 100
	if amount <= 0:
		frappe.throw(_("Amount must be greater than 0"))

	customer = (customer or "").strip() or "M-Pesa Test Customer"
	if not frappe.db.exists("Customer", customer):
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": customer,
				"customer_type": "Individual",
				"territory": "All Territories",
			}
		).insert(ignore_permissions=True)

	if not frappe.db.exists("Item", "M-Pesa Test Service"):
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": "M-Pesa Test Service",
				"item_name": "M-Pesa Test Service",
				"item_group": "Services",
				"is_stock_item": 0,
				"is_sales_item": 1,
				"include_item_in_manufacturing": 0,
			}
		).insert(ignore_permissions=True)

	income_account = frappe.db.get_value("Company", company, "default_income_account")
	if not income_account:
		# a company created without the chart-of-accounts defaults still needs an
		# income account before anything can be billed against it
		income_root = frappe.db.get_value(
			"Account",
			{"company": company, "root_type": "Income", "is_group": 1, "parent_account": ["in", ("", None)]},
			"name",
		)
		if not income_root:
			frappe.throw(
				_("Company {0} has no chart of accounts to bill against").format(frappe.bold(company))
			)
		income_account = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "Sales",
				"company": company,
				"parent_account": income_root,
				"root_type": "Income",
				"report_type": "Profit and Loss",
				"account_type": "Income Account",
				"is_group": 0,
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value("Company", company, "default_income_account", income_account.name)

	currency = frappe.db.get_value("Company", company, "default_currency") or "KES"

	invoice = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"company": company,
			"customer": customer,
			"currency": currency,
			"posting_date": frappe.utils.today(),
			"items": [
				{
					"doctype": "Sales Invoice Item",
					"item_code": "M-Pesa Test Service",
					"item_name": "M-Pesa Test Service",
					"description": _("Mobile money payment test"),
					"qty": 1,
					"rate": amount,
					"income_account": income_account,
				}
			],
		}
	)
	invoice.insert(ignore_permissions=True)
	invoice.submit()

	return {
		"invoice": invoice.name,
		"company": invoice.company,
		"customer": invoice.customer,
		"amount": invoice.grand_total,
		"currency": invoice.currency,
		"status": invoice.status,
	}


@frappe.whitelist()
@api_response(PaymentStatusResponse)
def payment_status(payment_request=None, reference_name=None):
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


@frappe.whitelist()
@api_response(PhoneNumberResponse)
def normalize_phone_number(phone_number):
	"""Sanity check only - provider-specific formatting (the 254 prefix etc.) happens in the connector."""
	phone = str(phone_number).strip().replace(" ", "").replace("-", "").lstrip("+")
	if not phone.isdigit() or not 9 <= len(phone) <= 13:
		frappe.throw(
			_("{0} is not a valid phone number. Use a local number like 07XXXXXXXX.").format(
				frappe.bold(phone_number)
			)
		)
	return frappe._dict(phone_number=phone)


@frappe.whitelist()
@api_response(ReferenceResponse)
def resolve_reference(reference_name):
	"""The caller never names a doctype - find which allowed document the name points at."""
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
	reference.reference_doctype = reference_doctype
	return reference


@frappe.whitelist()
@api_response(GatewayAccountResponse)
def resolve_gateway_account(company, gateway=None):
	# an explicitly named gateway is still scoped to the reference's company -
	# another company's account would settle the payment into the wrong ledger
	filters = {"company": company, "payment_channel": "Phone"}
	if gateway:
		gateway = str(gateway).strip()
		if not frappe.db.exists("Payment Gateway", gateway):
			frappe.throw(_("Payment gateway {0} does not exist").format(frappe.bold(gateway)))
		filters["parent"] = gateway

	rows = frappe.get_all(
		"Payment Gateway Account", filters=filters, fields=["parent", "payment_account", "is_default"]
	)
	if not rows:
		if gateway:
			# the gateway exists but its Phone accounts belong to other companies - say so,
			# since the usual cause is a settings doc saved under the wrong company
			owners = frappe.get_all(
				"Payment Gateway Account",
				filters={"parent": gateway, "payment_channel": "Phone"},
				pluck="company",
				distinct=True,
			)
			if owners:
				frappe.throw(
					_(
						"Gateway {0} belongs to company {1}, not {2} - pass a gateway configured for {2}"
					).format(
						frappe.bold(gateway),
						" / ".join(frappe.bold(owner) for owner in owners),
						frappe.bold(company),
					)
				)
			frappe.throw(
				_("Gateway {0} has no Phone payment account configured for {1}").format(
					frappe.bold(gateway), frappe.bold(company)
				)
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
	return frappe._dict(
		gateway=rows[0].parent,
		payment_account=rows[0].payment_account,
		is_default=rows[0].is_default,
	)


@frappe.whitelist()
@api_response(PaymentRequestSummary)
def find_settled_or_open_payment_request(reference_doctype, reference_name, payment_account):
	rows = frappe.get_all(
		"Payment Request",
		filters={
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"payment_account": payment_account,
			"docstatus": 1,
			"status": ["in", ("Requested", "Paid")],
		},
		fields=[
			"name",
			"status",
			"grand_total",
			"currency",
			"payment_gateway",
			"reference_doctype",
			"reference_name",
			"creation",
		],
	)
	if not rows:
		return None
	rows.sort(key=lambda row: row.creation, reverse=True)
	return frappe._dict(
		name=rows[0].name,
		status=rows[0].status,
		amount=rows[0].grand_total,
		currency=rows[0].currency,
		gateway=rows[0].payment_gateway,
		reference_doctype=rows[0].reference_doctype,
		reference_name=rows[0].reference_name,
	)
