import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def create_custom_pos_fields():
	"""Create custom fields corresponding to POS Settings and POS Invoice."""
	pos_field = {
		"POS Invoice": [
			{
				"fieldname": "request_for_payment",
				"label": "Request for Payment",
				"fieldtype": "Button",
				"hidden": 1,
				"insert_after": "contact_email",
			},
			{
				"fieldname": "mpesa_receipt_number",
				"label": "Mpesa Receipt Number",
				"fieldtype": "Data",
				"read_only": 1,
				"insert_after": "company",
			},
		]
	}
	if not frappe.get_meta("POS Invoice").has_field("request_for_payment"):
		create_custom_fields(pos_field)

	# the walk-in customer is the company's default billing party for anonymous sales;
	# walk_in_company is the idempotency anchor - unique per company, so repeated calls
	# never stack a second walk-in customer (Customer.name alone cannot guarantee it:
	# the name is derived from Company.abbr, which is not unique across companies)
	customer_field = {
		"Customer": [
			{
				"fieldname": "walk_in_company",
				"label": "Walk In Company",
				"fieldtype": "Link",
				"options": "Company",
				"unique": 1,
				"hidden": 1,
				"insert_after": "represents_company",
			}
		]
	}
	if not frappe.get_meta("Customer").has_field("walk_in_company"):
		create_custom_fields(customer_field)

	record_dict = [
		{
			"doctype": "POS Field",
			"fieldname": "contact_mobile",
			"label": "Mobile No",
			"fieldtype": "Data",
			"options": "Phone",
			"parenttype": "POS Settings",
			"parent": "POS Settings",
			"parentfield": "invoice_fields",
		},
		{
			"doctype": "POS Field",
			"fieldname": "request_for_payment",
			"label": "Request for Payment",
			"fieldtype": "Button",
			"parenttype": "POS Settings",
			"parent": "POS Settings",
			"parentfield": "invoice_fields",
		},
	]
	create_pos_settings(record_dict)


def create_pos_settings(record_dict):
	for record in record_dict:
		if frappe.db.exists("POS Field", {"fieldname": record.get("fieldname")}):
			continue
		frappe.get_doc(record).insert()
