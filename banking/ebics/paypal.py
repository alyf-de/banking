# Copyright (c) 2026, ALYF GmbH and Contributors
# See license.txt
"""Import the activity report CSV that PayPal exports via Activity → Download."""

import csv
import io
from datetime import datetime

import frappe
from frappe import _


@frappe.whitelist(methods=["POST"])
def upload_paypal_csv():
	frappe.has_permission("Bank Transaction", "create", throw=True)

	file_bytes = frappe.local.uploaded_file
	bank_account = frappe.form_dict.docname

	import_paypal_csv(file_bytes, bank_account)


def import_paypal_csv(file_bytes: bytes, bank_account: str):
	"""Create one Bank Transaction per row of a PayPal activity CSV."""
	gl_account = frappe.db.get_value("Bank Account", bank_account, "account")
	account_currency = frappe.db.get_value("Account", gl_account, "account_currency")

	created = 0
	already_imported = 0
	other_currency = 0
	# PayPal starts the file with a UTF-8 BOM
	csv_content = file_bytes.decode("utf-8-sig")
	for row in csv.DictReader(io.StringIO(csv_content)):
		# Memo rows (e.g. authorizations, holds) do not change the balance
		if row["Balance Impact"] == "Memo":
			continue

		# A PayPal account can hold several currencies. Each currency belongs to
		# its own Bank Account, so the same file can be uploaded to each of them.
		if row["Currency"] != account_currency:
			other_currency += 1
			continue

		if frappe.db.exists(
			"Bank Transaction", {"bank_account": bank_account, "transaction_id": row["Transaction ID"]}
		):
			already_imported += 1
			continue

		create_paypal_bank_transaction(bank_account, row)
		created += 1

	message = _("Created {0} Bank Transactions.").format(created)
	if already_imported:
		message += "<br>" + _("Skipped {0} rows that were already imported.").format(already_imported)
	if other_currency:
		message += "<br>" + _("Skipped {0} rows with a currency other than {1}.").format(
			other_currency, account_currency
		)
	frappe.msgprint(message, title=_("PayPal CSV Upload"))


def create_paypal_bank_transaction(bank_account: str, row: dict):
	net_amount = abs(parse_amount(row["Net"]))
	is_credit = row["Balance Impact"] == "Credit"
	# A negative fee is charged by PayPal. A positive fee is returned by PayPal (e.g. on a refund)
	# and is already part of the net amount, so it is not a bank fee.
	fee = parse_amount(row["Fee"])
	included_fee = -fee if fee < 0 else 0

	bank_transaction = frappe.new_doc("Bank Transaction")
	bank_transaction.bank_account = bank_account
	bank_transaction.date = datetime.strptime(row["Date"], "%d/%m/%Y").date()
	bank_transaction.currency = row["Currency"]
	bank_transaction.deposit = net_amount if is_credit else 0
	bank_transaction.withdrawal = 0 if is_credit else net_amount
	bank_transaction.included_fee = included_fee
	bank_transaction.description = row["Note"]
	bank_transaction.bank_party_name = row["Name"]
	bank_transaction.transaction_id = row["Transaction ID"]
	bank_transaction.insert()
	bank_transaction.submit()


def parse_amount(value: str) -> float:
	"""Parse an amount like "1,659.97" or "-91.32"."""
	return float(value.replace(",", ""))
