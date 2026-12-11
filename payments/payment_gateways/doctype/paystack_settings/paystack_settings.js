// Copyright (c) 2026, Frappe Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on("Paystack Settings", {
	// a Button field invokes the script handler with the same fieldname; the
	// server method's msgprint/throw surfaces the verdict through frm.call
	test_connection: function (frm) {
		frm.call({
			method: "test_connection",
			doc: frm.doc,
			freeze: true,
			freeze_message: __("Testing connection to Paystack ..."),
		});
	},
});