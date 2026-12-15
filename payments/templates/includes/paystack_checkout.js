// Paystack Inline JS checkout.
//
// The payment form opens in a Paystack-hosted iframe over this page, so the buyer
// never leaves the merchant's domain and card data never touches this server. The
// transaction is initialized client-side with the public key; settlement stays
// server-side - the signed webhook books the payment exactly as it does for the
// hosted checkout. This script only drives the popup.

frappe.ready(function () {
	var paid = false;

	function set_status(message, kind) {
		var $status = $("#paystack-status");
		$status
			.text(message)
			.prop("hidden", false)
			.removeClass("text-danger text-success")
			.addClass(kind);
	}

	function open_checkout() {
		if (typeof PaystackPop === "undefined") {
			$("#paystack-pay-button").prop("disabled", false);
			set_status(
				__("The payment form could not be loaded. Check your connection and try again."),
				"text-danger"
			);
			return;
		}

		var handler = PaystackPop.setup({
			key: "{{ public_key }}",
			email: "{{ payer_email }}",
			// Paystack charges in the currency's subunit - the server already scaled it
			amount: {{ amount_subunit }},
			ref: "{{ token }}",
			currency: "{{ currency }}",
			// Paystack echoes this back in the webhook's data.metadata - it is how the
			// server resolves the Integration Request to settle
			metadata: { integration_request: "{{ token }}" },
			callback: function () {
				// the webhook is the settlement path; this only confirms the buyer's side
				paid = true;
				$("#paystack-pay-button").prop("disabled", true).text(__("Payment received"));
				set_status(__("Confirming your payment..."), "text-muted");
			},
			onClose: function () {
				if (paid) return;
				$("#paystack-pay-button").prop("disabled", false);
				set_status(__("Payment was not completed. You can try again."), "text-danger");
			},
		});

		handler.openIframe();
	}

	$("#paystack-pay-button").on("click", function () {
		$(this).prop("disabled", true);
		open_checkout();
	});
});