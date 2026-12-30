# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from datetime import timedelta
from json import dumps, loads
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import create_customer
from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
from erpnext.accounts.doctype.pos_invoice.test_pos_invoice import create_pos_invoice
from erpnext.accounts.doctype.pos_opening_entry.test_pos_opening_entry import create_opening_entry
from erpnext.accounts.doctype.pos_profile.test_pos_profile import make_pos_profile
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from frappe.utils import set_request

from payments.callback import mpesa_balance_callback, mpesa_stk_callback
from payments.payment_gateways.doctype.mpesa_settings.mpesa_settings import (
	create_mode_of_payment,
	ensure_pos_profile_for_company,
	ensure_walk_in_customer_for_company,
	generate_stk_push,
	get_account_balance,
	process_balance_info,
	verify_transaction,
)
from payments.tests.utils import PaymentsTestSuite


@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.get_account_balance")
@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.generate_stk_push")
class TestMpesaSettings(PaymentsTestSuite):
	def setUp(self):
		self.enterContext(self.change_settings("Global Defaults", {"default_company": "Wind Power LLC"}))
		self.enterContext(self.change_settings("POS Settings", {"invoice_type": "POS Invoice"}))

		# make_pos_profile() blanket-deletes every POS Profile and POS Payment Method row,
		# so snapshot the site's real profiles first and restore them in tearDown
		self._backup_pos_profiles()

		# create payment gateway in setup
		create_mpesa_settings(payment_gateway_name="_Test")
		create_mpesa_settings(payment_gateway_name="_Account Balance")
		create_mpesa_settings(payment_gateway_name="Payment")

		create_customer("_Test Customer KES", "KES")
		self.pos_profile = make_pos_profile(
			company="Wind Power LLC",
			cost_center="Main - WP",
			currency="USD",
			expense_account="Cost of Goods Sold - WP",
			income_account="Sales - WP",
			selling_price_list="Standard Selling",
			territory="United States",
			warehouse="Stores - WP",
			write_off_account="Write Off - WP",
			write_off_cost_center="Main - WP",
		)

	def _backup_pos_profiles(self):
		# make_pos_profile() blanket-deletes every POS Profile and POS Payment Method row, so
		# snapshot the site's real ones as raw rows and re-insert them in tearDown. Raw rows,
		# not documents: re-inserting through the ORM re-runs ERPNext's payment-method
		# validation, which rejects the backed-up state. get_all(fields=["*"]) omits the
		# doctype key get_doc needs, so stamp it here.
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

	def tearDown(self):
		super().tearDown()
		for x in frappe.db.get_all("POS Opening Entry"):
			try:
				frappe.get_doc("POS Opening Entry", x.name).cancel().delete()
			except frappe.ValidationError:
				# the site may carry live opening entries with unconsolidated
				# invoices - those are not this module's to cancel
				continue
		frappe.db.sql("delete from `tabIntegration Request` where integration_request_service = 'Mpesa'")
		frappe.db.sql("delete from `tabMpesa Callback Log`")
		# delete only this module's settings - a blanket wipe would orphan the site's
		# real gateways, whose account rows then hijack gateway resolution
		for name in (
			"_Test",
			"_Account Balance",
			"Payment",
			"Express",
			"ChapChap KES",
			"_Paybill",
			"_PaybillNoNumber",
			"_ProdNoShortcode",
			"_ProdLegacy",
			"ChapChap PB",
		):
			if frappe.db.exists("Mpesa Settings", name):
				frappe.delete_doc("Mpesa Settings", name, ignore_permissions=True)
			gateway = f"Mpesa-{name}"
			frappe.db.delete("Payment Gateway Account", {"parent": gateway})
			frappe.db.delete("Payment Gateway", gateway)
		# remove the dedicated test paybill (the seeded bank rows are left untouched)
		if frappe.db.exists("Mpesa Paybill", "999999"):
			frappe.delete_doc("Mpesa Paybill", "999999", ignore_permissions=True)
		# mpesa settings adds this pos invoice only field to pos settings, so remove it before
		# the invoice type is restored, else pos settings fails to validate for sales invoice
		frappe.db.delete("POS Field", {"parent": "POS Settings", "fieldname": "request_for_payment"})
		# put back the site's real POS Profiles that make_pos_profile() blanket-deleted
		self._restore_pos_profiles()
		# the walk-in customers are created by Mpesa Settings.on_update, which commits -
		# they survive the per-test rollback, so delete the ones this module created.
		# a customer the site's live POS Profile bills walk-ins to is not this module's
		# to delete - the link check rejects it, and the profile outlives the test
		for company in ("Wind Power LLC", "ChapChap"):
			name = frappe.db.get_value("Customer", {"walk_in_company": company}, "name")
			if name:
				try:
					frappe.delete_doc("Customer", name, ignore_permissions=True)
				except frappe.LinkExistsError:
					continue
		# the customer-creation API test commits its customer too - clean it up by name
		for name in frappe.get_all("Customer", filters={"customer_name": ("like", "_Test Walk In%")}, pluck="name"):
			frappe.delete_doc("Customer", name, ignore_permissions=True)
		frappe.db.commit()

	def test_creation_of_payment_gateway(self, mock_stk_push, mock_get_account_balance):
		mode_of_payment = create_mode_of_payment("Mpesa-_Test", payment_type="Phone")
		self.assertTrue(frappe.db.exists("Payment Gateway Account", {"parent": "Mpesa-_Test"}))
		self.assertEqual(mode_of_payment.type, "Phone")

	def test_walk_in_customer_is_idempotent_per_company(self, mock_stk_push, mock_get_account_balance):
		# setUp's make_pos_profile() blanket-deletes every POS Profile, so recreate the
		# company's M-Pesa profile through the function under test rather than rely on it
		ensure_pos_profile_for_company("Wind Power LLC", "Mpesa-_Test")

		customer = ensure_walk_in_customer_for_company("Wind Power LLC")
		self.assertTrue(customer)

		# a repeat call returns the same customer instead of stacking a duplicate
		again = ensure_walk_in_customer_for_company("Wind Power LLC")
		self.assertEqual(again, customer)
		self.assertEqual(
			frappe.get_all("Customer", filters={"walk_in_company": "Wind Power LLC"}, pluck="name"),
			[customer],
		)

		# the company's M-Pesa POS Profile carries the walk-in customer as its default
		profile = frappe.get_doc("POS Profile", "Wind Power LLC M-Pesa")
		self.assertEqual(profile.customer, customer)

	def test_walk_in_customer_name_uses_company_abbr(self, mock_stk_push, mock_get_account_balance):
		customer = ensure_walk_in_customer_for_company("Wind Power LLC")
		abbr = frappe.db.get_value("Company", "Wind Power LLC", "abbr")
		self.assertEqual(frappe.db.get_value("Customer", customer, "customer_name"), f"Walk In - {abbr}")

	def test_create_invoice_without_customer_bills_walk_in(self, mock_stk_push, mock_get_account_balance):
		from payments.api import create_invoice

		walk_in = ensure_walk_in_customer_for_company("Wind Power LLC")
		item = "_Test Item"

		# no customer supplied - the invoice must bill the company's Walk In customer
		result = create_invoice(company="Wind Power LLC", item_code=item)
		self.assertEqual(result["customer"], walk_in)
		self.assertEqual(frappe.db.get_value("Sales Invoice", result["invoice"], "customer"), walk_in)

		# the submitted invoice commits; best-effort cleanup so the test leaves no trace,
		# but a GL-linked invoice cannot be cancelled - that residue is harmless
		try:
			invoice = frappe.get_doc("Sales Invoice", result["invoice"])
			invoice.cancel()
			invoice.delete()
			frappe.db.commit()
		except frappe.LinkExistsError:
			pass

	def test_create_customer_is_idempotent(self, mock_stk_push, mock_get_account_balance):
		from payments.api import create_customer

		name = "_Test Walk In Customer API"
		first = create_customer(customer_name=name, company="Wind Power LLC")
		self.assertTrue(first["created"])

		# a repeat call returns the existing customer instead of stacking a duplicate
		second = create_customer(customer_name=name, company="Wind Power LLC")
		self.assertFalse(second["created"])
		self.assertEqual(second["customer"], first["customer"])
		self.assertEqual(
			frappe.get_all("Customer", filters={"customer_name": name}, pluck="name"), [first["customer"]]
		)

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_callback_url_carries_token(self, mock_connector, mock_stk_push, mock_get_account_balance):
		# run the real stk push so the callback url sent to mpesa is checked
		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)

		# the callback url is built from the request that starts the stk push
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "Payment").request_for_payment(
			payment_gateway="Mpesa-Payment", sender="0712345678", request_amount=100
		)

		stk_push_kwargs = mock_connector.return_value.stk_push.call_args.kwargs
		callback_url = urlparse(stk_push_kwargs["callback_url"])
		# hostname excludes the dev-server port that get_url appends
		self.assertEqual(callback_url.hostname, "pos.example.com")
		self.assertEqual(
			callback_url.path,
			"/api/method/payments.callback.mpesa_stk_callback",
		)
		token = parse_qs(callback_url.query)["token"][0]

		# the callback handler must accept the token sent to mpesa
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		callback_response = get_payment_callback_payload(CheckoutRequestID=checkout_id)
		callback_response["Body"]["stkCallback"]["ResultCode"] = 1032
		verify_callback(callback_response, token)
		self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Failed")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_paybill_mode_pushes_customer_paybill_online(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# a paybill gateway must push a CustomerPayBillOnline prompt into the selected paybill;
		# the account number is gateway configuration, so it lives on the settings doc
		ensure_test_paybill(paybill_number="999999", paybill_name="_Test Paybill")
		create_mpesa_settings(
			payment_gateway_name="_Paybill",
			payment_mode="Paybill",
			paybill_number="999999",
			account_number="EQ",
		)

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "_Paybill").request_for_payment(
			payment_gateway="Mpesa-_Paybill", sender="0712345678", request_amount=100
		)

		stk_push_kwargs = mock_connector.return_value.stk_push.call_args.kwargs
		self.assertEqual(stk_push_kwargs["transaction_type"], "CustomerPayBillOnline")
		# the paybill is the destination (PartyB), not the authenticating shortcode
		self.assertEqual(stk_push_kwargs["reference_code"], "999999")
		# the authenticating shortcode is ours - the till number stands in for it in sandbox
		self.assertEqual(stk_push_kwargs["business_shortcode"], "174379")
		# the account number goes to Daraja as-is - the paybill owner recognizes it
		self.assertEqual(stk_push_kwargs["account_reference"], "EQ")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_till_mode_keeps_buy_goods_behaviour(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# a till gateway (the default) keeps the historical behaviour: no explicit transaction
		# type, so the connector falls back to the sandbox/live split, and the till is the destination
		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "Payment").request_for_payment(
			payment_gateway="Mpesa-Payment", sender="0712345678", request_amount=100
		)

		stk_push_kwargs = mock_connector.return_value.stk_push.call_args.kwargs
		self.assertIsNone(stk_push_kwargs["transaction_type"])
		self.assertEqual(stk_push_kwargs["reference_code"], "174379")

	def test_paybill_mode_requires_a_paybill(self, mock_stk_push, mock_get_account_balance):
		# a paybill gateway with neither a paybill nor a till must not save
		doc = create_mpesa_settings(payment_gateway_name="_PaybillNoNumber")
		doc.payment_mode = "Paybill"
		doc.paybill_number = None
		doc.till_number = None
		self.assertRaises(frappe.ValidationError, doc.save)

	def test_production_gateway_requires_business_shortcode(self, mock_stk_push, mock_get_account_balance):
		# a live gateway authenticates with the passkey's shortcode - without it Daraja
		# rejects every push, so the save itself must refuse
		self.assertRaises(
			frappe.ValidationError,
			create_mpesa_settings,
			payment_gateway_name="_ProdNoShortcode",
			sandbox=0,
		)

	def test_stk_push_names_the_missing_shortcode(self, mock_stk_push, mock_get_account_balance):
		# a legacy production doc saved before the shortcode was enforced must surface
		# the missing setting by name, not the generic configuration error
		doc = frappe.get_doc(
			{
				"doctype": "Mpesa Settings",
				"sandbox": 0,
				"payment_gateway_name": "_ProdLegacy",
				"company": "Wind Power LLC",
				"consumer_key": "5sMu9LVI1oS3oBGPJfh3JyvLHwZOdTKn",
				"consumer_secret": "VI1oS3oBGPJfh3JyvLHw",
				"online_passkey": "LVI1oS3oBGPJfh3JyvLHwZOd",
				"till_number": "174379",
			}
		)
		# db_insert skips validate - that is exactly the legacy state the guard must catch
		doc.db_insert()
		try:
			with self.assertRaises(frappe.ValidationError) as ctx:
				generate_stk_push(
					payment_gateway="Mpesa-_ProdLegacy",
					callback_token="token",
					request_amount=100,
					sender="0712345678",
				)
			self.assertIn("Business Shortcode", str(ctx.exception))
		finally:
			frappe.delete_doc("Mpesa Settings", "_ProdLegacy", ignore_permissions=True)

	def test_payment_mode_resolves_the_mpesa_gateway(self, mock_stk_push, mock_get_account_balance):
		from payments.api import normalize_payment_mode, resolve_gateway_for_mpesa_mode

		ensure_test_paybill(paybill_number="999999", paybill_name="_Test Paybill")
		create_mpesa_settings(
			payment_gateway_name="_Paybill",
			payment_mode="Paybill",
			paybill_number="999999",
			account_number="EQ",
		)

		# the selector is case-insensitive and picks the gateway saved for the mode
		self.assertEqual(normalize_payment_mode("paybill"), "Paybill")
		self.assertEqual(
			resolve_gateway_for_mpesa_mode("Wind Power LLC", None, "Paybill"), "Mpesa-_Paybill"
		)

		# Wind Power runs three till gateways - the Till selector must not guess
		# between them and says so instead
		with self.assertRaises(frappe.ValidationError):
			resolve_gateway_for_mpesa_mode("Wind Power LLC", None, "Till")

		# an explicit gateway that contradicts the mode is refused
		with self.assertRaises(frappe.ValidationError):
			resolve_gateway_for_mpesa_mode("Wind Power LLC", "Mpesa-Payment", "Paybill")

		# a company without that mode's gateway is told so specifically
		with self.assertRaises(frappe.ValidationError):
			resolve_gateway_for_mpesa_mode("ChapChap", None, "Paybill")

		# an unknown mode is rejected outright
		with self.assertRaises(frappe.ValidationError):
			normalize_payment_mode("BuyGoods")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_initiate_payment_payment_mode_selects_gateway(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		ensure_test_paybill(paybill_number="999999", paybill_name="_Test Paybill")
		create_mpesa_settings(
			payment_gateway_name="ChapChap PB",
			company="ChapChap",
			payment_mode="Paybill",
			paybill_number="999999",
			account_number="EQ",
		)
		si = create_consumer_sales_invoice()

		# the mode selector - not a gateway name - picks the paybill gateway
		result = initiate_payment(
			reference_name=si.name, phone_number="0742665816", payment_mode="paybill"
		)
		self.assertEqual(result["gateway"], "Mpesa-ChapChap PB")

		# the push carries the paybill payload end to end
		stk_kwargs = mock_connector.return_value.stk_push.call_args.kwargs
		self.assertEqual(stk_kwargs["transaction_type"], "CustomerPayBillOnline")
		self.assertEqual(stk_kwargs["reference_code"], "999999")
		self.assertEqual(stk_kwargs["account_reference"], "EQ")

		# cleanup: cancel the open request; tearDown wipes its queued IR
		frappe.get_doc("Payment Request", result["payment_request"]).cancel()

	def test_seed_mpesa_paybills_is_idempotent(self, mock_stk_push, mock_get_account_balance):
		from payments.utils import seed_mpesa_paybills

		seed_mpesa_paybills()
		count_after_first = frappe.db.count("Mpesa Paybill")
		# a second run must not stack duplicates
		seed_mpesa_paybills()
		self.assertEqual(frappe.db.count("Mpesa Paybill"), count_after_first)
		# the common Kenyan bank paybills are present
		self.assertTrue(frappe.db.exists("Mpesa Paybill", "247247"))
		self.assertTrue(frappe.db.exists("Mpesa Paybill", "522522"))

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_stk_callback_url_uses_configured_base(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# run the real stk push so the callback url sent to mpesa is checked
		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)

		# the configured base url wins over the request's site address
		frappe.db.set_value(
			"Mpesa Settings", "Payment", "stk_callback_base_url", "https://mpesa.example.com/"
		)
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "Payment").request_for_payment(
			payment_gateway="Mpesa-Payment", sender="0712345678", request_amount=100
		)

		stk_push_kwargs = mock_connector.return_value.stk_push.call_args.kwargs
		callback_url = urlparse(stk_push_kwargs["callback_url"])
		# the trailing slash on the configured value must not double up
		self.assertEqual(
			callback_url.netloc + callback_url.path,
			"mpesa.example.com/api/method/payments.callback.mpesa_stk_callback",
		)

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_stk_callback_receiver_logs_and_ties_to_company(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# run the real stk push so a callback token is recorded for the request
		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "Payment").request_for_payment(
			payment_gateway="Mpesa-Payment", sender="0712345678", request_amount=100
		)

		callback_url = urlparse(mock_connector.return_value.stk_push.call_args.kwargs["callback_url"])
		token = parse_qs(callback_url.query)["token"][0]
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		callback_response = get_payment_callback_payload(CheckoutRequestID=checkout_id)
		callback_response["Body"]["stkCallback"]["ResultCode"] = 1032

		# the receiver logs the callback, ties it to the settings' company, and settles it
		result = verify_callback(callback_response, token, mpesa_stk_callback)
		self.assertTrue(result["received"])
		self.assertEqual(result["processing"], "Processed")
		self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Failed")

		log = frappe.get_doc("Mpesa Callback Log", result["callback_log"])
		self.assertEqual(log.callback_type, "STK Payment")
		self.assertEqual(log.company, "Wind Power LLC")
		self.assertEqual(log.mpesa_settings, "Payment")
		self.assertEqual(log.transaction_id, checkout_id)
		self.assertEqual(log.status, "Processed")
		self.assertIn(checkout_id, log.raw_payload)

		# a forged callback is logged as rejected and changes nothing
		forged = verify_callback(
			get_payment_callback_payload(CheckoutRequestID=checkout_id), "wrong-token", mpesa_stk_callback
		)
		self.assertEqual(forged["processing"], "Rejected")
		rejected = frappe.get_doc("Mpesa Callback Log", forged["callback_log"])
		self.assertEqual(rejected.status, "Rejected")
		self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Failed")

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_balance_callback_url_carries_token(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# run the real account balance request so the callback url sent to mpesa is checked
		mock_get_account_balance.side_effect = get_account_balance
		mock_connector.return_value.get_balance.return_value = get_test_account_balance_response()

		# the callback url is built from the request that starts the balance request
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "_Account Balance").get_account_balance_info()

		# the result url and the queue timeout url both go to the callback handler
		balance_args = mock_connector.return_value.get_balance.call_args.args
		self.assertEqual(balance_args[5], balance_args[6])
		callback_url = urlparse(balance_args[5])
		# hostname excludes the dev-server port that get_url appends
		self.assertEqual(callback_url.hostname, "pos.example.com")
		self.assertEqual(
			callback_url.path,
			"/api/method/payments.callback.mpesa_balance_callback",
		)
		token = parse_qs(callback_url.query)["token"][0]

		# the callback handler must accept the token sent to mpesa
		verify_callback(get_account_balance_callback_payload(), token, process_balance_info)
		self.assertEqual(
			frappe.db.get_value("Integration Request", "AG_20200927_00007cdb1f9fb6494315", "status"),
			"Completed",
		)

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_balance_callback_url_uses_configured_base(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# run the real account balance request so the callback url sent to mpesa is checked
		mock_get_account_balance.side_effect = get_account_balance
		mock_connector.return_value.get_balance.return_value = get_test_account_balance_response()

		# the configured base url wins over the request's site address
		frappe.db.set_value(
			"Mpesa Settings", "_Account Balance", "balance_callback_base_url", "https://balance.example.com"
		)
		set_request(method="POST", base_url="https://pos.example.com")
		frappe.get_doc("Mpesa Settings", "_Account Balance").get_account_balance_info()

		balance_args = mock_connector.return_value.get_balance.call_args.args
		callback_url = urlparse(balance_args[5])
		self.assertEqual(
			callback_url.netloc + callback_url.path,
			"balance.example.com/api/method/payments.callback.mpesa_balance_callback",
		)

	def test_processing_of_account_balance(self, mock_stk_push, mock_get_account_balance):
		mock_get_account_balance.return_value = get_test_account_balance_response()

		mpesa_doc = frappe.get_doc("Mpesa Settings", "_Account Balance")
		mpesa_doc.get_account_balance_info()
		callback_token = mock_get_account_balance.call_args.kwargs.get("callback_token")

		# forged callback without the token sent with the balance request must not change anything
		forged_response = get_account_balance_callback_payload()
		forged_response["Result"]["ResultParameters"]["ResultParameter"][0]["Value"] = (
			"Working Account|KES|1.00|1.00|0.00|0.00"
		)
		for token in (None, "wrong-token"):
			self.assertRaises(
				frappe.AuthenticationError, verify_callback, forged_response, token, process_balance_info
			)
		self.assertEqual(
			frappe.db.get_value("Integration Request", "AG_20200927_00007cdb1f9fb6494315", "status"), "Queued"
		)
		self.assertFalse(frappe.db.get_value("Mpesa Settings", "_Account Balance", "account_balance"))

		callback_response = get_account_balance_callback_payload()
		verify_callback(callback_response, callback_token, process_balance_info)
		integration_request = frappe.get_doc("Integration Request", "AG_20200927_00007cdb1f9fb6494315")

		# test integration request creation and successful update of the status on receiving callback response
		self.assertEqual(integration_request.status, "Completed")

		# test formatting of account balance received as string to json with appropriate currency symbol
		mpesa_doc.reload()
		self.assertEqual(
			mpesa_doc.account_balance,
			dumps(
				{
					"Working Account": {
						"current_balance": "Sh 481,000.00",
						"available_balance": "Sh 481,000.00",
						"reserved_balance": "Sh 0.00",
						"uncleared_balance": "Sh 0.00",
					}
				}
			),
		)

		integration_request.delete()

	@PaymentsTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_processing_of_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"parent": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		pos_invoice = create_pos_invoice(
			item="_Test Item",
			customer="_Test Customer KES",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 500}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		integration_req_id = frappe.db.get_value(
			"Integration Request",
			{
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			"name",
		)

		# forged callback without the token sent with the stk push must not change anything
		forged_response = get_payment_callback_payload(
			Amount=500, CheckoutRequestID=integration_req_id, MpesaReceiptNumber="FAKE12345"
		)
		self.assertRaises(frappe.AuthenticationError, verify_callback, forged_response, None)
		self.assertRaises(frappe.AuthenticationError, verify_callback, forged_response, "wrong-token")
		self.assertNotEqual(
			frappe.db.get_value("Integration Request", integration_req_id, "status"), "Completed"
		)
		self.assertFalse(frappe.db.get_value("POS Invoice", pos_invoice.name, "mpesa_receipt_number"))

		callback_response = get_payment_callback_payload(Amount=500, CheckoutRequestID=integration_req_id)
		verify_callback(callback_response, callback_tokens[integration_req_id])
		# test creation of integration request
		integration_request = frappe.get_doc("Integration Request", integration_req_id)

		# test integration request creation and successful update of the status on receiving callback response
		self.assertEqual(integration_request.status, "Completed")

		pos_invoice.reload()
		self.assertEqual(pos_invoice.mpesa_receipt_number, "LGR7OWQX0R")

		# replaying the callback after the transaction is settled must not change anything
		replayed_response = get_payment_callback_payload(
			Amount=500, CheckoutRequestID=integration_req_id, MpesaReceiptNumber="FAKE12345"
		)
		verify_callback(replayed_response, callback_tokens[integration_req_id])
		replayed_response["Body"]["stkCallback"]["ResultCode"] = 1032
		verify_callback(replayed_response, callback_tokens[integration_req_id])
		self.assertEqual(
			frappe.db.get_value("Integration Request", integration_req_id, "status"), "Completed"
		)
		self.assertEqual(
			frappe.db.get_value("POS Invoice", pos_invoice.name, "mpesa_receipt_number"), "LGR7OWQX0R"
		)

		integration_request.delete()
		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.delete()

	@PaymentsTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_processing_of_multiple_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"parent": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		frappe.db.set_value("Mpesa Settings", "Payment", "transaction_limit", "500")

		pos_invoice = create_pos_invoice(
			item="_Test Item",
			customer="_Test Customer KES",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 1000}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		# submitting payment request creates integration requests with random id
		integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			pluck="name",
		)

		# create random receipt nos and send it as response to callback handler
		mpesa_receipt_numbers = [frappe.utils.random_string(5) for d in integration_req_ids]

		integration_requests = []
		for i in range(len(integration_req_ids)):
			callback_response = get_payment_callback_payload(
				Amount=500,
				CheckoutRequestID=integration_req_ids[i],
				MpesaReceiptNumber=mpesa_receipt_numbers[i],
			)
			# handle response manually
			verify_callback(callback_response, callback_tokens[integration_req_ids[i]])
			# test completion of integration request
			integration_request = frappe.get_doc("Integration Request", integration_req_ids[i])
			self.assertEqual(integration_request.status, "Completed")
			integration_requests.append(integration_request)

		# check receipt number once all the integration requests are completed
		pos_invoice.reload()
		self.assertEqual(pos_invoice.mpesa_receipt_number, ", ".join(mpesa_receipt_numbers))

		for row in integration_requests:
			row.delete()
		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.delete()

	@PaymentsTestSuite.change_settings(
		"Accounts Settings", {"allow_multi_currency_invoices_against_single_party_account": 1}
	)
	def test_processing_of_only_one_success_callback_payload(self, mock_stk_push, mock_get_account_balance):
		callback_tokens = {}
		mock_stk_push.side_effect = mock_stk_push_response(callback_tokens)

		create_opening_entry(self.pos_profile, frappe.session.user)
		mpesa_account = frappe.db.get_value(
			"Payment Gateway Account", {"parent": "Mpesa-Payment"}, "payment_account"
		)
		frappe.db.set_value("Account", mpesa_account, "account_currency", "KES")
		frappe.db.set_value("Mpesa Settings", "Payment", "transaction_limit", "500")

		pos_invoice = create_pos_invoice(
			item="_Test Item",
			customer="_Test Customer KES",
			debit_to="Debtors - WP",
			warehouse="Stores - WP",
			cost_center="Main - WP",
			company="Wind Power LLC",
			income_account="Sales - WP",
			pos_profile=self.pos_profile.name,
			account_for_change_amount="Cash - WP",
			expense_account="Cost of Goods Sold - WP",
			do_not_submit=1,
		)
		pos_invoice.append(
			"payments", {"mode_of_payment": "Mpesa-Payment", "account": mpesa_account, "amount": 1000}
		)
		pos_invoice.contact_mobile = "093456543894"
		pos_invoice.currency = "KES"
		pos_invoice.save()

		pr = pos_invoice.create_payment_request()
		# test payment request creation
		self.assertEqual(pr.payment_gateway, "Mpesa-Payment")

		# submitting payment request creates integration requests with random id
		integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
			},
			pluck="name",
		)

		# create random receipt nos and send it as response to callback handler
		mpesa_receipt_numbers = [frappe.utils.random_string(5) for d in integration_req_ids]

		callback_response = get_payment_callback_payload(
			Amount=500,
			CheckoutRequestID=integration_req_ids[0],
			MpesaReceiptNumber=mpesa_receipt_numbers[0],
		)
		# handle response manually
		verify_callback(callback_response, callback_tokens[integration_req_ids[0]])
		# test completion of integration request
		integration_request = frappe.get_doc("Integration Request", integration_req_ids[0])
		self.assertEqual(integration_request.status, "Completed")

		# now one request is completed
		# second integration request fails
		# now retrying payment request should make only one integration request again
		pr = pos_invoice.create_payment_request()
		new_integration_req_ids = frappe.get_all(
			"Integration Request",
			filters={
				"reference_doctype": pr.doctype,
				"reference_docname": pr.name,
				"name": ["not in", integration_req_ids],
			},
			pluck="name",
		)

		self.assertEqual(len(new_integration_req_ids), 1)

		for integration_req_id in [*integration_req_ids, *new_integration_req_ids]:
			frappe.delete_doc("Integration Request", integration_req_id)

		pr.reload()
		pr.cancel()
		pr.delete()
		pos_invoice.delete()

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_settlement_against_sales_invoice_reference(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		# a consumer REST payment references a plain Sales Invoice, not a POS Invoice.
		# the settlement must still book the payment and complete the request; the
		# POS Invoice receipt write must not run against it (the field is POS-only).
		mock_stk_push.side_effect = generate_stk_push
		# the callback url carries the token the real push generated; capture it from there
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)

		# the callback url is built from the request that starts the stk push
		set_request(method="POST", base_url="https://pos.example.com")

		# M-Pesa is KES-only, so the settlement is exercised on a KES company (ChapChap)
		# whose debtor, income and gateway accounts are all KES - the production shape.
		# A USD company would demand a cross-currency exchange rate the gateway never has.
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")

		si = create_sales_invoice(
			qty=1,
			rate=100,
			company="ChapChap",
			customer="_Test Customer KES",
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
			payment_gateway="Mpesa-ChapChap KES",
		)
		self.assertEqual(pr.payment_channel, "Phone")

		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		# recover the token the push sent from the callback url it built
		callback_url = urlparse(mock_connector.return_value.stk_push.call_args.kwargs["callback_url"])
		token = parse_qs(callback_url.query)["token"][0]
		callback_response = get_payment_callback_payload(
			Amount=100, CheckoutRequestID=checkout_id, MpesaReceiptNumber="SINVREC1"
		)
		verify_callback(callback_response, token)

		# the request is settled and the payment is booked. ERPNext's set_as_paid
		# skips the Payment Entry for Phone-channel requests (the POS flow submits
		# its invoice already paid), so the settlement books one for a consumer
		# Sales Invoice reference - otherwise the invoice would stay Unpaid.
		pr.reload()
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)
		# the receipts are recorded on the request itself, so the consumer API can
		# report them for any reference type - not just POS Invoices
		self.assertEqual(pr.mpesa_receipt_number, "SINVREC1")

		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(si.outstanding_amount, 0)

		payment_entries = frappe.get_all(
			"Payment Entry",
			filters=[
				["Payment Entry Reference", "reference_doctype", "=", "Sales Invoice"],
				["Payment Entry Reference", "reference_name", "=", si.name],
			],
			pluck="name",
		)
		self.assertEqual(len(payment_entries), 1)
		self.assertEqual(frappe.db.get_value("Payment Entry", payment_entries[0], "docstatus"), 1)

		# the integration request completed rather than failing
		integration_request = frappe.get_doc("Integration Request", checkout_id)
		self.assertEqual(integration_request.status, "Completed")

		# cleanup: cancel the PE first - a live PE trips the PR's cancel guard -
		# then the PR. A booked PE cannot be deleted while its GL entries exist,
		# so cancelled records are the tombstone; the framework rolls the rest back
		integration_request.delete()
		frappe.get_doc("Payment Entry", payment_entries[0]).cancel()
		pr.reload()
		pr.cancel()

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_initiate_payment_reuses_live_prompt_then_retries_stale_one(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")
		si = create_consumer_sales_invoice()

		first = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		self.assertFalse(first["reused_existing"])
		self.assertEqual(first["status"], "Requested")
		self.assertEqual(first["amount"], 1000)
		self.assertEqual(first["cash_amount"], 0.0)

		# a live prompt is never double-pushed: an immediate re-call reuses the request
		again = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		self.assertTrue(again["reused_existing"])
		self.assertEqual(again["payment_request"], first["payment_request"])
		self.assertEqual(self._count_mpesa_requests(first["payment_request"]), 1)

		# once the prompt window has passed, retry=True cancels the stuck request
		# and a fresh one - with a new STK push - is created in the same call
		frappe.db.set_value(
			"Payment Request",
			first["payment_request"],
			"creation",
			frappe.utils.now_datetime() - timedelta(minutes=10),
		)
		retried = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES", retry=True
		)
		self.assertFalse(retried["reused_existing"])
		self.assertNotEqual(retried["payment_request"], first["payment_request"])
		self.assertEqual(
			frappe.db.get_value("Payment Request", first["payment_request"], ("docstatus", "status")),
			(2, "Cancelled"),
		)
		self.assertEqual(self._count_mpesa_requests(retried["payment_request"]), 1)

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_failed_stk_callback_releases_payment_request_for_plain_retry(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")
		si = create_consumer_sales_invoice()

		first = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		callback_url = urlparse(mock_connector.return_value.stk_push.call_args.kwargs["callback_url"])
		token = parse_qs(callback_url.query)["token"][0]

		# the customer cancelled on the phone - Daraja's non-zero ResultCode lands
		# as a failure callback and the stuck request is released with it
		callback_response = get_payment_callback_payload(CheckoutRequestID=checkout_id)
		callback_response["Body"]["stkCallback"]["ResultCode"] = 1032
		callback_response["Body"]["stkCallback"]["ResultDesc"] = "The user cancelled the transaction"
		verify_callback(callback_response, token)

		self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Failed")
		self.assertEqual(
			frappe.db.get_value("Payment Request", first["payment_request"], ("docstatus", "status")),
			(2, "Cancelled"),
		)

		# a plain re-call - no retry flag, no desk rights - now pushes a fresh prompt
		set_request(method="POST", base_url="https://pos.example.com")
		again = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		self.assertFalse(again["reused_existing"])
		self.assertNotEqual(again["payment_request"], first["payment_request"])
		self.assertEqual(self._count_mpesa_requests(again["payment_request"]), 1)

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_split_cash_and_mpesa_books_cash_and_pushes_remainder(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")
		si = create_consumer_sales_invoice()

		result = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES", cash_amount=400
		)
		self.assertFalse(result["reused_existing"])
		self.assertEqual(result["amount"], 600)
		self.assertEqual(result["cash_amount"], 400)

		# the cash half is booked as a submitted Payment Entry in the Cash mode
		cash_entries = self._cash_payment_entries(si.name)
		self.assertEqual(len(cash_entries), 1)
		self.assertEqual(frappe.db.get_value("Payment Entry", cash_entries[0], "paid_amount"), 400)
		self.assertEqual(frappe.db.get_value("Payment Entry", cash_entries[0], "docstatus"), 1)

		# the STK push covers only the remainder and the invoice owes exactly that
		self.assertEqual(mock_connector.return_value.stk_push.call_args.kwargs["amount"], 600)
		self.assertEqual(
			frappe.db.get_value("Payment Request", result["payment_request"], "grand_total"), 600
		)
		si.reload()
		self.assertEqual(si.outstanding_amount, 600)

		# the customer completes the prompt - the callback settles the remainder
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		callback_url = urlparse(mock_connector.return_value.stk_push.call_args.kwargs["callback_url"])
		token = parse_qs(callback_url.query)["token"][0]
		callback_response = get_payment_callback_payload(
			Amount=600, CheckoutRequestID=checkout_id, MpesaReceiptNumber="SPLITREC1"
		)
		verify_callback(callback_response, token)

		pr = frappe.get_doc("Payment Request", result["payment_request"])
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.mpesa_receipt_number, "SPLITREC1")
		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(si.outstanding_amount, 0)

		# cleanup: cancel both Payment Entries first - a live PE trips the PR's
		# cancel guard - then the request; cancelled records are the tombstone
		for pe_name in self._payment_entries_against(si.name):
			frappe.get_doc("Payment Entry", pe_name).cancel()
		pr.reload()
		pr.cancel()

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_split_caps_total_at_outstanding_and_rejects_full_cash(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import initiate_payment, is_cash_payment_booked

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")

		# an amount above what is owed is capped at the outstanding - never over-collect
		si = create_consumer_sales_invoice()
		capped = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES", amount=5000
		)
		self.assertEqual(capped["amount"], 1000)
		self.assertEqual(
			frappe.db.get_value("Payment Request", capped["payment_request"], "grand_total"), 1000
		)

		# cash covering the whole debt leaves nothing to push - rejected before
		# any document is created
		si_two = create_consumer_sales_invoice()
		with self.assertRaises(frappe.ValidationError):
			initiate_payment(
				reference_name=si_two.name,
				phone_number="0742665816",
				gateway="Mpesa-ChapChap KES",
				cash_amount=1000,
			)
		self.assertFalse(frappe.db.exists("Payment Request", {"reference_name": si_two.name}))
		self.assertFalse(is_cash_payment_booked("Sales Invoice", si_two.name))

		# a negative cash portion is rejected
		with self.assertRaises(frappe.ValidationError):
			initiate_payment(
				reference_name=si_two.name,
				phone_number="0742665816",
				gateway="Mpesa-ChapChap KES",
				cash_amount=-5,
			)

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_split_retry_does_not_book_cash_twice(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")
		si = create_consumer_sales_invoice()

		first = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES", cash_amount=400
		)
		self.assertEqual(first["cash_amount"], 400)

		# the prompt dies without a callback; the retry re-pushes the remainder
		frappe.db.set_value(
			"Payment Request",
			first["payment_request"],
			"creation",
			frappe.utils.now_datetime() - timedelta(minutes=10),
		)
		retried = initiate_payment(
			reference_name=si.name,
			phone_number="0742665816",
			gateway="Mpesa-ChapChap KES",
			retry=True,
			cash_amount=400,
		)
		self.assertFalse(retried["reused_existing"])
		self.assertNotEqual(retried["payment_request"], first["payment_request"])
		self.assertEqual(frappe.db.get_value("Payment Request", first["payment_request"], "docstatus"), 2)
		# the cash was booked by the original attempt - the re-push collects the
		# remainder the outstanding still shows, and never books the cash twice
		self.assertEqual(retried["cash_amount"], 0.0)
		self.assertEqual(retried["amount"], 600)
		self.assertEqual(
			frappe.db.get_value("Payment Request", retried["payment_request"], "grand_total"), 600
		)
		self.assertEqual(len(self._cash_payment_entries(si.name)), 1)

		# cleanup: the booked cash entry is cancelled, the re-pushed request cancelled
		for pe_name in self._cash_payment_entries(si.name):
			frappe.get_doc("Payment Entry", pe_name).cancel()
		frappe.get_doc("Payment Request", retried["payment_request"]).cancel()

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_check_payment_status_settles_stuck_prompt_from_query_result(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import check_payment_status, initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")
		si = create_consumer_sales_invoice()

		first = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		# the customer completed the prompt but the callback never arrived - Daraja's
		# query says the push processed successfully
		mock_connector.return_value.stk_push_query.return_value = {
			"MerchantRequestID": "8071-27184008-1",
			"CheckoutRequestID": checkout_id,
			"ResultCode": 0,
			"ResultDesc": "The service request has been processed successfully.",
		}

		# a prompt still within its window is never reconciled - Daraja's verdict
		# on a live prompt cannot be trusted with a release
		young = check_payment_status(reference_name=si.name)
		self.assertEqual(young["status"], "Requested")
		self.assertFalse(young["settled_now"])
		self.assertIn("window", young["daraja_result"])
		mock_connector.return_value.stk_push_query.assert_not_called()

		# once the prompt window has passed, the query settles the stuck request
		frappe.db.set_value(
			"Integration Request",
			checkout_id,
			"creation",
			frappe.utils.now_datetime() - timedelta(minutes=10),
		)
		result = check_payment_status(reference_name=si.name)

		self.assertEqual(result["payment_request"], first["payment_request"])
		self.assertTrue(result["settled_now"])
		self.assertEqual(result["status"], "Paid")
		# the query response carries no receipt number - only callbacks do
		self.assertIsNone(result["mpesa_receipt_number"])

		pr = frappe.get_doc("Payment Request", first["payment_request"])
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pr.outstanding_amount, 0)

		si.reload()
		self.assertEqual(si.status, "Paid")
		self.assertEqual(si.outstanding_amount, 0)

		# the query settles exactly like the callback would - the consumer Sales
		# Invoice reference gets its Payment Entry
		payment_entries = self._payment_entries_against(si.name)
		self.assertEqual(len(payment_entries), 1)

		integration_request = frappe.get_doc("Integration Request", checkout_id)
		self.assertEqual(integration_request.status, "Completed")
		# the settled-via marker tells the two settlement paths apart in the output
		output = frappe._dict(loads(integration_request.output))
		self.assertEqual(output["SettledVia"], "stkpushquery")

		# a second poll on the settled request reports it as paid without querying
		mock_connector.return_value.stk_push_query.reset_mock()
		again = check_payment_status(reference_name=si.name)
		self.assertEqual(again["status"], "Paid")
		self.assertFalse(again["settled_now"])
		mock_connector.return_value.stk_push_query.assert_not_called()

		# cleanup: cancel the PE first - a live PE trips the PR's cancel guard -
		# then the request; cancelled records are the tombstone
		integration_request.delete()
		frappe.get_doc("Payment Entry", payment_entries[0]).cancel()
		pr.reload()
		pr.cancel()

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_failed_stk_query_releases_request_for_plain_retry(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import check_payment_status, initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")
		si = create_consumer_sales_invoice()

		first = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		# Daraja reports the prompt died on its side - the customer never answered
		mock_connector.return_value.stk_push_query.return_value = {
			"MerchantRequestID": "8071-27184008-1",
			"CheckoutRequestID": checkout_id,
			"ResultCode": 1032,
			"ResultDesc": "The user cancelled the transaction",
		}

		# the query only reconciles a prompt past its window
		frappe.db.set_value(
			"Integration Request",
			checkout_id,
			"creation",
			frappe.utils.now_datetime() - timedelta(minutes=10),
		)
		result = check_payment_status(reference_name=si.name)

		self.assertFalse(result["settled_now"])
		self.assertEqual(result["status"], "Cancelled")
		self.assertEqual(result["daraja_result"], "The user cancelled the transaction")
		self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Failed")
		self.assertEqual(
			frappe.db.get_value("Payment Request", first["payment_request"], ("docstatus", "status")),
			(2, "Cancelled"),
		)

		# a plain re-call - no retry flag - now pushes a fresh prompt
		set_request(method="POST", base_url="https://pos.example.com")
		again = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		self.assertFalse(again["reused_existing"])
		self.assertNotEqual(again["payment_request"], first["payment_request"])
		self.assertEqual(self._count_mpesa_requests(again["payment_request"]), 1)

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_stk_query_pending_code_leaves_request_alone(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import check_payment_status, initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")
		si = create_consumer_sales_invoice()

		first = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		# Daraja still has the transaction in flight - 4999 is an undocumented
		# sandbox code, and a pending verdict must never release the request
		mock_connector.return_value.stk_push_query.return_value = {
			"MerchantRequestID": "8071-27184008-1",
			"CheckoutRequestID": checkout_id,
			"ResultCode": 4999,
			"ResultDesc": "The transaction is still under processing",
		}
		frappe.db.set_value(
			"Integration Request",
			checkout_id,
			"creation",
			frappe.utils.now_datetime() - timedelta(minutes=10),
		)
		result = check_payment_status(reference_name=si.name)

		self.assertFalse(result["settled_now"])
		# the request keeps its real status - nothing was mutated
		self.assertEqual(result["status"], "Requested")
		self.assertEqual(result["daraja_result"], "The transaction is still under processing")
		self.assertEqual(frappe.db.get_value("Integration Request", checkout_id, "status"), "Queued")
		self.assertEqual(
			frappe.db.get_value("Payment Request", first["payment_request"], "status"), "Requested"
		)

		# the request stays reconcilable - a later poll queries Daraja again
		mock_connector.return_value.stk_push_query.reset_mock()
		again = check_payment_status(reference_name=si.name)
		self.assertFalse(again["settled_now"])
		mock_connector.return_value.stk_push_query.assert_called_once()

		# cleanup: cancel the still-open request; tearDown wipes its queued IR
		frappe.get_doc("Payment Request", first["payment_request"]).cancel()

	@patch("payments.payment_gateways.doctype.mpesa_settings.mpesa_settings.MpesaConnector")
	def test_check_payment_status_skips_query_for_settled_requests(
		self, mock_connector, mock_stk_push, mock_get_account_balance
	):
		from payments.api import check_payment_status, initiate_payment

		mock_stk_push.side_effect = generate_stk_push
		mock_connector.return_value.stk_push.side_effect = (
			lambda **kwargs: get_payment_request_response_payload(kwargs["amount"])
		)
		set_request(method="POST", base_url="https://pos.example.com")
		create_mpesa_settings(payment_gateway_name="ChapChap KES", company="ChapChap")
		si = create_consumer_sales_invoice()

		first = initiate_payment(
			reference_name=si.name, phone_number="0742665816", gateway="Mpesa-ChapChap KES"
		)
		checkout_id = frappe.get_last_doc(
			"Integration Request", {"integration_request_service": "Mpesa"}
		).name
		callback_url = urlparse(mock_connector.return_value.stk_push.call_args.kwargs["callback_url"])
		token = parse_qs(callback_url.query)["token"][0]
		callback_response = get_payment_callback_payload(
			Amount=1000, CheckoutRequestID=checkout_id, MpesaReceiptNumber="QRYREC001"
		)
		verify_callback(callback_response, token)

		# the request is already settled - the poll must not touch Daraja at all
		mock_connector.return_value.stk_push_query.reset_mock()
		result = check_payment_status(reference_name=si.name)
		self.assertEqual(result["status"], "Paid")
		self.assertFalse(result["settled_now"])
		self.assertEqual(result["mpesa_receipt_number"], "QRYREC001")
		mock_connector.return_value.stk_push_query.assert_not_called()

		# cleanup: cancel the PE first, then the request
		for pe_name in self._payment_entries_against(si.name):
			frappe.get_doc("Payment Entry", pe_name).cancel()
		pr = frappe.get_doc("Payment Request", first["payment_request"])
		pr.reload()
		pr.cancel()

	def _count_mpesa_requests(self, payment_request):
		return frappe.db.count(
			"Integration Request",
			{"reference_doctype": "Payment Request", "reference_docname": payment_request},
		)

	def _payment_entries_against(self, sales_invoice):
		return frappe.get_all(
			"Payment Entry",
			filters=[
				["Payment Entry Reference", "reference_doctype", "=", "Sales Invoice"],
				["Payment Entry Reference", "reference_name", "=", sales_invoice],
			],
			pluck="name",
		)

	def _cash_payment_entries(self, sales_invoice):
		return frappe.get_all(
			"Payment Entry",
			filters=[
				["Payment Entry Reference", "reference_doctype", "=", "Sales Invoice"],
				["Payment Entry Reference", "reference_name", "=", sales_invoice],
				["mode_of_payment", "=", "Cash"],
				["docstatus", "=", 1],
			],
			pluck="name",
		)


def create_consumer_sales_invoice():
	"""A submitted KES Sales Invoice on ChapChap - the shape a consumer REST
	payment references. M-Pesa is KES-only, so the fixture mirrors production."""
	return create_sales_invoice(
		qty=1,
		rate=1000,
		company="ChapChap",
		customer="_Test Customer KES",
		currency="KES",
		debit_to="Debtors - ChapChap",
		income_account="Sales - ChapChap",
		cost_center="Main - ChapChap",
	)


def mock_stk_push_response(callback_tokens):
	"""Mock the stk push API and record the callback token sent for each checkout request."""

	def stk_push(**kwargs):
		response = get_payment_request_response_payload(kwargs["request_amount"])
		callback_tokens[response["CheckoutRequestID"]] = kwargs.get("callback_token")
		return response

	return stk_push


def verify_callback(callback_response, token, handler=verify_transaction):
	"""Call the callback handler as if the request came to the callback url with the token."""
	set_request(method="POST", query_string={"token": token} if token else None)
	try:
		return handler(**callback_response)
	finally:
		del frappe.local.request


def create_mpesa_settings(payment_gateway_name="Express", company="Wind Power LLC", **overrides):
	if frappe.db.exists("Mpesa Settings", payment_gateway_name):
		return frappe.get_doc("Mpesa Settings", payment_gateway_name)

	doc = frappe.get_doc(
		{
			"doctype": "Mpesa Settings",
			"sandbox": 1,
			"payment_gateway_name": payment_gateway_name,
			"company": company,
			"consumer_key": "5sMu9LVI1oS3oBGPJfh3JyvLHwZOdTKn",
			"consumer_secret": "VI1oS3oBGPJfh3JyvLHw",
			"online_passkey": "LVI1oS3oBGPJfh3JyvLHwZOd",
			"till_number": "174379",
			**overrides,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc


def ensure_test_paybill(paybill_number="247247", paybill_name="Equity Bank"):
	"""Get or create a test Mpesa Paybill row for the paybill-mode tests."""
	if frappe.db.exists("Mpesa Paybill", paybill_number):
		return frappe.get_doc("Mpesa Paybill", paybill_number)
	doc = frappe.get_doc(
		{
			"doctype": "Mpesa Paybill",
			"paybill_number": paybill_number,
			"paybill_name": paybill_name,
			"bank": paybill_name,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc


def get_test_account_balance_response():
	"""Response received after calling the account balance API."""
	return {
		"ResultType": 0,
		"ResultCode": 0,
		"ResultDesc": "The service request has been accepted successfully.",
		"OriginatorConversationID": "10816-694520-2",
		"ConversationID": "AG_20200927_00007cdb1f9fb6494315",
		"TransactionID": "LGR0000000",
		"ResultParameters": {
			"ResultParameter": [
				{"Key": "ReceiptNo", "Value": "LGR919G2AV"},
				{"Key": "Conversation ID", "Value": "AG_20170727_00004492b1b6d0078fbe"},
				{"Key": "FinalisedTime", "Value": 20170727101415},
				{"Key": "Amount", "Value": 10},
				{"Key": "TransactionStatus", "Value": "Completed"},
				{"Key": "ReasonType", "Value": "Salary Payment via API"},
				{"Key": "TransactionReason"},
				{"Key": "DebitPartyCharges", "Value": "Fee For B2C Payment|KES|33.00"},
				{"Key": "DebitAccountType", "Value": "Utility Account"},
				{"Key": "InitiatedTime", "Value": 20170727101415},
				{"Key": "Originator Conversation ID", "Value": "19455-773836-1"},
				{"Key": "CreditPartyName", "Value": "254708374149 - John Doe"},
				{"Key": "DebitPartyName", "Value": "600134 - Safaricom157"},
			]
		},
		"ReferenceData": {"ReferenceItem": {"Key": "Occasion", "Value": "aaaa"}},
	}


def get_payment_request_response_payload(Amount=500):
	"""Response received after successfully calling the stk push process request API."""

	CheckoutRequestID = frappe.utils.random_string(10)

	return {
		"MerchantRequestID": "8071-27184008-1",
		"CheckoutRequestID": CheckoutRequestID,
		"ResultCode": 0,
		"ResultDesc": "The service request is processed successfully.",
		"CallbackMetadata": {
			"Item": [
				{"Name": "Amount", "Value": Amount},
				{"Name": "MpesaReceiptNumber", "Value": "LGR7OWQX0R"},
				{"Name": "TransactionDate", "Value": 20201006113336},
				{"Name": "PhoneNumber", "Value": 254723575670},
			]
		},
	}


def get_payment_callback_payload(
	Amount=500, CheckoutRequestID="ws_CO_061020201133231972", MpesaReceiptNumber="LGR7OWQX0R"
):
	"""Response received from the server as callback after calling the stkpush process request API."""
	return {
		"Body": {
			"stkCallback": {
				"MerchantRequestID": "19465-780693-1",
				"CheckoutRequestID": CheckoutRequestID,
				"ResultCode": 0,
				"ResultDesc": "The service request is processed successfully.",
				"CallbackMetadata": {
					"Item": [
						{"Name": "Amount", "Value": Amount},
						{"Name": "MpesaReceiptNumber", "Value": MpesaReceiptNumber},
						{"Name": "Balance"},
						{"Name": "TransactionDate", "Value": 20170727154800},
						{"Name": "PhoneNumber", "Value": 254721566839},
					]
				},
			}
		}
	}


def get_account_balance_callback_payload():
	"""Response received from the server as callback after calling the account balance API."""
	return {
		"Result": {
			"ResultType": 0,
			"ResultCode": 0,
			"ResultDesc": "The service request is processed successfully.",
			"OriginatorConversationID": "16470-170099139-1",
			"ConversationID": "AG_20200927_00007cdb1f9fb6494315",
			"TransactionID": "OIR0000000",
			"ResultParameters": {
				"ResultParameter": [
					{"Key": "AccountBalance", "Value": "Working Account|KES|481000.00|481000.00|0.00|0.00"},
					{"Key": "BOCompletedTime", "Value": 20200927234123},
				]
			},
			"ReferenceData": {
				"ReferenceItem": {
					"Key": "QueueTimeoutURL",
					"Value": "https://internalsandbox.safaricom.co.ke/mpesa/abresults/v1/submit",
				}
			},
		}
	}
