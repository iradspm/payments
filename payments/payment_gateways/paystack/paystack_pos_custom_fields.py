# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

# Custom fields the Paystack POS counter flow needs on POS Invoice / POS Settings.

# Mirrors mpesa_custom_fields.py: a hidden trigger Button on the POS Invoice plus a
# visible POS Settings invoice_field so the button surfaces in the POS payment screen's
# "Additional Information" dialog. Additive only - it never edits a shipped doctype.

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def create_paystack_pos_fields():
	"""Ensure the Paystack POS trigger button exists on POS Invoice and POS Settings."""
	pos_invoice_field = {
		"POS Invoice": [
			{
				"fieldname": "pay_with_paystack",
				"label": "Pay with Paystack",
				"fieldtype": "Button",
				"hidden": 1,
				"insert_after": "contact_email",
			}
		]
	}
	if not frappe.get_meta("POS Invoice").has_field("pay_with_paystack"):
		create_custom_fields(pos_invoice_field)

	# the POS Settings invoice_field is what renders the button in the POS payment
	# screen's additional-information dialog - the same slot M-Pesa's request button uses
	if not frappe.db.exists("POS Field", {"fieldname": "pay_with_paystack"}):
		frappe.get_doc(
			{
				"doctype": "POS Field",
				"fieldname": "pay_with_paystack",
				"label": "Pay with Paystack",
				"fieldtype": "Button",
				"parenttype": "POS Settings",
				"parent": "POS Settings",
				"parentfield": "invoice_fields",
			}
		).insert(ignore_permissions=True)
