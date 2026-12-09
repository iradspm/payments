# For license information, please see license.txt

"""Callback receivers for M-Pesa gateway calls.

Daraja posts payment results to these endpoints - the base URL each Mpesa
Settings record points them at is configured on the settings itself (STK
Callback Base URL / Balance Callback Base URL). Every callback is written to
an Mpesa Callback Log, tied to the company of the settings whose gateway
request it answers, before it is handed to the settlement logic.
"""

from json import loads

import frappe
from frappe.utils import strip_html

from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import (
	process_balance_info,
	verify_transaction,
)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def mpesa_stk_callback(**kwargs):
	stk_callback = frappe._dict(kwargs.get("Body", {})).get("stkCallback", {})
	return receive_callback(
		callback_type="STK Payment",
		transaction_id=stk_callback.get("CheckoutRequestID", ""),
		result_code=stk_callback.get("ResultCode"),
		result_desc=stk_callback.get("ResultDesc", ""),
		handler=verify_transaction,
		payload=kwargs,
	)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def mpesa_balance_callback(**kwargs):
	result = frappe._dict(kwargs.get("Result", {}))
	return receive_callback(
		callback_type="Account Balance",
		transaction_id=result.get("ConversationID", ""),
		result_code=result.get("ResultCode"),
		result_desc=result.get("ResultDesc", ""),
		handler=process_balance_info,
		payload=kwargs,
	)


def receive_callback(callback_type, transaction_id, result_code, result_desc, handler, payload):
	"""Log the callback, then hand it to the gateway's processing handler.

	Every callback is acknowledged with 200 once logged - a forged or stale
	retry gets no value from repeated deliveries, and the log keeps the evidence.
	"""
	log = log_callback(callback_type, transaction_id, result_code, result_desc, payload)
	try:
		handler(**payload)
	except frappe.AuthenticationError as e:
		log_db_set(log, status="Rejected", error_message=strip_html(str(e)))
	except Exception as e:
		log_db_set(log, status="Failed", error_message=strip_html(str(e)))
	else:
		log_db_set(log, status="Processed")

	frappe.local.message_log = []
	return frappe._dict(received=True, callback_log=log.name, processing=log.status)


def log_callback(callback_type, transaction_id, result_code, result_desc, payload):
	context = resolve_callback_context(callback_type, transaction_id)
	log = frappe.get_doc(
		{
			"doctype": "Mpesa Callback Log",
			"callback_type": callback_type,
			"company": context.company,
			"mpesa_settings": context.mpesa_settings,
			"transaction_id": transaction_id,
			"integration_request": context.integration_request,
			"payment_request": context.payment_request,
			"status": "Received",
			"result_code": result_code,
			"result_desc": result_desc,
			"raw_payload": frappe.as_json(payload),
		}
	)
	log.insert(ignore_permissions=True)
	# commit immediately so the record survives even if processing crashes the worker
	frappe.db.commit()  # nosemgrep
	return log


def resolve_callback_context(callback_type, transaction_id):
	"""Tie an incoming callback to the Mpesa Settings record - and therefore the
	company - whose gateway request it answers, when it can be identified."""
	context = frappe._dict(
		mpesa_settings=None, company=None, integration_request=None, payment_request=None
	)
	if not transaction_id or not frappe.db.exists("Integration Request", transaction_id):
		return context

	context.integration_request = transaction_id
	data = frappe._dict(loads(frappe.db.get_value("Integration Request", transaction_id, "data") or "{}"))

	settings_name = None
	if callback_type == "Account Balance":
		# the balance request records its own settings doc as reference
		if data.reference_doctype == "Mpesa Settings":
			settings_name = data.reference_docname
	else:
		if data.reference_doctype == "Payment Request" and data.reference_docname:
			context.payment_request = data.reference_docname
		gateway = data.payment_gateway
		if not gateway and context.payment_request:
			gateway = frappe.db.get_value("Payment Request", context.payment_request, "payment_gateway")
		if gateway and gateway.startswith("Mpesa-"):
			settings_name = gateway[len("Mpesa-") :]

	if settings_name and frappe.db.exists("Mpesa Settings", settings_name):
		context.mpesa_settings = settings_name
		context.company = frappe.db.get_value("Mpesa Settings", settings_name, "company")

	return context


def log_db_set(log, **values):
	"""Update the callback log row without re-running its (read-only) permissions."""
	frappe.db.set_value("Mpesa Callback Log", log.name, values)
	log.reload()
