# Copyright (c) 2026, Frappe Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class MpesaPaybill(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from frappe.types import DF

	bank: DF.Data | None
	description: DF.SmallText | None
	paybill_name: DF.Data
	paybill_number: DF.Data
	# end: auto-generated types

	def validate(self):
		# the paybill number is the STK Push PartyB (the destination), so it must be a
		# bare short code - Daraja rejects anything that is not digits
		if self.paybill_number and not str(self.paybill_number).strip().isdigit():
			frappe.throw(_("Paybill Number must be digits only (e.g. 247247)"))