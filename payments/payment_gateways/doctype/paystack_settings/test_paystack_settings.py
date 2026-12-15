# Copyright (c) 2026, Frappe Technologies and contributors
# See license.txt

import hashlib
import hmac
from json import dumps, loads
from unittest.mock import Mock, patch

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_customer
from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

from payments.payment_gateways.paystack.webhook import paystack_webhook
from payments.tests.utils import PaymentsTestSuite

TEST_CUSTOMER = "_Test Customer KES PS"
# Paystack signs webhooks with the account's own secret key - the test settings use
# this as the secret key, so deliveries are signed with the same value
TEST_SECRET_KEY = "_test_paystack_secret"
# Paystack assigns its own transaction reference and the webhook carries it in
# data.reference - not the ref we sent, which is why resolution goes via metadata
TEST_PAYSTACK_REFERENCE = "T1234567890"


class TestPaystackSettings(PaymentsTestSuite):
	def setUp(self):
		self.test_prs = []
		# a leftover settings doc would skip on_update and leave stale gateway rows -
		# always recreate so every test starts from the full artifact set
		if frappe.db.exists("Paystack Settings", "_Test"):
			frappe.delete_doc("Paystack Settings", "_Test", ignore_permissions=True)
		# the settings on_update commits, so the derived rows are removed explicitly
		# in tearDown rather than relying on the per-test rollback
		create_paystack_settings(payment_gateway_name="_Test", company="ChapChap")
		if frappe.db.exists("Customer", TEST_CUSTOMER):
			# a link-blocked tombstone from an earlier run - re-enable for the SI below
			frappe.db.set_value("Customer", TEST_CUSTOMER, "disabled", 0)
		else:
			create_customer(TEST_CUSTOMER, "KES")

	def tearDown(self):
		super().tearDown()
		self.cleanup_settlement_artifacts()
		frappe.db.sql("delete from `tabIntegration Request` where integration_request_service = 'Paystack'")
		frappe.db.sql("delete from `tabPaystack Payment Log`")
		# delete only this module's settings - a blanket wipe would orphan the site's
		# real gateways, whose account rows then hijack gateway resolution
		for name in ("_Test",):
			if frappe.db.exists("Paystack Settings", name):
				frappe.delete_doc("Paystack Settings", name, ignore_permissions=True)
			gateway = f"Paystack-{name}"
			frappe.db.delete("Payment Gateway Account", {"parent": gateway})
			frappe.db.delete("Payment Gateway", gateway)
			frappe.db.delete("Mode of Payment", {"mode_of_payment": gateway})
			frappe.db.delete("Mode of Payment Account", {"parent": gateway})
		self.cleanup_bank_account("ChapChap")
		if frappe.db.exists("Customer", TEST_CUSTOMER):
			try:
				frappe.delete_doc("Customer", TEST_CUSTOMER, ignore_permissions=True)
			except frappe.LinkExistsError:
				pass
		frappe.db.commit()

	def cleanup_bank_account(self, company):
		# the payment_gateway_enabled hook creates a "{gateway} - {company}" bank
		# account that survives the rollback; settled tests post GL entries to it,
		# which block deletion. The tombstone must stay ENABLED: a disabled account
		# fails create_mode_of_payment's validation when the next run re-creates
		# the settings, so "leave it enabled" is the only safe fallback here.
		for acct in frappe.get_all(
			"Account", {"account_name": ("like", "Paystack-%"), "company": company}, pluck="name"
		):
			try:
				frappe.delete_doc("Account", acct, ignore_permissions=True)
			except Exception:
				frappe.db.set_value("Account", acct, "disabled", 0)

	def cleanup_settlement_artifacts(self):
		# best-effort: cancel a booked Payment Entry first (a live PE trips the PR's
		# cancel guard), then the PR. A PE with GL entries cannot be deleted, so the
		# cancelled record is the tombstone - only this module's PRs are touched
		for pr_name in self.test_prs:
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
		self.assertTrue(frappe.db.exists("Payment Gateway", "Paystack-_Test"))
		self.assertTrue(
			frappe.db.exists(
				"Payment Gateway Account",
				{"parent": "Paystack-_Test", "company": "ChapChap", "payment_channel": "Email"},
			)
		)
		mode = frappe.get_doc("Mode of Payment", "Paystack-_Test")
		# Phone is what lets ERPNext size a Payment Request off a POS Invoice payment row
		self.assertEqual(mode.type, "Phone")
		self.assertTrue(any(row.company == "ChapChap" for row in mode.accounts))
		# the settings carry the exact webhook URL to paste into the Paystack dashboard
		self.assertTrue(
			frappe.get_doc("Paystack Settings", "_Test").webhook_url.endswith(
				"/api/method/payments.payment_gateways.paystack.webhook.paystack_webhook"
			)
		)

	def test_get_payment_url_creates_checkout(self):
		with patch(
			"payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector"
		) as mock_connector:
			mock_connector.return_value.initialize_transaction.return_value = {
				"authorization_url": "https://checkout.paystack.com/abc123",
				"reference": "ir-name",
			}
			url = frappe.get_doc("Paystack Settings", "_Test").get_payment_url(
				amount=100,
				currency="KES",
				title="Test payment",
				description="Unit test",
				reference_doctype="Sales Invoice",
				reference_docname="ACC-SINV-2026-00001",
				payer_email="buyer@example.com",
				payer_name="Test Buyer",
			)

		self.assertEqual(url, "https://checkout.paystack.com/abc123")
		# the ref sent to Paystack is the Integration Request's name, so the
		# webhook can resolve straight back to the request; amounts leave the
		# settings in major units - the connector owns the subunit conversion
		kwargs = mock_connector.return_value.initialize_transaction.call_args.kwargs
		ir = frappe.get_doc("Integration Request", kwargs["reference"])
		self.assertEqual(ir.integration_request_service, "Paystack")
		self.assertEqual(ir.reference_doctype, "Sales Invoice")
		self.assertEqual(kwargs["amount"], 100)
		self.assertEqual(kwargs["currency"], "KES")

	def test_get_payment_url_returns_inline_page_when_public_key_set(self):
		doc = frappe.get_doc("Paystack Settings", "_Test")
		doc.public_key = "pk_test_123"
		doc.base_url = "https://pay.example.com"
		doc.save()

		with patch(
			"payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector"
		) as mock_connector:
			url = doc.get_payment_url(
				amount=100,
				currency="KES",
				title="Test payment",
				description="Unit test",
				reference_doctype="Sales Invoice",
				reference_docname="ACC-SINV-2026-00001",
				payer_email="buyer@example.com",
				payer_name="Test Buyer",
			)

		# the hosted initialize endpoint is never called - the checkout page
		# initializes the transaction in the browser with the public key
		mock_connector.assert_not_called()
		self.assertTrue(url.startswith("https://pay.example.com/paystack_checkout?token="))
		token = url.split("token=")[1]
		ir = frappe.get_doc("Integration Request", token)
		self.assertEqual(ir.integration_request_service, "Paystack")
		# the checkout page resolves the gateway from the request data
		self.assertEqual(loads(ir.data)["paystack_settings"], "_Test")

	def test_checkout_page_context_is_ready_for_a_live_request(self):
		from payments.templates.pages import paystack_checkout

		token = self.create_inline_checkout_request()
		context = self.render_page_context(paystack_checkout, token)

		self.assertEqual(context.state, "ready")
		self.assertEqual(context.public_key, "pk_test_123")
		self.assertEqual(context.currency, "KES")
		# Paystack charges in the currency's subunit - KES 100 is 10000
		self.assertEqual(context.amount_subunit, 10000)
		self.assertEqual(context.amount_display, "KES 100.00")
		self.assertEqual(context.token, token)

	def test_checkout_page_state_follows_the_request_status(self):
		from payments.templates.pages import paystack_checkout

		token = self.create_inline_checkout_request()
		states = {
			"Completed": "paid",
			"Cancelled": "closed",
			"Failed": "closed",
		}
		for ir_status, expected in states.items():
			frappe.db.set_value("Integration Request", token, "status", ir_status)
			context = self.render_page_context(paystack_checkout, token)
			self.assertEqual(context.state, expected, ir_status)

	def test_checkout_page_refuses_a_cancelled_payment_request(self):
		# the POS retry rule cancels the Payment Request while its Integration
		# Request can still sit Queued - the page must follow the request's own status
		from payments.templates.pages import paystack_checkout

		doc = frappe.get_doc("Paystack Settings", "_Test")
		doc.public_key = "pk_test_123"
		doc.save()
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
			payment_gateway="Paystack-_Test",
		)
		self.test_prs.append(pr.name)
		self.assertIn("/paystack_checkout?token=", pr.payment_url)
		pr.cancel()

		ir = frappe.get_last_doc("Integration Request", {"integration_request_service": "Paystack"})
		self.assertEqual(ir.status, "Queued")
		context = self.render_page_context(paystack_checkout, ir.name)
		self.assertEqual(context.state, "closed")

	def render_page_context(self, page_module, token):
		old_form_dict = getattr(frappe.local, "form_dict", None)
		frappe.local.form_dict = frappe._dict({"token": token})
		try:
			context = frappe._dict()
			page_module.get_context(context)
			return context
		finally:
			frappe.local.form_dict = old_form_dict

	def create_inline_checkout_request(self, amount=100):
		doc = frappe.get_doc("Paystack Settings", "_Test")
		doc.public_key = "pk_test_123"
		doc.base_url = "https://pay.example.com"
		doc.save()
		# reference_docname is a dynamic link Frappe validates must exist, and
		# validate_payment rejects a reference that resolves to a Paid Payment
		# Request - a submitted (unpaid) Sales Invoice satisfies both
		si = create_sales_invoice(
			qty=1,
			rate=amount,
			company="ChapChap",
			customer=TEST_CUSTOMER,
			currency="KES",
			debit_to="Debtors - ChapChap",
			income_account="Sales - ChapChap",
			cost_center="Main - ChapChap",
		)
		url = doc.get_payment_url(
			amount=amount,
			currency="KES",
			title="ChapChap",
			description="Invoice payment",
			reference_doctype="Sales Invoice",
			reference_docname=si.name,
			payer_email="buyer@example.com",
			payer_name="Test Buyer",
		)
		return url.split("token=")[1]

	def test_get_payment_url_rejects_unsupported_currency(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Paystack Settings", "_Test").get_payment_url(
				amount=100, currency="USD", reference_doctype="Sales Invoice", reference_docname="x"
			)

	def test_base_url_overrides_webhook_url(self):
		doc = frappe.get_doc("Paystack Settings", "_Test")
		doc.base_url = "https://pay.example.com/"
		doc.save()
		self.assertEqual(
			doc.webhook_url,
			"https://pay.example.com/api/method/payments.payment_gateways.paystack.webhook.paystack_webhook",
		)

	def test_base_url_overrides_checkout_callback(self):
		doc = frappe.get_doc("Paystack Settings", "_Test")
		doc.base_url = "https://pay.example.com"
		doc.save()
		with patch(
			"payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector"
		) as mock_connector:
			mock_connector.return_value.initialize_transaction.return_value = {
				"authorization_url": "https://checkout.paystack.com/abc123",
			}
			doc.get_payment_url(
				amount=100,
				currency="KES",
				reference_doctype="Sales Invoice",
				reference_docname="ACC-SINV-2026-00001",
				payer_email="buyer@example.com",
			)

		kwargs = mock_connector.return_value.initialize_transaction.call_args.kwargs
		self.assertTrue(kwargs["callback_url"].startswith("https://pay.example.com/payment-success"))

	def test_initialize_sends_subunit_amount(self):
		# Paystack charges in the currency's subunit - KES 100 must cross the wire as 10000
		with patch("payments.payment_gateways.paystack.connection.make_post_request") as mock_post:
			mock_post.return_value = {
				"status": True,
				"message": "Hosted Page initialized",
				"data": {"authorization_url": "https://checkout.paystack.com/x", "reference": "r1"},
			}
			from payments.payment_gateways.paystack.connection import PaystackConnector

			PaystackConnector(TEST_SECRET_KEY).initialize_transaction(
				reference="r1", amount=100, currency="KES", customer_email="buyer@example.com"
			)

		payload = mock_post.call_args.kwargs["json"]
		self.assertEqual(payload["amount"], 10000)
		self.assertEqual(payload["ref"], "r1")
		self.assertEqual(payload["currency"], "KES")
		# the IR name travels in the metadata so the webhook can resolve the request
		self.assertEqual(payload["metadata"]["integration_request"], "r1")

	@patch(
		"payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector"
	)
	def test_webhook_settles_sales_invoice_payment(self, mock_connector):
		si, pr, ir = self.create_pr_with_checkout(mock_connector)
		# ERPNext's set_payment_request_url ran the gateway's get_payment_url on save,
		# so the request already carries the hosted checkout link
		self.assertTrue(pr.payment_url)

		# verify amounts are in subunits: KES 100 comes back as 10000
		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"reference": TEST_PAYSTACK_REFERENCE,
			"status": "success",
			"amount": 10000,
			"currency": "KES",
		}

		result = deliver_webhook(ir, amount=10000, status="success")
		self.assertEqual(result["processing"], "Processed")

		pr.reload()
		self.assertEqual(pr.status, "Paid")
		si.reload()
		self.assertEqual(si.status, "Paid")

		ir.reload()
		self.assertEqual(ir.status, "Completed")

	@patch(
		"payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector"
	)
	def test_webhook_replay_after_settlement_is_a_noop(self, mock_connector):
		_, _, ir = self.create_pr_with_checkout(mock_connector)

		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"reference": TEST_PAYSTACK_REFERENCE,
			"status": "success",
			"amount": 10000,
			"currency": "KES",
		}

		deliver_webhook(ir, amount=10000, status="success")
		# the redelivered webhook must not re-run settlement
		deliver_webhook(ir, amount=10000, status="success")
		self.assertEqual(mock_connector.return_value.verify_transaction.call_count, 1)

	@patch(
		"payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector"
	)
	def test_webhook_fails_request_on_terminal_failure(self, mock_connector):
		_, pr, ir = self.create_pr_with_checkout(mock_connector)

		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"reference": TEST_PAYSTACK_REFERENCE,
			"status": "failed",
			"amount": 10000,
			"currency": "KES",
		}

		deliver_webhook(ir, amount=10000, status="failed")
		ir.reload()
		self.assertEqual(ir.status, "Failed")
		pr.reload()
		self.assertNotEqual(pr.status, "Paid")

	@patch(
		"payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector"
	)
	def test_webhook_leaves_request_alone_on_inflight_status(self, mock_connector):
		_, _, ir = self.create_pr_with_checkout(mock_connector)

		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"reference": TEST_PAYSTACK_REFERENCE,
			"status": "pending",
			"amount": 10000,
			"currency": "KES",
		}

		deliver_webhook(ir, amount=10000, status="pending")
		ir.reload()
		self.assertEqual(ir.status, "Queued")

	@patch(
		"payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector"
	)
	def test_webhook_rejects_subunit_amount_mismatch(self, mock_connector):
		# a verified amount in major units (100 instead of 10000 subunits) must not settle
		_, _, ir = self.create_pr_with_checkout(mock_connector)

		mock_connector.return_value.verify_transaction.return_value = {
			"id": 12345,
			"reference": TEST_PAYSTACK_REFERENCE,
			"status": "success",
			"amount": 100,
			"currency": "KES",
		}

		result = deliver_webhook(ir, amount=100, status="success")
		self.assertEqual(result["processing"], "Failed")
		ir.reload()
		self.assertEqual(ir.status, "Queued")

	def test_webhook_with_bad_signature_is_rejected(self):
		payload = dumps({"event": "charge.success", "data": {"id": 1, "reference": "nonexistent"}})
		result = post_webhook(payload, signature="deadbeef")
		self.assertEqual(result["processing"], "Rejected")
		logs = frappe.get_all("Paystack Payment Log", filters={"status": "Rejected"}, pluck="name")
		self.assertTrue(logs)

	def test_webhook_without_signature_is_rejected(self):
		payload = dumps({"event": "charge.success", "data": {"id": 1, "reference": "nonexistent"}})
		result = post_webhook(payload, signature="")
		self.assertEqual(result["processing"], "Rejected")

	def test_webhook_accepts_legacy_sha256_signature(self):
		# the HMAC-SHA256 variant is also accepted: it proves possession of the
		# same secret and cannot be forged without it
		payload = dumps({"event": "charge.success", "data": {"id": 1, "reference": "nonexistent"}})
		signature = hmac.new(
			TEST_SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
		).hexdigest()
		result = post_webhook(payload, signature=signature)
		self.assertNotEqual(result["processing"], "Rejected")

	def test_webhook_accepts_paystack_signature_header(self):
		# Paystack is transitioning x-paystack-signature over to Paystack-Signature
		payload = dumps({"event": "charge.success", "data": {"id": 1, "reference": "nonexistent"}})
		signature = hmac.new(
			TEST_SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha512
		).hexdigest()
		result = post_webhook(payload, signature=signature, header_name="Paystack-Signature")
		self.assertNotEqual(result["processing"], "Rejected")

	def test_on_trash_removes_derived_rows(self):
		frappe.delete_doc("Paystack Settings", "_Test", ignore_permissions=True)
		self.assertFalse(frappe.db.exists("Payment Gateway", "Paystack-_Test"))
		self.assertFalse(frappe.db.exists("Payment Gateway Account", {"parent": "Paystack-_Test"}))
		# re-create for tearDown's cleanup pass
		create_paystack_settings(payment_gateway_name="_Test", company="ChapChap")

	def create_pr_with_checkout(self, mock_connector):
		mock_connector.return_value.initialize_transaction.return_value = {
			"authorization_url": "https://checkout.paystack.com/test",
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
			payment_gateway="Paystack-_Test",
		)
		self.test_prs.append(pr.name)
		ir = frappe.get_last_doc("Integration Request", {"integration_request_service": "Paystack"})
		return si, pr, ir


def create_paystack_settings(payment_gateway_name="_Test", company="ChapChap"):
	if frappe.db.exists("Paystack Settings", payment_gateway_name):
		return frappe.get_doc("Paystack Settings", payment_gateway_name)

	doc = frappe.get_doc(
		{
			"doctype": "Paystack Settings",
			"payment_gateway_name": payment_gateway_name,
			"company": company,
			"secret_key": TEST_SECRET_KEY,
			"sandbox": 1,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc


def deliver_webhook(ir, amount, status):
	payload = dumps(
		{
			"event": "charge.success" if status == "success" else "charge.failed",
			"data": {
				"id": 12345,
				"reference": TEST_PAYSTACK_REFERENCE,
				"status": status,
				"amount": amount,
				"currency": "KES",
				"metadata": {"integration_request": ir.name},
			},
		}
	)
	body = payload.encode("utf-8")
	# Paystack signs with HMAC-SHA512 keyed with the account's own secret key -
	# no separate webhook hash
	signature = hmac.new(TEST_SECRET_KEY.encode("utf-8"), body, hashlib.sha512).hexdigest()
	return post_webhook(payload, signature=signature)


def post_webhook(payload, signature, header_name="x-paystack-signature"):
	# the receiver reads the raw body and the signature header off frappe.request -
	# bind a mock request so the handler sees exactly what Paystack would send
	mock_request = Mock()
	mock_request.get_data.return_value = payload.encode("utf-8")
	mock_request.headers = {header_name: signature}
	with patch.object(frappe, "request", mock_request):
		frappe.local.message_log = []
		return paystack_webhook()
