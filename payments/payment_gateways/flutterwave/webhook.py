# For license information, please see license.txt

"""Webhook receiver for Flutterwave card payments.

Flutterwave POSTs payment results here; the URL configured on each dashboard
account is:

    {site}/api/method/payments.payment_gateways.flutterwave.webhook.flutterwave_webhook

Deliveries are authenticated with an HMAC-SHA256 Signature header (see
connection.verify_webhook_signature), logged to a Flutterwave Payment Log tied to
the company of the settings whose secret verified the body, and only then handed
to the settlement logic — the webhook body alone never moves money.
"""

from json import loads

import frappe
from frappe.utils import strip_html

from payments.payment_gateways.doctype.flutterwave_settings.flutterwave_settings import (
	settle_webhook_event,
)
from payments.payment_gateways.flutterwave.connection import verify_webhook_signature


@frappe.whitelist(allow_guest=True, methods=["POST"])
def flutterwave_webhook():
	raw_body = frappe.request.get_data()
	signature = frappe.request.headers.get("Signature") or ""

	settings = verify_webhook_signature(raw_body, signature)
	if not settings:
		# a forged or mis-signed delivery gets no value from repeated attempts;
		# the log keeps the evidence, the 200 stops the retries
		_log_webhook(None, None, "Rejected", error_message="Signature verification failed")
		frappe.local.message_log = []
		return frappe._dict(received=True, processing="Rejected")

	try:
		payload = loads(raw_body)
	except ValueError:
		_log_webhook(settings, None, "Rejected", error_message="Payload is not valid JSON")
		frappe.local.message_log = []
		return frappe._dict(received=True, processing="Rejected")

	log = _log_webhook(settings, payload, "Received")
	try:
		settle_webhook_event(settings, payload)
	except frappe.AuthenticationError as e:
		_update_log(log, status="Rejected", error_message=strip_html(str(e)))
	except Exception as e:
		_update_log(log, status="Failed", error_message=strip_html(str(e)))
	else:
		_update_log(log, status="Processed")

	frappe.local.message_log = []
	return frappe._dict(received=True, callback_log=log.name, processing=log.status)


def _log_webhook(settings, payload, status, error_message=None):
	# the tx_ref we send to Flutterwave is the Integration Request's name, so the
	# payload's tx_ref resolves straight back to the request that started the payment
	data = (payload or {}).get("data") or {}
	tx_ref = data.get("tx_ref")
	integration_request = tx_ref if tx_ref and frappe.db.exists("Integration Request", tx_ref) else None

	log = frappe.get_doc(
		{
			"doctype": "Flutterwave Payment Log",
			"company": settings.company if settings else None,
			"flutterwave_settings": settings.name if settings else None,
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


def _update_log(log, **values):
	frappe.db.set_value("Flutterwave Payment Log", log.name, values)
	log.reload()
