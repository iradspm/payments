# Copyright (c) 2026, Frappe Technologies and contributors
# See license.txt

# Tests for the Paystack POS-counter QR flow and the consumer REST API surface.
#
# The gateway calls are mocked at the connector boundary - these tests exercise the
# plumbing (Payment Request creation, checkout_url population, QR rendering, the POS
# realtime event, and the REST request/response shapes), not Paystack's live API.

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_customer
from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

from payments.payment_gateways.doctype.paystack_settings.test_paystack_settings import (
	create_paystack_settings,
)
from payments.payment_gateways.paystack import pos as paystack_pos
from payments.tests.utils import PaymentsTestSuite

TEST_CUSTOMER = "_Test Customer KES PSPos"


class TestPaystackPosAndApi(PaymentsTestSuite):
	def setUp(self):
		self.test_prs = []
		self._backup_pos_profiles()
		if frappe.db.exists("Paystack Settings", "_Test"):
			frappe.delete_doc("Paystack Settings", "_Test", ignore_permissions=True)
		create_paystack_settings(payment_gateway_name="_Test", company="ChapChap")
		if frappe.db.exists("Customer", TEST_CUSTOMER):
			frappe.db.set_value("Customer", TEST_CUSTOMER, "disabled", 0)
		else:
			create_customer(TEST_CUSTOMER, "KES")
		self.pos_profile = make_pos_profile(
			company="ChapChap",
			cost_center="Main - ChapChap",
			currency="KES",
			expense_account="Cost of Goods Sold - ChapChap",
			income_account="Sales - ChapChap",
			selling_price_list="Standard Selling",
			warehouse="Stores - ChapChap",
			write_off_account="Write Off - ChapChap",
			write_off_cost_center="Main - ChapChap",
		)

	def tearDown(self):
		super().tearDown()
		# the POS tests open a POS Opening Entry; clear this module's own so a re-run
		# never trips the "cashier assigned to another POS" guard
		for x in frappe.db.get_all("POS Opening Entry", {"pos_profile": self.pos_profile.name}):
			try:
				frappe.get_doc("POS Opening Entry", x.name).cancel().delete()
			except Exception:
				pass
		self._restore_pos_profiles()
		frappe.db.sql("delete from `tabIntegration Request` where integration_request_service = 'Paystack'")
		frappe.db.sql("delete from `tabPaystack Payment Log`")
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
		for acct in frappe.get_all(
			"Account", {"account_name": ("like", "Paystack-%"), "company": company}, pluck="name"
		):
			try:
				frappe.delete_doc("Account", acct, ignore_permissions=True)
			except Exception:
				frappe.db.set_value("Account", acct, "disabled", 0)

	def _backup_pos_profiles(self):
		self._pos_profile_backup = {
			doctype: [
				{"doctype": doctype, **row}
				for row in frappe.db.get_all(doctype, fields=["*"], order_by="creation")
			]
			for doctype in ("POS Profile", "POS Payment Method")
		}

	def _restore_pos_profiles(self):
		backup = getattr(self, "_pos_profile_backup", None)
		if not backup:
			return
		frappe.db.delete("POS Payment Method")
		frappe.db.delete("POS Profile")
		for doctype in ("POS Profile", "POS Payment Method"):
			for row in backup[doctype]:
				# db_insert writes the row as-is, skipping the ORM validation that
				# re-inserting a real profile would otherwise trip
				frappe.get_doc(row).db_insert(ignore_if_duplicate=True)
		frappe.db.commit()

	def _paystack_account(self):
		return frappe.db.get_value("Payment Gateway Account", {"parent": "Paystack-_Test"}, "payment_account")

	def _make_pos_invoice(self, amount=100):
		create_opening_entry(self.pos_profile, frappe.session.user)
		pos_invoice = create_pos_invoice(
			item="_Test Item",
			customer=TEST_CUSTOMER,
			debit_to="Debtors - ChapChap",
			warehouse="Stores - ChapChap",
			cost_center="Main - ChapChap",
			company="ChapChap",
			income_account="Sales - ChapChap",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - ChapChap",
			expense_account="Cost of Goods Sold - ChapChap",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments",
			{"mode_of_payment": "Paystack-_Test", "account": self._paystack_account(), "amount": amount},
		)
		pos_invoice.currency = "KES"
		pos_invoice.save()
		return pos_invoice

	@patch("payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector")
	def test_create_pos_checkout_returns_checkout_url(self, mock_connector):
		mock_connector.return_value.initialize_transaction.return_value = {
			"authorization_url": "https://checkout.paystack.com/pos-test",
		}
		pos_invoice = self._make_pos_invoice()
		result = paystack_pos.create_pos_checkout(pos_invoice.name, "Paystack-_Test")

		self.assertFalse(result["reused_existing"])
		self.assertTrue(result["checkout_url"].startswith("https://checkout.paystack.com/"))
		self.assertEqual(result["currency"], "KES")
		self.test_prs.append(result["payment_request"])
		# the Payment Request is submitted and carries the Paystack gateway
		pr = frappe.get_doc("Payment Request", result["payment_request"])
		self.assertEqual(pr.payment_gateway, "Paystack-_Test")
		self.assertEqual(pr.status, "Requested")

	@patch("payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector")
	def test_create_pos_checkout_reuses_live_request(self, mock_connector):
		mock_connector.return_value.initialize_transaction.return_value = {
			"authorization_url": "https://checkout.paystack.com/pos-reuse",
		}
		pos_invoice = self._make_pos_invoice()
		first = paystack_pos.create_pos_checkout(pos_invoice.name, "Paystack-_Test")
		self.test_prs.append(first["payment_request"])

		# a second call while the first is still Requested reuses it, never stacks
		second = paystack_pos.create_pos_checkout(pos_invoice.name, "Paystack-_Test")
		self.assertTrue(second["reused_existing"])
		self.assertEqual(second["payment_request"], first["payment_request"])

	def test_create_pos_checkout_requires_paystack_mode(self):
		pos_invoice = self._make_pos_invoice()
		with self.assertRaises(frappe.ValidationError):
			paystack_pos.create_pos_checkout(pos_invoice.name, "Cash")

	def test_get_checkout_qr_renders_svg(self):
		result = paystack_pos.get_checkout_qr("https://checkout.paystack.com/abc")
		self.assertIn("<svg", result["qr_svg"])
		self.assertEqual(result["checkout_url"], "https://checkout.paystack.com/abc")

	@patch("payments.payment_gateways.doctype.paystack_settings.paystack_settings.PaystackConnector")
	def test_settlement_publishes_pos_realtime_event(self, mock_connector):
		# a settled Paystack payment against a POS Invoice must fire the realtime event
		# the counter screen listens on
		mock_connector.return_value.initialize_transaction.return_value = {
			"authorization_url": "https://checkout.paystack.com/pos-event",
		}
		pos_invoice = self._make_pos_invoice()
		result = paystack_pos.create_pos_checkout(pos_invoice.name, "Paystack-_Test")
		self.test_prs.append(result["payment_request"])

		published = []

		def capture(event, **kwargs):
			published.append((event, kwargs))

		from payments.payment_gateways.doctype.paystack_settings import paystack_settings as ps
		from payments.payment_gateways.paystack.webhook import paystack_webhook as wh

		# drive the settlement through the webhook with a mocked verify
		mock_connector.return_value.verify_transaction.return_value = {
			"id": 1,
			"reference": "TPOS123",
			"status": "success",
			"amount": 10000,
			"currency": "KES",
		}
		ir = frappe.get_last_doc("Integration Request", {"integration_request_service": "Paystack"})

		with patch.object(ps.frappe, "publish_realtime", side_effect=capture):
			# settle via the verified path directly (the webhook needs a signed body)
			ps.settle_webhook_event(
				frappe.get_doc("Paystack Settings", "_Test"),
				{
					"event": "charge.success",
					"data": {
						"id": 1,
						"reference": "TPOS123",
						"status": "success",
						"amount": 10000,
						"currency": "KES",
						"metadata": {"integration_request": ir.name},
					},
				},
			)

		events = [name for name, _ in published if name == "process_paystack_payment"]
		self.assertTrue(events, "settlement must publish process_paystack_payment for a POS Invoice")

	@patch("payments.payment_gateways.paystack.connection.make_post_request")
	def test_paystack_initiate_payment_creates_checkout(self, mock_post):
		mock_post.return_value = {
			"status": True,
			"message": "Hosted Page initialized",
			"data": {"authorization_url": "https://checkout.paystack.com/rest", "reference": "TREST"},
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
		from payments.api import paystack_initiate_payment

		result = paystack_initiate_payment(reference_name=si.name, gateway="Paystack-_Test")
		self.test_prs.append(result["payment_request"])
		self.assertTrue(result["checkout_url"].startswith("https://checkout.paystack.com/"))
		self.assertEqual(result["currency"], "KES")
		self.assertFalse(result["reused_existing"])

	@patch("payments.payment_gateways.paystack.connection.make_post_request")
	def test_paystack_check_payment_status_is_read_only(self, mock_post):
		mock_post.return_value = {
			"status": True,
			"message": "Hosted Page initialized",
			"data": {"authorization_url": "https://checkout.paystack.com/rest2", "reference": "TREST2"},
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
		from payments.api import paystack_check_payment_status, paystack_initiate_payment

		init = paystack_initiate_payment(reference_name=si.name, gateway="Paystack-_Test")
		self.test_prs.append(init["payment_request"])

		status = paystack_check_payment_status(payment_request=init["payment_request"])
		# read-only: a freshly created request is Requested and never settles on poll
		self.assertEqual(status["status"], "Requested")
		self.assertFalse(status["settled_now"])
