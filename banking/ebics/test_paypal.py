# Copyright (c) 2026, ALYF GmbH and Contributors
# See license.txt

import frappe
from frappe.tests import IntegrationTestCase

from banking.ebics.paypal import import_paypal_csv
from banking.klarna_kosma_integration.doctype.bank_reconciliation_tool_beta.test_bank_reconciliation_tool_beta import (
	create_bank,
)
from banking.testing_utils import create_currency_account, get_bank_parent_account

EXTRA_TEST_RECORD_DEPENDENCIES = ["Company"]

# The real export starts with a BOM and has about 40 columns. Keep a few unused ones to check
# that they are ignored.
PAYPAL_CSV = (
	"\ufeff"
	'"Date","Time","TimeZone","Name","Type","Status","Currency","Gross","Fee","Net",'
	'"Transaction ID","Note","Balance Impact"\n'
	'"01/09/2026","10:15:00","CET","Example Customer Ltd.","Express Checkout Payment","Completed",'
	'"EUR","1,000.00","-50.00","950.00","1AB23456CD7890123","Invoice R-2026-001","Credit"\n'
	'"02/09/2026","11:00:00","CET","Example Supplier Inc.","Payment Sent","Completed",'
	'"EUR","-1,659.97","0.00","-1,659.97","2BC34567DE8901234","Order 4711","Debit"\n'
	'"03/09/2026","12:00:00","CET","Example Shop","Authorization","Pending",'
	'"EUR","-20.00","0.00","-20.00","3CD45678EF9012345","","Memo"\n'
)


class TestPayPalImport(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		create_bank("_Test PayPal")
		account = create_currency_account("EUR", get_bank_parent_account(), "_Test_PayPal_EUR")
		cls.bank_account = (
			frappe.new_doc(
				"Bank Account",
				account_name="_Test_PayPal_EUR",
				bank="_Test PayPal",
				is_company_account=1,
				company="_Test Company",
				account=account.name,
			)
			.insert()
			.name
		)

	def tearDown(self):
		frappe.db.delete("Bank Transaction", {"bank_account": self.bank_account})
		super().tearDown()

	def get_bank_transaction(self, transaction_id: str):
		name = frappe.db.get_value(
			"Bank Transaction", {"bank_account": self.bank_account, "transaction_id": transaction_id}
		)
		return frappe.get_doc("Bank Transaction", name)

	def count_bank_transactions(self) -> int:
		return frappe.db.count("Bank Transaction", {"bank_account": self.bank_account})

	def test_credit_row_with_fee(self):
		import_paypal_csv(PAYPAL_CSV.encode(), self.bank_account)

		bank_transaction = self.get_bank_transaction("1AB23456CD7890123")
		self.assertEqual(bank_transaction.docstatus, 1)
		self.assertEqual(str(bank_transaction.date), "2026-09-01")
		self.assertEqual(bank_transaction.deposit, 950)
		self.assertEqual(bank_transaction.withdrawal, 0)
		self.assertEqual(bank_transaction.included_fee, 50)
		self.assertEqual(bank_transaction.currency, "EUR")
		self.assertEqual(bank_transaction.description, "Invoice R-2026-001")
		self.assertEqual(bank_transaction.bank_party_name, "Example Customer Ltd.")

	def test_debit_row_with_thousands_separator(self):
		import_paypal_csv(PAYPAL_CSV.encode(), self.bank_account)

		bank_transaction = self.get_bank_transaction("2BC34567DE8901234")
		self.assertEqual(str(bank_transaction.date), "2026-09-02")
		self.assertEqual(bank_transaction.deposit, 0)
		self.assertEqual(bank_transaction.withdrawal, 1659.97)
		self.assertEqual(bank_transaction.included_fee, 0)
		self.assertEqual(bank_transaction.bank_party_name, "Example Supplier Inc.")

	def test_memo_row_is_skipped(self):
		import_paypal_csv(PAYPAL_CSV.encode(), self.bank_account)

		self.assertFalse(
			frappe.db.exists(
				"Bank Transaction", {"bank_account": self.bank_account, "transaction_id": "3CD45678EF9012345"}
			)
		)
		self.assertEqual(self.count_bank_transactions(), 2)

	def test_upload_again_creates_no_duplicates(self):
		import_paypal_csv(PAYPAL_CSV.encode(), self.bank_account)
		import_paypal_csv(PAYPAL_CSV.encode(), self.bank_account)

		self.assertEqual(self.count_bank_transactions(), 2)

	def test_other_currency_is_skipped(self):
		usd_row = (
			'"04/09/2026","13:00:00","CET","Example Customer Ltd.","Express Checkout Payment","Completed",'
			'"USD","100.00","-3.00","97.00","4DE56789FG0123456","","Credit"\n'
		)

		import_paypal_csv((PAYPAL_CSV + usd_row).encode(), self.bank_account)

		self.assertFalse(
			frappe.db.exists(
				"Bank Transaction", {"bank_account": self.bank_account, "transaction_id": "4DE56789FG0123456"}
			)
		)
		self.assertEqual(self.count_bank_transactions(), 2)

	def test_invalid_amount_is_rejected(self):
		damaged_row = (
			'"05/09/2026","14:00:00","CET","Example Customer Ltd.","Express Checkout Payment","Completed",'
			'"EUR","100.00","N/A","97.00","5EF67890GH1234567","","Credit"\n'
		)

		with self.assertRaises(ValueError):
			import_paypal_csv((PAYPAL_CSV + damaged_row).encode(), self.bank_account)

	def test_returned_fee_is_not_a_bank_fee(self):
		# When a payment is refunded, PayPal returns (part of) the fee as a positive amount
		refund_row = (
			'"06/09/2026","15:00:00","CET","Example Customer Ltd.","Payment Refund","Completed",'
			'"EUR","-100.00","3.00","-97.00","6FG78901HI2345678","","Debit"\n'
		)

		import_paypal_csv((PAYPAL_CSV + refund_row).encode(), self.bank_account)

		bank_transaction = self.get_bank_transaction("6FG78901HI2345678")
		self.assertEqual(bank_transaction.withdrawal, 97)
		self.assertEqual(bank_transaction.included_fee, 0)
