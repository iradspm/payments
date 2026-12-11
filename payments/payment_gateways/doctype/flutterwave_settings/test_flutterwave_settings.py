# Copyright (c) 2026, Frappe Technologies and contributors
# See license.txt

import hashlib
import hmac
from json import dumps
from unittest.mock import Mock, patch

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_customer
from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

from payments.payment_gateways.flutterwave.webhook import flutterwave_webhook
from payments.tests.utils import PaymentsTestSuite

WEBHOOK_SECRET = "_test_webhook_secret"
TEST_CUSTOMER = "_Test Customer KES FW"


class TestFlutterwaveSettings(PaymentsTestSuite):
	def setUp(self):
		self._test_prs = []
		# the settings on_update commits, so the derived rows are removed explicitly
		# in tearDown rather than relying on the per-test rollback
		create_flutterwave_settings(payment_gateway_name="_Test", company="ChapChap")
		create_customer(TEST_CUSTOMER, "KES")

	def tearDown(self):
		super().tearDown()
		self._cleanup_settlement_artifacts()
		frappe.db.sql("delete from `tabIntegration Request` where integration_request_service = 'Flutterwave'")
		frappe.db.sql("delete from `tabFlutterwave Payment Log`")
		# delete only this module's settings - a blanket wipe would orphan the site's
		# real gateways, whose account rows then hijack gateway resolution
		for name in ("_Test",):
			if frappe.db.exists("Flutterwave Settings", name):
				frappe.delete_doc("Flutterwave Settings", name, ignore_permissions=True)
			gateway = f"Flutterwave-{name}"
			frappe.db.delete("Payment Gateway Account", {"parent": gateway})
			frappe.db.delete("Payment Gateway", gateway)
			frappe.db.delete("Mode of Payment", {"mode_of_payment": gateway})
			frappe.db.delete("Mode of Payment Account", {"parent": gateway})
		if frappe.db.exists("Customer", TEST_CUSTOMER):
			try:
				frappe.delete_doc("Customer", TEST_CUSTOMER, ignore_permissions=True)
			except frappe.LinkExistsError:
				pass
		frappe.db.commit()

	def _cleanup_settlement_artifacts(self):
		# best-effort: cancel a booked Payment Entry first (a live PE trips the PR's
		# cancel guard), then the PR. A PE with GL entries cannot be deleted, so the
		# cancelled record is the tombstone - only this module's PRs are touched
		for pr_name in self._test_prs:
			if not frappe.db.exists("Payment Request", pr_name):
				continue
			for pe_name in frappe.get_all(
				"Payment Entry", filters={"remarks": ["like", f"%{pr_name}%"]}, pluck="name"
			):
				try:
					frappe.get_doc("Payment Entry", pe_name).cancel()
				except Exception:
					pass
			try:
				pr = frappe.get_doc("Payment Request", pr_name)
				if pr.docstatus == 1:
					pr.cancel()
			except Exception:
				pass

	def test_creation_of_gateway_artifacts(self):
		self.assertTrue(frappe.db.exists("Payment Gateway", "Flutterwave-_Test"))
		self.assertTrue(
			frappe.db.exists(
				"Payment Gateway Account",
				{"parent": "Flutterwave-_Test", "company": "ChapChap", "payment_channel": "Email"},
			)
		)
		mode = frappe.get_doc("Mode of Payment", "Flutterwave-_Test")
		self.assertEqual(mode.type, "General")
		self.assertTrue(any(row.company == "ChapChap" for row in mode.accounts))

	def test_get_payment_url_creates_checkout(self):
		with patch(
			"payments.payment_gateways.doctype.flutterwave_settings.flutterwave_settings.FlutterwaveConnector"
		) as mock_connector:
			mock_connector.return_value.create_payment.return_value = {
				"link": "https://checkout.flutterwave.com/hosted/abc123",
				"tx_ref": "ir-name",
			}
			url = frappe.get_doc("Flutterwave Settings", "_Test").get_payment_url(
				amount=100,
				currency="KES",
				title="Test payment",
				description="Unit test",
				reference_doctype="Sales Invoice",
				reference_docname="ACC-SINV-2026-00001",
				payer_email="buyer@example.com",
				payer_name="Test Buyer",
			)

		self.assertEqual(url, "https://checkout.flutterwave.com/hosted/abc123")
		# the tx_ref sent to Flutterwave is the Integration Request's name, so the
		# webhook can resolve straight back to the request
		kwargs = mock_connector.return_value.create_payment.call_args.kwargs
		ir = frappe.get_doc("Integration Request", kwargs["tx_ref"])
		self.assertEqual(ir.integration_request_service, "Flutterwave")
		self.assertEqual(ir.reference_doctype, "Sales Invoice")
		self.assertEqual(kwargs["amount"], 100)
		self.assertEqual(kwargs["currency"], "KES")

	def test_get_payment_url_rejects_unsupported_currency(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Flutterwave Settings", "_Test").get_payment_url(
				amount=100, currency="USD", reference_doctype="Sales Invoice", reference_docname="x"
			)

	@patch(
		"payments.payment_gateways.doctype.flutterwave_settings.flutterwave_settings.FlutterwaveConnector"
	)
	def test_webhook_settles_sales_invoice_payment(self, mock_connector):
		si, pr, ir = self._create_pr_with_checkout(mock_connector)
		# ERPNext's set_payment_request_url ran the gateway's get_payment_url on save,
		# so the request already carries the hosted checkout link
		self.assertTrue(pr.payment_url)

		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"tx_ref": ir.name,
			"status": "successful",
			"amount": 100,
			"currency": "KES",
		}

		result = _deliver_webhook(ir, amount=100, status="successful")
		self.assertEqual(result["processing"], "Processed")

		pr.reload()
		self.assertEqual(pr.status, "Paid")
		si.reload()
		self.assertEqual(si.status, "Paid")

		ir.reload()
		self.assertEqual(ir.status, "Completed")

	@patch(
		"payments.payment_gateways.doctype.flutterwave_settings.flutterwave_settings.FlutterwaveConnector"
	)
	def test_webhook_replay_after_settlement_is_a_noop(self, mock_connector):
		_, _, ir = self._create_pr_with_checkout(mock_connector)

		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"tx_ref": ir.name,
			"status": "successful",
			"amount": 100,
			"currency": "KES",
		}

		_deliver_webhook(ir, amount=100, status="successful")
		# the redelivered webhook must not re-run settlement
		_deliver_webhook(ir, amount=100, status="successful")
		self.assertEqual(mock_connector.return_value.verify_transaction.call_count, 1)

	@patch(
		"payments.payment_gateways.doctype.flutterwave_settings.flutterwave_settings.FlutterwaveConnector"
	)
	def test_webhook_fails_request_on_terminal_failure(self, mock_connector):
		_, pr, ir = self._create_pr_with_checkout(mock_connector)

		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"tx_ref": ir.name,
			"status": "failed",
			"amount": 100,
			"currency": "KES",
		}

		_deliver_webhook(ir, amount=100, status="failed")
		ir.reload()
		self.assertEqual(ir.status, "Failed")
		pr.reload()
		self.assertNotEqual(pr.status, "Paid")

	@patch(
		"payments.payment_gateways.doctype.flutterwave_settings.flutterwave_settings.FlutterwaveConnector"
	)
	def test_webhook_leaves_request_alone_on_inflight_status(self, mock_connector):
		_, _, ir = self._create_pr_with_checkout(mock_connector)

		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"tx_ref": ir.name,
			"status": "pending",
			"amount": 100,
			"currency": "KES",
		}

		_deliver_webhook(ir, amount=100, status="pending")
		ir.reload()
		self.assertEqual(ir.status, "Queued")

	def test_webhook_with_bad_signature_is_rejected(self):
		payload = dumps({"event": "charge.completed", "data": {"id": 1, "tx_ref": "nonexistent"}})
		result = _post_webhook(payload, signature="deadbeef")
		self.assertEqual(result["processing"], "Rejected")
		logs = frappe.get_all("Flutterwave Payment Log", filters={"status": "Rejected"}, pluck="name")
		self.assertTrue(logs)

	def test_webhook_without_signature_is_rejected(self):
		payload = dumps({"event": "charge.completed", "data": {"id": 1, "tx_ref": "nonexistent"}})
		result = _post_webhook(payload, signature="")
		self.assertEqual(result["processing"], "Rejected")

	def test_on_trash_removes_derived_rows(self):
		frappe.delete_doc("Flutterwave Settings", "_Test", ignore_permissions=True)
		self.assertFalse(frappe.db.exists("Payment Gateway", "Flutterwave-_Test"))
		self.assertFalse(frappe.db.exists("Payment Gateway Account", {"parent": "Flutterwave-_Test"}))
		# re-create for tearDown's cleanup pass
		create_flutterwave_settings(payment_gateway_name="_Test", company="ChapChap")

	def _create_pr_with_checkout(self, mock_connector):
		"""Create a Sales Invoice + Payment Request on the Flutterwave gateway.

		Saving the PR natively calls the gateway's get_payment_url (ERPNext's
		set_payment_request_url), which records the checkout Integration Request -
		its name is the tx_ref the webhook comes back with.
		"""
		mock_connector.return_value.create_payment.return_value = {
			"link": "https://checkout.flutterwave.com/hosted/test",
		}
		si = create_sales_invoice(
			qty=1,
			rate=100,
			company="ChapChap",
			customer=TEST_CUSTOMER,
			currency="KES",
			debit_to="Debtors - ChapChap",
			income_account="Sales - ChapChap",
			cost_center="Main - ChapChap",
		)
		pr = make_payment_request(
			dt="Sales Invoice",
			dn=si.name,
			mute_email=1,
			submit_doc=1,
			return_doc=1,
			payment_gateway="Flutterwave-_Test",
		)
		self._test_prs.append(pr.name)
		ir = frappe.get_last_doc("Integration Request", {"integration_request_service": "Flutterwave"})
		return si, pr, ir


def create_flutterwave_settings(payment_gateway_name="_Test", company="ChapChap"):
	if frappe.db.exists("Flutterwave Settings", payment_gateway_name):
		return frappe.get_doc("Flutterwave Settings", payment_gateway_name)

	doc = frappe.get_doc(
		{
			"doctype": "Flutterwave Settings",
			"payment_gateway_name": payment_gateway_name,
			"company": company,
			"secret_key": "FLWSECK-TEST-0000000000000000000000000000000",
			"webhook_secret_hash": WEBHOOK_SECRET,
			"sandbox": 1,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc


def _deliver_webhook(ir, amount, status):
	payload = dumps(
		{
			"event": "charge.completed" if status == "successful" else "charge.failed",
			"data": {
				"id": 12345,
				"tx_ref": ir.name,
				"status": status,
				"amount": amount,
				"currency": "KES",
			},
		}
	)
	body = payload.encode("utf-8")
	signature = hmac.new(WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
	return _post_webhook(payload, signature=signature)


def _post_webhook(payload, signature):
	# the receiver reads the raw body and the Signature header off frappe.request -
	# bind a mock request so the handler sees exactly what Flutterwave would send
	mock_request = Mock()
	mock_request.get_data.return_value = payload.encode("utf-8")
	mock_request.headers = {"Signature": signature}
	with patch.object(frappe, "request", mock_request):
		frappe.local.message_log = []
		return flutterwave_webhook()
