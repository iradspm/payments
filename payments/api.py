# For license information, please see license.txt

"""Consumer-facing REST endpoints for mobile-money payments.

See mpesa_rest_api.md for the full HTTP surface.
"""

import functools

import frappe
from frappe import _
from frappe.utils import flt, strip_html
from pydantic import BaseModel

from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import (
	ensure_walk_in_customer_for_company,
	query_stk_push_status,
	reconcile_stk_query_result,
)
from payments.utils import erpnext_app_import_guard

# Customer-payable reference documents - a subset of ERPNext's
# ALLOWED_DOCTYPES_FOR_PAYMENT_REQUEST that makes sense for inward payments.
CONSUMER_REFERENCE_DOCTYPES = ("Sales Order", "Sales Invoice", "POS Invoice")

# Daraja's STK prompt expires after ~60s; the buffer covers callback delivery
# delay so a retry never double-pushes while a prompt is still answerable.
STK_PROMPT_STALE_SECONDS = 120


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
	cash_amount: float = 0.0


class PaymentStatusResponse(BaseModel):
	payment_request: str
	status: str
	amount: float
	currency: str
	gateway: str
	reference_doctype: str
	reference_name: str
	mpesa_receipt_number: str | None = None


class PaymentCheckResponse(BaseModel):
	payment_request: str
	status: str
	amount: float
	currency: str
	gateway: str
	reference_doctype: str
	reference_name: str
	mpesa_receipt_number: str | None = None
	settled_now: bool = False
	daraja_result: str | None = None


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


class PaystackInitiateResponse(BaseModel):
	success: bool = True
	payment_request: str
	status: str
	amount: float
	currency: str
	checkout_url: str
	gateway: str
	reference: str
	reused_existing: bool


class PaystackStatusResponse(BaseModel):
	payment_request: str
	status: str
	amount: float
	currency: str
	gateway: str
	reference_doctype: str
	reference_name: str
	checkout_url: str | None = None
	settled_now: bool = False
	paystack_status: str | None = None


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


class CreateCustomerResponse(BaseModel):
	customer: str
	customer_name: str
	company: str
	created: bool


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


MPESA_PAYMENT_MODES = ("Till", "Paybill")


def normalize_payment_mode(payment_mode):
	"""Validate the M-Pesa mode selector and return it in its canonical casing."""
	if payment_mode in (None, ""):
		return None
	mode = str(payment_mode).strip().title()
	if mode not in MPESA_PAYMENT_MODES:
		frappe.throw(_("payment_mode must be one of: {0}").format(" / ".join(MPESA_PAYMENT_MODES)))
	return mode


def resolve_gateway_for_mpesa_mode(company, gateway, payment_mode):
	"""Apply the payment_mode selector to the gateway choice.

	The mode lives on the gateway - a company collecting both into a till and a
	paybill runs one M-Pesa settings per mode - so the selector resolves to the
	gateway saved for that mode, and a caller passing both selectors must not
	contradict the gateway's own mode.
	"""
	if not payment_mode:
		return gateway

	if gateway:
		gateway = str(gateway).strip()
		if gateway.startswith("Mpesa-"):
			actual = frappe.db.get_value("Mpesa Settings", gateway[len("Mpesa-") :], "payment_mode")
			if actual and actual != payment_mode:
				frappe.throw(
					_(
						"Gateway {0} collects via {1}, not {2} - drop payment_mode or pass the {1} gateway"
					).format(frappe.bold(gateway), frappe.bold(actual), frappe.bold(payment_mode))
				)
		return gateway

	gateways = [
		"Mpesa-" + name
		for name in frappe.get_all(
			"Mpesa Settings",
			filters={"company": company, "payment_mode": payment_mode},
			pluck="name",
		)
	]
	if not gateways:
		frappe.throw(
			_("No M-Pesa {0} gateway is configured for {1}.").format(
				payment_mode.lower(), frappe.bold(company)
			)
		)
	if len(gateways) > 1:
		frappe.throw(
			_("Several M-Pesa {0} gateways are configured - pass gateway= one of: {1}").format(
				payment_mode.lower(), ", ".join(frappe.bold(gateway) for gateway in gateways)
			)
		)
	return gateways[0]


@frappe.whitelist(methods=["POST"])
@api_response(InitiatePaymentResponse)
def initiate_payment(
	reference_name, phone_number, amount=None, gateway=None, retry=None, cash_amount=None, payment_mode=None
):
	if not (reference_name or "").strip():
		frappe.throw(_("reference_name is required"))
	if not (phone_number or "").strip():
		frappe.throw(_("phone_number is required"))
	if amount not in (None, "") and flt(amount) <= 0:
		frappe.throw(_("Amount must be greater than 0"))
	if cash_amount not in (None, "") and flt(cash_amount) < 0:
		frappe.throw(_("cash_amount cannot be negative"))

	phone = normalize_phone_number(phone_number).phone_number
	reference = resolve_reference(reference_name.strip())

	# the mode selector resolves to the company's gateway saved for that mode;
	# an explicit gateway still wins, but must not contradict the mode
	payment_mode = normalize_payment_mode(payment_mode)
	gateway = resolve_gateway_for_mpesa_mode(reference.company, gateway, payment_mode)

	# the ceiling no payment may exceed is what is still owed on the reference -
	# defaulting to it, and capping an explicit amount at it, stops a partially
	# paid document from being billed its full grand total again
	outstanding = get_reference_outstanding(reference)
	total = flt(amount) if amount not in (None, "") else outstanding
	if total > outstanding:
		total = outstanding
	cash_amount = flt(cash_amount) if cash_amount not in (None, "") else 0.0

	account = resolve_gateway_account(reference.company, gateway)

	existing = find_settled_or_open_payment_request(
		reference.reference_doctype, reference.name, account.payment_account
	)
	if existing:
		# a failed prompt whose failure callback never landed leaves the request stuck
		# in Requested; retry=True cancels it once the prompt window has passed so the
		# fresh request below re-pushes. Paid requests and live prompts are never re-pushed.
		if not (retry and existing.status == "Requested" and is_stk_prompt_stale(existing.creation)):
			# never stack duplicate requests for the same reference + account
			return {
				"success": True,
				"payment_request": existing.name,
				"status": existing.status,
				"amount": total,
				"currency": existing.currency,
				"phone_number": phone,
				"gateway": existing.gateway,
				"reference": f"{existing.reference_doctype} {existing.reference_name}",
				"reused_existing": True,
				# the cash portion is booked only when a fresh request is created
				"cash_amount": 0.0,
			}
		frappe.get_doc("Payment Request", existing.name).cancel()
		if cash_amount > 0 and is_cash_payment_booked(reference.reference_doctype, reference.name):
			# the original attempt already booked the cash portion and the outstanding
			# it left is what this re-push collects - never book the same cash twice
			cash_amount = 0.0

	if total <= 0:
		frappe.throw(_("Amount must be greater than 0"))
	mpesa_amount = flt(total - cash_amount)
	if mpesa_amount <= 0:
		frappe.throw(
			_(
				"cash_amount ({0}) leaves nothing to collect via M-Pesa - the total for this payment is {1}"
			).format(cash_amount, total)
		)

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
			"grand_total": mpesa_amount,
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
	cash_payment_entry = None
	try:
		# the cash portion is booked before the prompt goes out: a gateway rejection
		# below cancels it again, so a retry never books the same cash twice
		if cash_amount > 0:
			cash_payment_entry = book_cash_payment(
				reference.reference_doctype, reference.name, reference.company, cash_amount
			)
		# submitting runs before_submit -> request_phone_payment -> the STK push;
		# a gateway failure surfaces here with its exact error message
		pr.submit()
	except Exception:
		if cash_payment_entry:
			try:
				cash_payment_entry.cancel()
			except Exception:
				frappe.log_error("Could not cancel the cash payment entry after gateway error")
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
		"amount": mpesa_amount,
		"currency": pr.currency,
		"phone_number": phone,
		"gateway": pr.payment_gateway,
		"reference": f"{pr.reference_doctype} {pr.reference_name}",
		"reused_existing": False,
		"cash_amount": cash_amount,
	}


@frappe.whitelist(methods=["POST"])
@api_response(CreateInvoiceResponse)
def create_invoice(company=None, item_code=None, customer=None, amount=None):
	"""Create and submit a Sales Invoice so the pay loop can be exercised end to
	end over REST. The caller supplies the company and item to bill; the customer
	is optional and defaults to the company's Walk In customer for anonymous sales.
	"""
	if not (company or "").strip():
		frappe.throw(_("company is required"))
	company = company.strip()
	if not frappe.db.exists("Company", company):
		frappe.throw(_("Company {0} does not exist").format(frappe.bold(company)))

	if not (item_code or "").strip():
		frappe.throw(_("item_code is required"))
	item_code = item_code.strip()
	if not frappe.db.exists("Item", item_code):
		frappe.throw(_("Item {0} does not exist").format(frappe.bold(item_code)))

	amount = flt(amount) if amount not in (None, "") else 100
	if amount <= 0:
		frappe.throw(_("Amount must be greater than 0"))

	if (customer or "").strip():
		customer = customer.strip()
		if not frappe.db.exists("Customer", customer):
			frappe.throw(_("Customer {0} does not exist").format(frappe.bold(customer)))
	else:
		# no known customer - bill the company's Walk In customer, the same default
		# the company's POS Profile carries (created on demand, idempotent per company)
		customer = ensure_walk_in_customer_for_company(company)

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
	item_name = frappe.db.get_value("Item", item_code, "item_name") or item_code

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
					"item_code": item_code,
					"item_name": item_name,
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


@frappe.whitelist(methods=["POST"])
@api_response(CreateCustomerResponse)
def create_customer(customer_name=None, company=None):
	"""Create a customer, or return the existing one when it already exists.

	Idempotent on customer_name (globally unique in ERPNext): a repeat call with
	the same name returns the existing customer with created=False instead of
	stacking a duplicate. `company` is optional and only validated - the customer
	is not stamped with it, so this endpoint never interferes with a company's
	Walk In customer (which alone carries the unique walk_in_company anchor).
	"""
	if not (customer_name or "").strip():
		frappe.throw(_("customer_name is required"))
	customer_name = customer_name.strip()

	company = (company or "").strip()
	if company and not frappe.db.exists("Company", company):
		frappe.throw(_("Company {0} does not exist").format(frappe.bold(company)))

	existing = frappe.db.get_value("Customer", {"customer_name": customer_name}, "name")
	if existing:
		return {
			"customer": existing,
			"customer_name": customer_name,
			"company": company,
			"created": False,
		}

	customer = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": customer_name,
			"customer_type": "Individual",
		}
	)
	customer.insert(ignore_permissions=True)
	return {
		"customer": customer.name,
		"customer_name": customer.customer_name,
		"company": company,
		"created": True,
	}


@frappe.whitelist()
@api_response(PaymentStatusResponse)
def payment_status(payment_request=None, reference_name=None):
	if not payment_request and not reference_name:
		frappe.throw(_("Provide payment_request or reference_name"))

	if payment_request:
		pr = frappe.get_doc("Payment Request", payment_request)
	else:
		reference = str(reference_name).strip()
		rows = frappe.get_all(
			"Payment Request",
			filters={"reference_name": reference},
			fields=["name", "creation"],
		)
		if not rows:
			# a caller holding only the Payment Request's own name passes it here
			rows = frappe.get_all(
				"Payment Request",
				filters={"name": reference},
				fields=["name", "creation"],
			)
		if not rows:
			frappe.throw(_("No payment found for {0}").format(frappe.bold(reference_name)))
		rows.sort(key=lambda row: row.creation, reverse=True)
		pr = frappe.get_doc("Payment Request", rows[0].name)

	# settlement records the receipts on the request; the reference document's field
	# is the fallback for POS invoices settled before the request field existed
	receipt = pr.get("mpesa_receipt_number")
	if (
		not receipt
		and pr.reference_doctype
		and frappe.get_meta(pr.reference_doctype).has_field("mpesa_receipt_number")
	):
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


@frappe.whitelist(methods=["POST"])
@api_response(PaymentCheckResponse)
def check_payment_status(reference_name=None, payment_request=None):
	if not (reference_name or "").strip() and not (payment_request or "").strip():
		frappe.throw(_("Provide payment_request or reference_name"))

	response = frappe._dict(payment_status(payment_request=payment_request, reference_name=reference_name))
	response.settled_now = False
	response.daraja_result = None

	if response.status != "Requested":
		return response

	# the stuck prompt is the latest push still awaiting a callback for this request
	pending = frappe.get_all(
		"Integration Request",
		filters={
			"reference_doctype": "Payment Request",
			"reference_docname": response.payment_request,
			"status": "Queued",
		},
		fields=["name", "creation"],
		order_by="creation desc",
	)
	if not pending:
		response.daraja_result = "No pending M-Pesa request to check"
		return response

	# a prompt younger than the window may still be answerable on the phone, and
	# Daraja's verdict on a live prompt cannot be trusted with a release - never
	# reconcile one yet, the same rule the retry flag applies
	if not is_stk_prompt_stale(pending[0].creation):
		response.daraja_result = "The STK prompt is still within its window - poll again shortly"
		return response

	checkout_request_id = pending[0].name
	query_response = query_stk_push_status(
		payment_gateway=response.gateway, checkout_request_id=checkout_request_id
	)
	result = reconcile_stk_query_result(
		frappe.get_doc("Integration Request", checkout_request_id), query_response
	)

	response.status = result.status or response.status
	response.settled_now = bool(result.settled)
	response.daraja_result = result.result_desc or None
	if response.settled_now:
		response.mpesa_receipt_number = payment_status(payment_request=response.payment_request)[
			"mpesa_receipt_number"
		]
	return response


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


def is_stk_prompt_stale(creation, stale_seconds=STK_PROMPT_STALE_SECONDS):
	"""True when the STK prompt started long enough ago that it can no longer be live.

	Used by initiate_payment's retry flag so a re-push never overlaps a live prompt:
	the prompt expires on the phone after ~60s, plus a buffer for callback delay.
	A missing creation is treated as not stale - without a timestamp there is no
	proof the prompt expired, so the request is left alone.
	"""
	if not creation:
		return False
	age = (frappe.utils.now_datetime() - frappe.utils.get_datetime(creation)).total_seconds()
	return age > stale_seconds


def get_reference_outstanding(reference):
	"""What is still owed on the reference document - the ceiling no payment through
	this API may exceed. Doctypes without an outstanding_amount field (Sales Order)
	fall back to their grand total; the payment request's own validation re-checks it.
	"""
	if frappe.get_meta(reference.reference_doctype).has_field("outstanding_amount"):
		outstanding = frappe.db.get_value(reference.reference_doctype, reference.name, "outstanding_amount")
		if outstanding is not None:
			return flt(outstanding)
	return flt(reference.grand_total)


def is_cash_payment_booked(reference_doctype, reference_name):
	"""True when a submitted cash Payment Entry already references the document.

	A retry re-push must not book the cash portion a second time - the outstanding
	it already reduced is what the fresh M-Pesa request collects.
	"""
	cash_mode_of_payment = frappe.db.get_value("Mode of Payment", {"type": "Cash"}, "name")
	if not cash_mode_of_payment:
		return False
	parents = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": reference_doctype, "reference_name": reference_name},
		pluck="parent",
	)
	if not parents:
		return False
	return bool(
		frappe.db.exists(
			"Payment Entry",
			{"name": ("in", parents), "docstatus": 1, "mode_of_payment": cash_mode_of_payment},
		)
	)


def book_cash_payment(reference_doctype, reference_name, company, amount):
	"""Book the cash half of a split payment as a submitted Payment Entry, so the
	reference's outstanding drops before the M-Pesa request covers the remainder.
	Runs as Administrator like the gateway settlement - the consumer caller needs
	no accounting rights for it.
	"""
	with erpnext_app_import_guard():
		from erpnext.accounts.default_accounts import CASH, get_default_account
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
		from erpnext.accounts.doctype.payment_request.payment_request import run_as_administrator

	cash_account = get_default_account(company, CASH)
	if not cash_account:
		frappe.throw(
			_("Company {0} has no default cash account to book the cash portion into").format(
				frappe.bold(company)
			)
		)
	cash_mode_of_payment = frappe.db.get_value("Mode of Payment", {"type": "Cash"}, "name")
	if not cash_mode_of_payment:
		frappe.throw(_("No Cash mode of payment is configured on this site"))

	with run_as_administrator():
		payment_entry = get_payment_entry(
			reference_doctype,
			reference_name,
			party_amount=amount,
			bank_account=cash_account,
			party_type="Customer",
			payment_type="Receive",
		)
		payment_entry.mode_of_payment = cash_mode_of_payment
		payment_entry.remarks = _("Cash portion of a split payment against {0} {1}").format(
			reference_doctype, reference_name
		)
		payment_entry.insert(ignore_permissions=True)
		try:
			payment_entry.submit()
		except Exception:
			# a draft left behind would stack up on retries, like a dead payment request
			try:
				payment_entry.delete(ignore_permissions=True)
			except Exception:
				frappe.log_error("Could not delete draft cash payment entry after gateway error")
			raise
	return payment_entry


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
		creation=rows[0].creation,
	)


# ---------------------------------------------------------------------------
# Paystack card payments - the consumer mirror of the M-Pesa
# loop above. M-Pesa pushes an STK prompt to a phone and polls Daraja for the
# verdict; Paystack has no prompt, so initiating hands back a checkout URL
# (the site's own Inline JS checkout page when a public key is set, otherwise
# Paystack's hosted page - rendered as a QR at the counter) and the status
# endpoint reports what has been recorded; the signed webhook settles the payment.
# ---------------------------------------------------------------------------


@frappe.whitelist()
@api_response(GatewayAccountResponse)
def resolve_paystack_gateway_account(company, gateway=None):
	# the Email-channel twin of resolve_gateway_account: Paystack gateways carry an
	# Email payment account, not a Phone one
	filters = {"company": company, "payment_channel": "Email"}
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
			frappe.throw(
				_("Gateway {0} has no Email payment account configured for {1}").format(
					frappe.bold(gateway), frappe.bold(company)
				)
			)
		frappe.throw(
			_("No Paystack gateway is configured for {0}. Save its settings first.").format(
				frappe.bold(company)
			)
		)

	if len(rows) > 1:
		# keep only the Paystack gateways when several Email accounts coexist
		paystack_rows = [row for row in rows if str(row.parent).startswith("Paystack-")]
		rows = paystack_rows or rows
	if len(rows) > 1:
		defaults = [row for row in rows if row.is_default]
		rows = defaults or rows
	if len(rows) > 1:
		frappe.throw(
			_("Several Paystack gateways are configured - pass gateway= one of: {0}").format(
				", ".join(frappe.bold(row.parent) for row in rows)
			)
		)
	return frappe._dict(
		gateway=rows[0].parent,
		payment_account=rows[0].payment_account,
		is_default=rows[0].is_default,
	)


@frappe.whitelist(methods=["POST"])
@api_response(PaystackInitiateResponse)
def paystack_initiate_payment(reference_name, amount=None, gateway=None):
	"""Create (or reuse) a Paystack Payment Request for a reference document.

	Returns the checkout URL the customer pays on - the site's own Inline JS checkout
	page when the gateway has a public key, otherwise Paystack's hosted page. The
	counter renders it as a QR, a webform hands it to the customer. There is no phone
	number: the payment is confirmed by the signed webhook (paystack_check_payment_status
	only reports what has been recorded).
	"""
	if not (reference_name or "").strip():
		frappe.throw(_("reference_name is required"))

	reference = resolve_reference(reference_name.strip())
	outstanding = get_reference_outstanding(reference)
	total = flt(amount) if amount not in (None, "") else outstanding
	if total > outstanding:
		total = outstanding
	if total <= 0:
		frappe.throw(_("Amount must be greater than 0"))

	account = resolve_paystack_gateway_account(reference.company, gateway)

	existing = find_settled_or_open_payment_request(
		reference.reference_doctype, reference.name, account.payment_account
	)
	if existing:
		# a paid request is returned as-is; a live Requested one is reused so the
		# customer keeps the same checkout link instead of stacking duplicates
		return {
			"success": True,
			"payment_request": existing.name,
			"status": existing.status,
			"amount": total if existing.status == "Requested" else existing.amount,
			"currency": existing.currency,
			"checkout_url": frappe.db.get_value("Payment Request", existing.name, "payment_url"),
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
			"grand_total": total,
			"payment_gateway": account.gateway,
			"payment_account": account.payment_account,
			"payment_channel": "Email",
			"subject": _("Payment Request for {0}").format(reference.name),
		}
	)
	pr.insert()
	try:
		# submitting runs before_submit -> set_payment_request_url -> the checkout link
		pr.submit()
	except Exception:
		# a draft left behind would stack up on retries, like a dead payment request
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
		"amount": pr.grand_total,
		"currency": pr.currency,
		"checkout_url": pr.payment_url,
		"gateway": pr.payment_gateway,
		"reference": f"{pr.reference_doctype} {pr.reference_name}",
		"reused_existing": False,
	}


@frappe.whitelist(methods=["POST"])
@api_response(PaystackStatusResponse)
def paystack_check_payment_status(reference_name=None, payment_request=None):
	"""Report a Paystack payment's current status.

	This is deliberately read-only. Paystack exposes no way to look up a transaction by
	the merchant ref we send - both /transaction/verify and the transaction list key off
	Paystack's own T-reference, which only arrives in the webhook delivery. There is
	therefore no safe way to settle a payment from a poll: the signed webhook is the only
	settlement path, and this endpoint just reports what it has recorded (Paid once the
	webhook has settled the request, Requested until then).
	"""
	if not (reference_name or "").strip() and not (payment_request or "").strip():
		frappe.throw(_("Provide payment_request or reference_name"))

	if payment_request:
		pr = frappe.get_doc("Payment Request", payment_request)
	else:
		reference = str(reference_name).strip()
		rows = frappe.get_all(
			"Payment Request",
			filters={"reference_name": reference},
			fields=["name", "creation"],
		)
		if not rows:
			rows = frappe.get_all(
				"Payment Request",
				filters={"name": reference},
				fields=["name", "creation"],
			)
		if not rows:
			frappe.throw(_("No payment found for {0}").format(frappe.bold(reference_name)))
		rows.sort(key=lambda row: row.creation, reverse=True)
		pr = frappe.get_doc("Payment Request", rows[0].name)

	return frappe._dict(
		payment_request=pr.name,
		status=pr.status,
		amount=pr.grand_total,
		currency=pr.currency,
		gateway=pr.payment_gateway,
		reference_doctype=pr.reference_doctype,
		reference_name=pr.reference_name,
		checkout_url=pr.payment_url,
		settled_now=False,
		paystack_status=None,
	)
