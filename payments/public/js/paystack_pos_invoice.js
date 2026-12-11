// Copyright (c) 2026, Frappe Technologies and contributors
// For license information, please see license.txt

// POS counter QR flow for Paystack card payments.
//
// The "Pay with Paystack" button is injected into POS Invoice / POS Settings by
// paystack_pos_custom_fields.py; Frappe invokes the handler below when it is clicked
// (a Button field triggers the script handler with the same fieldname). The handler
// builds the hosted checkout, shows its QR (plus a copy-link fallback), and waits on
// the process_paystack_payment realtime event to complete the order - the same shape
// as the M-Pesa phone flow, with a QR instead of an STK prompt.

frappe.ui.form.on("POS Invoice", {
	pay_with_paystack: function (frm) {
		paystack_pos.show_checkout_dialog(frm);
	},

	refresh: function (frm) {
		// the order closes itself when the settlement webhook lands
		paystack_pos.bind_settlement_event(frm);
	},
});

var paystack_pos = {
	selected_mode: function (frm) {
		// the Paystack mode of payment currently in the invoice's payments table
		var paystack_mode = (frm.doc.payments || []).find(function (p) {
			return String(p.mode_of_payment || "").indexOf("Paystack-") === 0;
		});
		return paystack_mode ? paystack_mode.mode_of_payment : null;
	},

	show_checkout_dialog: function (frm) {
		var me = this;
		var mode = this.selected_mode(frm);
		if (!mode) {
			frappe.msgprint(__("Add a Paystack payment method to this invoice first."));
			return;
		}

		frm.call({
			method: "create_pos_checkout",
			doc: frm.doc,
			freeze: true,
			freeze_message: __("Preparing Paystack checkout ..."),
			args: { mode_of_payment: mode },
		})
			.then(function (r) {
				if (r.exc || !r.message) return;
				me.open_qr_dialog(frm, r.message);
			})
			.catch(function () {
				// the server method surfaces the exact Paystack error via frappe.throw
			});
	},

	open_qr_dialog: function (frm, result) {
		var me = this;
		var checkout_url = result.checkout_url;

		frappe.call({
			method: "payments.payment_gateways.paystack.pos.get_checkout_qr",
			args: { checkout_url: checkout_url },
		})
			.then(function (r) {
				var qr_svg = (r.message || {}).qr_svg || "";
				me.render_qr_dialog(frm, result, qr_svg);
			})
			.catch(function () {
				// QR is a nicety - fall back to a link-only dialog rather than block payment
				me.render_qr_dialog(frm, result, "");
			});
	},

	render_qr_dialog: function (frm, result, qr_svg) {
		var checkout_url = result.checkout_url;
		var amount_html = format_currency(result.amount, result.currency);

		var d = new frappe.ui.Dialog({
			title: __("Pay with Paystack"),
			fields: [
				{ fieldtype: "HTML", fieldname: "paystack_qr_html" },
			],
		});

		var $body = d.$body;
		$body.html(
			'<div class="text-center" style="padding:8px 16px 16px;">' +
				'<div class="text-muted mb-4">' +
				__("Scan to pay {0} on Paystack", [amount_html]) +
				"</div>" +
				(qr_svg
					? '<div class="paystack-qr" style="display:inline-block;">' + qr_svg + "</div>"
					: "") +
				'<div class="mt-4"><input class="form-control paystack-url" type="text" readonly value="' +
				frappe.utils.escape_html(checkout_url) +
				'" /></div>' +
				'<div class="mt-2 text-muted" style="font-size:11px;">' +
				__("The order completes automatically once the payment is confirmed.") +
				"</div>" +
				"</div>"
		);

		d.set_primary_action(__("Done"), function () {
			d.hide();
		});
		d.show();

		// copy-link fallback: clicking the URL field selects it for a manual copy
		$body.find(".paystack-url").on("click", function () {
			this.select();
			if (navigator.clipboard) {
				navigator.clipboard.writeText(checkout_url);
				frappe.show_alert({ message: __("Checkout link copied"), indicator: "green" });
			}
		});

		me.bind_settlement_event(frm);
	},

	bind_settlement_event: function (frm) {
		// The event is published scoped to this POS Invoice's owner (user=owner,
		// docname=invoice name), so it only reaches this counter screen. One handler
		// per form instance is enough - re-binding on every refresh would stack
		// duplicate listeners and fire the confirmation repeatedly.
		if (frm.__paystack_settlement_bound) return;
		frm.__paystack_settlement_bound = true;

		frappe.realtime.on("process_paystack_payment", function (data) {
			if (!data) return;
			if (data.success) {
				frappe.dom.unfreeze();
				frappe.msgprint({
					title: __("Payment Received"),
					message: __("Paystack payment confirmed."),
					indicator: "green",
				});
				frm.reload_doc();
			} else if (data && data.failure_message) {
				frappe.dom.unfreeze();
				frappe.msgprint({
					title: __("Payment Failed"),
					message: data.failure_message,
					indicator: "red",
				});
			}
		});
	},
};