// Copyright (c) 2024, ALYF GmbH and contributors
// For license information, please see license.txt

frappe.ui.form.on("EBICS User", {
	refresh(frm) {
		if (frm.doc.initialized && !frm.doc.bank_keys_activated) {
			frm.dashboard.set_headline(
				__(
					"Please print the attached INI letter, send it to your bank and wait for confirmation. Then verify the bank keys."
				)
			);
		}

		if (!frm.doc.initialized || frappe.boot.developer_mode) {
			frm.add_custom_button(
				__("Initialize"),
				() => {
					frappe.prompt(
						[
							{
								fieldname: "existing_keys_info",
								fieldtype: "HTML",
								hidden: frm.doc.keyring ? 0 : 1,
								options: `<p class="text-warning">${get_existing_keys_info(
									frm
								)}</p>`,
							},
							{
								fieldname: "passphrase",
								label: __("Passphrase"),
								fieldtype: "Password",
								reqd: 1,
								description: __(
									"Set a new password for downloading bank statements from your bank."
								),
							},
							{
								fieldname: "store_passphrase",
								label: __("Store Passphrase"),
								fieldtype: "Check",
								default: 1,
								description: __(
									"Store the passphrase in the ERPNext database to enable automated, regular download of bank statements."
								),
							},
							{
								fieldname: "signature_passphrase",
								label: __("Signature Passphrase"),
								fieldtype: "Password",
								reqd: 1,
								description: __(
									"Set a new password for uploading transactions to your bank."
								),
							},
							{
								fieldname: "info",
								fieldtype: "HTML",
								options: __(
									"Note: When you lose these passwords, you will have to go through the initialization process with your bank again."
								),
							},
						],
						(values) => {
							frappe.call({
								method:
									"banking.ebics.doctype.ebics_user.ebics_user.initialize",
								args: { ebics_user: frm.doc.name, ...values },
								freeze: true,
								freeze_message: __("Initializing..."),
								// A failed try can keep keys and `ini_sent`, so reload after errors too.
								always: () => frm.reload_doc(),
							});
						},
						__("Initialize EBICS User"),
						__("Initialize")
					);
				},
				frm.doc.initialized ? __("Actions") : null
			);
		}

		if (frm.doc.initialized) {
			frm.add_custom_button(
				frm.doc.bank_keys_activated
					? __("Re-verify Bank Keys")
					: __("Verify Bank Keys"),
				async () => {
					let passphrase = null;
					if (!frm.doc.passphrase) {
						passphrase = await ask_for_passphrase();
					}

					const bank_keys = await get_bank_keys(frm.doc.name, passphrase);
					if (!bank_keys) {
						return;
					}

					const message = __(
						"Please confirm that the following keys are identical to the ones mentioned on your bank's letter:"
					);
					frappe.confirm(
						`<p>${message}</p>
						<pre>${bank_keys}</pre>`,
						async () => {
							await confirm_bank_keys(frm.doc.name, passphrase);
							frm.reload_doc();
						}
					);
				},
				frm.doc.bank_keys_activated ? __("Actions") : null
			);
		}

		if (frm.doc.initialized && frm.doc.bank_keys_activated) {
			frm.add_custom_button(__("Download Bank Statements"), () => {
				download_bank_statements(frm.doc.name, !frm.doc.passphrase);
			});

			frm.add_custom_button(
				__("Change Protocol Version"),
				() => {
					const options = [
						{
							label: __("Ebics 2.5 (H004)"),
							value: "H004",
						},
						{
							label: __("Ebics 3.0 (H005)"),
							value: "H005",
						},
					].filter((option) => option.value !== frm.doc.protocol_version);

					frappe.prompt(
						[
							{
								fieldname: "protocol_version",
								label: __("Protocol Version"),
								fieldtype: "Select",
								options: options,
								default: options.length == 1 ? options[0].value : null,
								reqd: true,
							},
							...(frm.doc.passphrase
								? []
								: [
										{
											fieldname: "passphrase",
											label: __("Passphrase"),
											fieldtype: "Password",
											reqd: true,
										},
								  ]),
						],
						(values) => {
							frappe.call({
								type: "PUT",
								method:
									"banking.ebics.doctype.ebics_user.ebics_user.change_protocol_version",
								args: {
									ebics_user: frm.doc.name,
									protocol_version: values.protocol_version,
									passphrase: values.passphrase,
								},
								callback: () => frm.reload_doc(),
							});
						},
						__("Change Protocol Version"),
						__("Change")
					);
				},
				__("Actions")
			);

			frm.add_custom_button(
				__("Suspend Access"),
				() => suspend_access(frm),
				__("Actions")
			);
		}

		// Keys exist after a failed initialization and before the bank keys are verified, too.
		if (frm.doc.keyring) {
			frm.add_custom_button(
				__("Reset Keys"),
				() => reset_keys(frm),
				__("Actions"),
			);
		}
	},
});

function ask_for_passphrase() {
	return new Promise((resolve) => {
		frappe.prompt(
			[
				{
					fieldname: "passphrase",
					label: __("Passphrase"),
					fieldtype: "Password",
					reqd: true,
				},
			],
			(values) => {
				resolve(values.passphrase);
			},
			__("Enter Passphrase"),
			__("Continue")
		);
	});
}

async function get_bank_keys(ebics_user, passphrase) {
	try {
		return await frappe.xcall(
			"banking.ebics.doctype.ebics_user.ebics_user.download_bank_keys",
			{ ebics_user: ebics_user, passphrase: passphrase }
		);
	} catch (e) {
		frappe.show_alert({
			message: e || __("An error occurred"),
			indicator: "red",
		});
	}
}

async function confirm_bank_keys(ebics_user, passphrase) {
	try {
		await frappe.xcall(
			"banking.ebics.doctype.ebics_user.ebics_user.confirm_bank_keys",
			{ ebics_user: ebics_user, passphrase: passphrase }
		);
		frappe.show_alert({
			message: __("Bank keys confirmed"),
			indicator: "green",
		});
	} catch (e) {
		frappe.show_alert({
			message: e || __("An error occurred"),
			indicator: "red",
		});
	}
}

function download_bank_statements(ebics_user, needs_passphrase) {
	const dialog = frappe.prompt(
		[
			{
				fieldname: "from_date",
				label: __("From Date"),
				fieldtype: "Date",
				default: frappe.datetime.now_date(),
				onchange: () => {
					const from_date = dialog.get_value("from_date");
					const empty_disclaimer = __(
						"If no <a href='/app/bank-transaction' target='_blank'>Bank Transactions</a> are created, please check the <a href='/app/error-log' target='_blank'>Error Logs</a>. If there are no errors, the bank likely did not provide any (new) bank statements for this period."
					);
					if (from_date == frappe.datetime.now_date()) {
						dialog.set_df_property(
							"note",
							"options",
							__(
								"We'll try to download new transactions from today, using <code>camt.052</code>."
							) + `<br><br>${empty_disclaimer}`
						);
					} else {
						dialog.set_df_property(
							"note",
							"options",
							__(
								"We'll try to download all transactions of completed days in the selected period, using <code>camt.053</code>."
							) + `<br><br>${empty_disclaimer}`
						);
					}
				},
			},
			{
				fieldname: "to_date",
				label: __("To Date"),
				fieldtype: "Date",
				default: frappe.datetime.now_date(),
			},
			...(needs_passphrase
				? [
						{
							fieldname: "passphrase",
							label: __("Passphrase"),
							fieldtype: "Password",
							reqd: true,
						},
				  ]
				: []),
			{
				fieldname: "note",
				fieldtype: "HTML",
			},
		],
		async (values) => {
			try {
				await frappe.xcall(
					"banking.ebics.doctype.ebics_user.ebics_user.download_bank_statements",
					{
						ebics_user: ebics_user,
						from_date: values.from_date,
						to_date: values.to_date,
						passphrase: values.passphrase,
					}
				);
				frappe.show_alert({
					message: __(
						"Bank statements are being downloaded in the background."
					),
					indicator: "blue",
				});
			} catch (e) {
				frappe.show_alert({
					message: e || __("An error occurred"),
					indicator: "red",
				});
			}
		},
		__("Download Bank Statements"),
		__("Download")
	);
}

function suspend_access(frm) {
	frappe.prompt(
		[
			{
				fieldname: "warning",
				fieldtype: "HTML",
				options: `<p class="text-danger">${__(
					"This asks your bank to suspend the access of this EBICS User (order type SPR) and deletes the keys in this system. You cannot undo this. To use EBICS again, you have to initialize this user with new keys and send a new INI letter to your bank. Your bank may have to reset the user first."
				)}</p>`,
			},
			{
				fieldname: "passphrase",
				label: __("Passphrase"),
				fieldtype: "Password",
				reqd: frm.doc.passphrase ? 0 : 1,
				description: frm.doc.passphrase
					? __("Leave empty to use the stored passphrase.")
					: null,
			},
			{
				fieldname: "signature_passphrase",
				label: __("Signature Passphrase"),
				fieldtype: "Password",
				reqd: 1,
			},
		],
		(values) => {
			frappe.call({
				method: "banking.ebics.doctype.ebics_user.ebics_user.suspend_access",
				args: {
					ebics_user: frm.doc.name,
					signature_passphrase: values.signature_passphrase,
					passphrase: values.passphrase,
				},
				freeze: true,
				freeze_message: __("Suspending access..."),
				callback: () => {
					frappe.show_alert({
						message: __("EBICS access has been suspended."),
						indicator: "green",
					});
					frm.reload_doc();
				},
				error: () => {
					// The access can be suspended even if the request fails. Keep unsaved changes.
					if (!frm.is_dirty()) {
						frm.reload_doc();
					}
				},
			});
		},
		__("Suspend EBICS Access"),
		__("Suspend Access")
	);
}

function reset_keys(frm) {
	const warning = __(
		"This deletes the keys of this EBICS User in this system. It does not tell your bank. You cannot undo this. Use it only if your bank does not accept the keys anymore. If the keys still work, use 'Suspend Access' instead. To use EBICS again, you have to initialize this user with new keys and send a new INI letter to your bank. Your bank may have to reset the user first.",
	);

	frappe.confirm(`<p class="text-danger">${warning}</p>`, () => {
		frappe.call({
			method: "banking.ebics.doctype.ebics_user.ebics_user.reset_keys",
			args: { ebics_user: frm.doc.name },
			freeze: true,
			freeze_message: __("Resetting keys..."),
			callback: () => {
				frappe.show_alert({
					message: __("The keys have been reset."),
					indicator: "green",
				});
				frm.reload_doc();
			},
		});
	});
}

function get_existing_keys_info(frm) {
	let info = __(
<<<<<<< HEAD
		"This EBICS User already has keys from an earlier try. Please enter the same passphrases as in that try. If you forgot them, delete this EBICS User and create a new one."
=======
		"This EBICS User already has keys from an earlier try. Please enter the same passphrases as in that try. If you forgot them, use 'Reset Keys' to delete the keys and initialize again.",
>>>>>>> d1e895b (feat(EBICS User): reset keys without contacting the bank (#517))
	);
	if (frm.doc.ini_sent) {
		info +=
			" " +
			__(
				"The bank already received the old keys, so it may reject the new ones. In that case, ask your bank to reset the user."
			);
	}
	return info;
}
