# For license information, please see license.txt

from json import loads

import frappe
from frappe.utils import strip_html

from payments.payment_gateways.doctype.paystack_settings.paystack_settings import (
	settle_webhook_event,
)
from payments.payment_gateways.paystack.connection import verify_webhook_signature
from payments.payment_gateways.paystack.constants import (
	WEBHOOK_SIGNATURE_HEADER,
	WEBHOOK_SIGNATURE_HEADER_ALT,
)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def paystack_webhook():
	raw_body = frappe.request.get_data()
	# Paystack is transitioning x-paystack-signature over to Paystack-Signature;
	# either header carrying a verifying signature is accepted
	signature = (
		frappe.request.headers.get(WEBHOOK_SIGNATURE_HEADER)
		or frappe.request.headers.get(WEBHOOK_SIGNATURE_HEADER_ALT)
		or ""
	)

	settings = verify_webhook_signature(raw_body, signature)
	if not settings:
		# a forged or mis-signed delivery gets no value from repeated attempts;
		# the log keeps the evidence, the 200 stops the retries
		log_webhook(None, None, "Rejected", error_message="Signature verification failed")
		frappe.local.message_log = []
		return frappe._dict(received=True, processing="Rejected")

	try:
		payload = loads(raw_body)
	except ValueError:
		log_webhook(settings, None, "Rejected", error_message="Payload is not valid JSON")
		frappe.local.message_log = []
		return frappe._dict(received=True, processing="Rejected")

	log = log_webhook(settings, payload, "Received")
	try:
		settle_webhook_event(settings, payload)
	except frappe.AuthenticationError as e:
		update_log(log, status="Rejected", error_message=strip_html(str(e)))
	except Exception as e:
		update_log(log, status="Failed", error_message=strip_html(str(e)))
	else:
		update_log(log, status="Processed")

	frappe.local.message_log = []
	return frappe._dict(received=True, callback_log=log.name, processing=log.status)


def log_webhook(settings, payload, status, error_message=None):
	data = (payload or {}).get("data") or {}
	metadata = data.get("metadata") or {}
	# the IR name travels in the metadata (Paystack keys the transaction by its own
	# reference, not the ref we sent), falling back to the reference if absent
	ir_name = metadata.get("integration_request") or data.get("reference")
	integration_request = (
		ir_name if ir_name and frappe.db.exists("Integration Request", ir_name) else None
	)

	log = frappe.get_doc(
		{
			"doctype": "Paystack Payment Log",
			"company": settings.company if settings else None,
			"paystack_settings": settings.name if settings else None,
			"transaction_id": str(data.get("id") or "") or None,
			"integration_request": integration_request,
			"status": status,
			"event_type": (payload or {}).get("event") or (payload or {}).get("type") or "",
			"raw_payload": frappe.as_json(payload) if payload is not None else "",
			"error_message": error_message or "",
		}
	)
	log.insert(ignore_permissions=True)
	# commit immediately so the record survives even if processing crashes the worker
	frappe.db.commit()  # nosemgrep
	return log


def update_log(log, **values):
	frappe.db.set_value("Paystack Payment Log", log.name, values)
	log.reload()
