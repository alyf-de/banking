# Copyright (c) 2023, ALYF GmbH and Contributors
# See license.txt
import json
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.test_payment_entry import (
	create_payment_entry,
	create_payment_terms_template_with_discount,
)
from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import (
	make_purchase_invoice,
)
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import (
	create_sales_invoice,
)
from erpnext.accounts.test.accounts_mixin import AccountsTestMixin
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.deprecation_dumpster import PendingFrappeDeprecationWarning
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, nowdate
from hrms.hr.doctype.expense_claim.test_expense_claim import make_expense_claim

from banking.exceptions import CurrencyMismatchError, FullReconciliationRequiredError
from banking.install import create_invoice_request_email_template
from banking.klarna_kosma_integration.doctype.bank_reconciliation_tool_beta.bank_reconciliation_tool_beta import (
	_get_valid_accounting_dimensions,
	auto_reconcile_vouchers,
	bulk_reconcile_vouchers,
	create_journal_entry_bts,
	create_payment_entry_bts,
	get_bank_transactions,
	get_default_invoice_request_hold_date,
	get_invoice_request_defaults,
	get_invoice_request_recipient_email,
	get_linked_payments,
	request_invoice,
	set_bank_transaction_on_hold,
)

test_dependencies = ["Warehouse", "Item", "Account", "Cost Center", "UOM", "Company"]


class TestBankReconciliationToolBeta(AccountsTestMixin, IntegrationTestCase):
	@classmethod
	def setUpClass(cls) -> None:
		super().setUpClass()

		create_custom_field(
			"Sales Invoice", dict(fieldname="custom_ref_no", label="Ref No", fieldtype="Data")
		)  # commits to db internally

		create_bank()
		cls.gl_account = create_bank_gl_account("_Test Bank Reco Tool")
		cls.bank_account = create_bank_account(gl_account=cls.gl_account)
		cls.customer = create_customer(customer_name="ABC Inc.")

		cls.create_item(cls, item_name="Reco Item", company="_Test Company", warehouse="Finished Goods - _TC")

		# Required for the USD-invoice tests, which book USD invoices against INR party accounts.
		frappe.db.set_single_value(
			"Accounts Settings", "allow_multi_currency_invoices_against_single_party_account", 1
		)

		dimension = frappe.get_doc("Accounting Dimension", "Branch")
		dimension.disabled = 0
		dimension.set("dimension_defaults", [])
		dimension.append(
			"dimension_defaults",
			{
				"company": "_Test Company",
				"automatically_post_balancing_accounting_entry": 1,
				"offsetting_account": frappe.db.get_value(
					"Company", "_Test Company", "default_receivable_account"
				),
			},
		)
		dimension.save()

		cls.branch = "_Test Bank Reco Branch"
		frappe.get_doc({"doctype": "Branch", "branch": cls.branch}).insert(ignore_if_duplicate=True)
		create_invoice_request_email_template()
		frappe.db.savepoint(save_point="bank_reco_beta_before_tests")

	@classmethod
	def tearDownClass(cls) -> None:
		dimension = frappe.get_doc("Accounting Dimension", "Branch")
		dimension.set("dimension_defaults", [])
		dimension.disabled = 1
		dimension.save()
		super().tearDownClass()

	def tearDown(self) -> None:
		"""Runs after each test."""
		# Make sure invoices are rolled back to not affect invoice count assertions
		frappe.db.rollback(save_point="bank_reco_beta_before_tests")

	def test_unpaid_invoices_more_than_transaction(self):
		"""
		Test unpaid invoices fully reconcile.
		BT: 150
		SI1, SI2: 100, 100 (200) (partial: 150)
		"""
		doc = create_bank_transaction(
			date=add_days(getdate(), -2), deposit=150, bank_account=self.bank_account
		)
		customer = create_customer()
		si = create_sales_invoice(
			rate=100,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)
		si2 = create_sales_invoice(
			rate=100,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		bulk_reconcile_vouchers(
			doc.name,
			json.dumps(
				[
					{"payment_doctype": "Sales Invoice", "payment_name": si.name},
					{"payment_doctype": "Sales Invoice", "payment_name": si2.name},
				]
			),
		)

		doc.reload()
		self.assertEqual(len(doc.payment_entries), 1)  # 1 PE made against 2 invoices
		self.assertEqual(doc.payment_entries[0].allocated_amount, 150)

		pe = get_pe_references([si.name, si2.name])
		self.assertEqual(pe[0].allocated_amount, 100)
		self.assertEqual(pe[1].allocated_amount, 50)
		# Check if the PE is posted on the same date as the BT
		self.assertEqual(
			doc.date,
			frappe.db.get_value("Payment Entry", doc.payment_entries[0].payment_entry, "posting_date"),
		)

	def test_unpaid_invoices_less_than_transaction(self):
		"""
		Test if unpaid invoices partially reconcile.
		BT: 100
		SI1, SI2: 50, 20 (70)
		"""
		doc = create_bank_transaction(deposit=100, bank_account=self.bank_account)
		customer = create_customer()
		si = create_sales_invoice(
			rate=50,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)
		si2 = create_sales_invoice(
			rate=20,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		bulk_reconcile_vouchers(
			doc.name,
			json.dumps(
				[
					{"payment_doctype": "Sales Invoice", "payment_name": si.name},
					{"payment_doctype": "Sales Invoice", "payment_name": si2.name},
				]
			),
		)

		doc.reload()
		self.assertEqual(doc.payment_entries[0].allocated_amount, 70)
		self.assertEqual(doc.unallocated_amount, 30)

		pe = get_pe_references([si.name, si2.name])
		self.assertEqual(pe[0].allocated_amount, 50)
		self.assertEqual(pe[1].allocated_amount, 20)

	def test_multiple_transactions_one_unpaid_invoice(self):
		"""
		Test if multiple transactions reconcile with one unpaid invoice.
		"""
		bt1 = create_bank_transaction(deposit=100, bank_account=self.bank_account)
		bt2 = create_bank_transaction(deposit=100, bank_account=self.bank_account)

		customer = create_customer()
		si = create_sales_invoice(
			rate=200,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)
		bulk_reconcile_vouchers(
			bt1.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
		)
		bt1.reload()
		si.reload()
		self.assertEqual(bt1.payment_entries[0].allocated_amount, 100)
		self.assertEqual(si.outstanding_amount, 100)

		bulk_reconcile_vouchers(
			bt2.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
		)
		bt2.reload()
		si.reload()
		self.assertEqual(bt2.payment_entries[0].allocated_amount, 100)
		self.assertEqual(si.outstanding_amount, 0)

	def test_single_transaction_multiple_payment_vouchers(self):
		"""
		Test if single transaction partially reconciles with multiple payment vouchers.
		"""
		pe = create_payment_entry(
			payment_type="Receive",
			party_type="Customer",
			party=self.customer,
			paid_from="Debtors - _TC",
			paid_to=self.gl_account,
			paid_amount=50,
			save=1,
			submit=1,
		)
		pe2 = create_payment_entry(
			payment_type="Receive",
			party_type="Customer",
			party=self.customer,
			paid_from="Debtors - _TC",
			paid_to=self.gl_account,
			paid_amount=30,
			save=1,
			submit=1,
		)
		bt = create_bank_transaction(deposit=100, bank_account=self.bank_account)
		bulk_reconcile_vouchers(
			bt.name,
			json.dumps(
				[
					{"payment_doctype": "Payment Entry", "payment_name": pe.name},
					{"payment_doctype": "Payment Entry", "payment_name": pe2.name},
				]
			),
		)

		bt.reload()
		self.assertEqual(bt.payment_entries[0].allocated_amount, 50)
		self.assertEqual(bt.payment_entries[1].allocated_amount, 30)
		self.assertEqual(bt.unallocated_amount, 20)

	def test_multiple_transactions_one_payment_voucher(self):
		"""
		Test if multiple transactions fully reconcile with one payment voucher.
		"""
		pe = create_payment_entry(
			payment_type="Receive",
			party_type="Customer",
			party=self.customer,
			paid_from="Debtors - _TC",
			paid_to=self.gl_account,
			paid_amount=200,
			save=1,
			submit=1,
		)
		bt1 = create_bank_transaction(deposit=100, bank_account=self.bank_account)
		bt2 = create_bank_transaction(deposit=100, bank_account=self.bank_account)
		bulk_reconcile_vouchers(
			bt1.name,
			json.dumps([{"payment_doctype": "Payment Entry", "payment_name": pe.name}]),
		)
		bt1.reload()
		pe.reload()
		self.assertEqual(bt1.payment_entries[0].allocated_amount, 100)
		self.assertEqual(bt1.payment_entries[0].payment_entry, pe.name)
		self.assertEqual(bt1.status, "Reconciled")

		bulk_reconcile_vouchers(
			bt2.name,
			json.dumps([{"payment_doctype": "Payment Entry", "payment_name": pe.name}]),
		)
		bt2.reload()
		pe.reload()
		self.assertEqual(bt2.payment_entries[0].allocated_amount, 100)
		self.assertEqual(bt2.payment_entries[0].payment_entry, pe.name)
		self.assertEqual(bt2.status, "Reconciled")

	def test_pe_against_transaction(self):
		bt = create_bank_transaction(deposit=100, reference_no="abcdef", bank_account=self.bank_account)
		create_payment_entry_bts(
			bank_transaction_name=bt.name,
			party_type="Customer",
			party=self.customer,
			posting_date=bt.date,
			reference_number=bt.reference_number,
			reference_date=bt.date,
		)

		bt.reload()
		self.assertEqual(bt.payment_entries[0].allocated_amount, 100)
		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.status, "Reconciled")

	@patch(
		"banking.klarna_kosma_integration.doctype.bank_reconciliation_tool_beta.bank_reconciliation_tool_beta.get_accounting_dimensions"
	)
	def test_get_valid_accounting_dimensions(self, mock_get_accounting_dimensions):
		mock_get_accounting_dimensions.return_value = ["test_dim", "empty_dim"]
		dimensions_json = json.dumps(
			{
				"test_dim": "DIM-001",
				"empty_dim": "",
				"not_a_real_dimension": "ignored",
			}
		)

		dimensions = _get_valid_accounting_dimensions(dimensions_json)

		mock_get_accounting_dimensions.assert_called_once_with(as_list=True)
		self.assertEqual(dimensions, {"test_dim": "DIM-001"})

	def test_create_journal_entry_bts_applies_accounting_dimensions_to_all_rows(self):
		project_name = frappe.db.get_value("Project", {"project_name": "_Test Bank Reco Project"}, "name")
		if not project_name:
			project_name = (
				frappe.get_doc(
					{
						"doctype": "Project",
						"project_name": "_Test Bank Reco Project",
						"company": "_Test Company",
					}
				)
				.insert()
				.name
			)

		bt = create_bank_transaction(deposit=200, reference_no="jv-dim-test", bank_account=self.bank_account)
		journal_entry = create_journal_entry_bts(
			bank_transaction_name=bt.name,
			party_type="Customer",
			party=self.customer,
			posting_date=bt.date,
			reference_number=bt.reference_number,
			reference_date=bt.date,
			entry_type="Bank Entry",
			second_account=frappe.db.get_value("Company", bt.company, "default_receivable_account"),
			project=project_name,
			cost_center="Main - _TC",
			accounting_dimensions=json.dumps({"branch": self.branch}),
			allow_edit=True,
		)

		self.assertEqual(journal_entry.accounts[0].project, project_name)
		self.assertEqual(journal_entry.accounts[0].cost_center, "Main - _TC")
		self.assertEqual(journal_entry.accounts[0].branch, self.branch)
		self.assertEqual(journal_entry.accounts[0].credit_in_account_currency, 200)
		self.assertEqual(journal_entry.accounts[1].project, project_name)
		self.assertEqual(journal_entry.accounts[1].cost_center, "Main - _TC")
		self.assertEqual(journal_entry.accounts[1].branch, self.branch)
		self.assertEqual(journal_entry.accounts[1].bank_account, self.bank_account)
		self.assertEqual(journal_entry.accounts[1].debit_in_account_currency, 200)

	def test_jv_against_transaction(self):
		bt = create_bank_transaction(deposit=200, reference_no="abcdef123", bank_account=self.bank_account)
		create_journal_entry_bts(
			bank_transaction_name=bt.name,
			party_type="Customer",
			party=self.customer,
			posting_date=bt.date,
			reference_number=bt.reference_number,
			reference_date=bt.date,
			entry_type="Bank Entry",
			second_account=frappe.db.get_value("Company", bt.company, "default_receivable_account"),
		)

		bt.reload()
		self.assertEqual(bt.payment_entries[0].allocated_amount, 200)
		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.status, "Reconciled")

	def test_unpaid_voucher_and_jv_against_transaction(self):
		"""
		Partially reconcile a bank transaction with an unpaid invoice and
		create a journal entry for the remaining amount.
		"""
		bt = create_bank_transaction(deposit=200, reference_no="abcdef123456", bank_account=self.bank_account)
		si = create_sales_invoice(
			rate=50,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		# 50/200 reconciled
		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
		)

		bt.reload()
		self.assertEqual(bt.payment_entries[0].allocated_amount, 50)
		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.unallocated_amount, 150)

		# reconcile remaining 150 with a journal entry
		create_journal_entry_bts(
			bank_transaction_name=bt.name,
			party_type="Customer",
			party=self.customer,
			posting_date=bt.date,
			reference_number=bt.reference_number,
			reference_date=bt.date,
			entry_type="Bank Entry",
			second_account=frappe.db.get_value("Company", bt.company, "default_receivable_account"),
		)

		bt.reload()
		self.assertEqual(bt.payment_entries[1].allocated_amount, 150)
		self.assertEqual(len(bt.payment_entries), 2)
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.unallocated_amount, 0)

	def test_unpaid_expense_claims_fully_reconcile(self):
		"""
		Test if 2 unpaid expense claims fully reconcile against a Bank Transaction.
		Test if they are paid and then the PE is reconciled.
		"""
		bt = create_bank_transaction(
			withdrawal=300, reference_no="expense-cl-001234", bank_account=self.bank_account
		)
		expense_claim = make_expense_claim(
			payable_account=frappe.db.get_value("Company", bt.company, "default_payable_account"),
			amount=200,
			sanctioned_amount=200,
			company=bt.company,
			account="Travel Expenses - _TC",
		)
		expense_claim_2 = make_expense_claim(
			payable_account=frappe.db.get_value("Company", bt.company, "default_payable_account"),
			amount=100,
			sanctioned_amount=100,
			company=bt.company,
			account="Travel Expenses - _TC",
		)
		bulk_reconcile_vouchers(
			bt.name,
			json.dumps(
				[
					{"payment_doctype": "Expense Claim", "payment_name": expense_claim.name},
					{"payment_doctype": "Expense Claim", "payment_name": expense_claim_2.name},
				]
			),
		)

		bt.reload()
		expense_claim.reload()
		expense_claim_2.reload()
		self.assertEqual(bt.payment_entries[0].allocated_amount, 300)  # one PE against 2 expense claims
		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.unallocated_amount, 0)

		self.assertEqual(expense_claim.total_amount_reimbursed, 200)
		self.assertEqual(expense_claim_2.total_amount_reimbursed, 100)

		pe = get_pe_references([expense_claim.name, expense_claim_2.name])
		self.assertEqual(pe[0].allocated_amount, 200)
		self.assertEqual(pe[1].allocated_amount, 100)

	def test_invoice_and_return(self):
		"""Test invoices and returns paid by one bank transaction.

		BT: 200
		SI1, SI2, SI3: -100, -50, 350
		"""
		doc = create_bank_transaction(
			date=add_days(getdate(), -2), deposit=200, bank_account=self.bank_account
		)
		customer = create_customer()
		return_1 = create_sales_invoice(
			rate=100,
			qty=-1,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
			is_return=1,
		)
		return_2 = create_sales_invoice(
			rate=50,
			qty=-1,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
			is_return=1,
		)
		invoice_1 = create_sales_invoice(
			rate=350,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		bulk_reconcile_vouchers(
			doc.name,
			json.dumps(
				[
					{"payment_doctype": "Sales Invoice", "payment_name": return_1.name},
					{"payment_doctype": "Sales Invoice", "payment_name": return_2.name},
					{"payment_doctype": "Sales Invoice", "payment_name": invoice_1.name},
				]
			),
		)

		doc.reload()
		self.assertEqual(len(doc.payment_entries), 1)  # 1 PE made against 3 invoices
		self.assertEqual(doc.payment_entries[0].allocated_amount, 200)

		pe = get_pe_references([return_1.name, return_2.name, invoice_1.name])
		self.assertEqual(pe[0].allocated_amount, -100)
		self.assertEqual(pe[1].allocated_amount, -50)
		self.assertEqual(pe[2].allocated_amount, 350)

		# Check if the PE is posted on the same date as the BT
		self.assertEqual(
			doc.date,
			frappe.db.get_value("Payment Entry", doc.payment_entries[0].payment_entry, "posting_date"),
		)

	def test_auto_reconciliation(self):
		"""
		Test auto reconciliation between a bank transaction and a payment entry.
		"""
		day_before_yesterday = add_days(getdate(), -2)
		bt = create_bank_transaction(
			date=day_before_yesterday,
			deposit=300,
			reference_no="Test001",
			bank_account=self.bank_account,
		)
		create_payment_entry(
			payment_type="Receive",
			party_type="Customer",
			party=self.customer,
			paid_from="Debtors - _TC",
			paid_to=self.gl_account,
			paid_amount=250,
			save=1,
			submit=1,
		)

		auto_reconcile_vouchers(
			bank_account=self.bank_account,
			from_date=day_before_yesterday,
			to_date=add_days(getdate(), 1),
		)
		bt.reload()

		self.assertEqual(bt.payment_entries[0].allocated_amount, 250)
		self.assertEqual(bt.status, "Unreconciled")
		self.assertEqual(bt.unallocated_amount, 50)

	def test_multi_party_reconciliation(self):
		bt = create_bank_transaction(
			deposit=150,
			bank_account=self.bank_account,
			reference_no="multi-party",
			reference_date=getdate(),
		)
		customer = create_customer()
		si = create_sales_invoice(
			rate=50,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)
		si2 = create_sales_invoice(
			rate=200,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)
		bulk_reconcile_vouchers(
			bt.name,
			json.dumps(
				[
					{
						"payment_doctype": "Sales Invoice",
						"payment_name": si.name,
						"party": customer,
					},
					{
						"payment_doctype": "Sales Invoice",
						"payment_name": si2.name,
						"party": self.customer,
					},
				]
			),
			reconcile_multi_party=True,
		)
		bt.reload()
		si.reload()
		si2.reload()

		je = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)

		self.assertEqual(len(je.accounts), 3)
		self.assertEqual(je.voucher_type, "Bank Entry")
		self.assertEqual(je.accounts[0].account, si.debit_to)
		self.assertEqual(je.accounts[0].credit, 50)
		self.assertEqual(je.accounts[0].party_type, "Customer")
		self.assertEqual(je.accounts[0].party, si.customer)
		self.assertEqual(je.accounts[0].reference_type, "Sales Invoice")
		self.assertEqual(je.accounts[0].reference_name, si.name)
		self.assertEqual(je.accounts[1].account, si2.debit_to)
		self.assertEqual(je.accounts[1].credit, 100)
		self.assertEqual(je.accounts[1].party_type, "Customer")
		self.assertEqual(je.accounts[1].party, si2.customer)
		self.assertEqual(je.accounts[1].reference_type, "Sales Invoice")
		self.assertEqual(je.accounts[1].reference_name, si2.name)
		self.assertEqual(
			je.accounts[2].account,
			frappe.db.get_value("Bank Account", bt.bank_account, "account"),
		)
		self.assertEqual(je.accounts[2].debit, 150)
		self.assertEqual(je.total_debit, 150)
		self.assertEqual(je.total_credit, 150)

		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.payment_entries[0].allocated_amount, 150)
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.payment_entries[0].payment_document, "Journal Entry")

		self.assertEqual(si.outstanding_amount, 0)
		self.assertEqual(si2.outstanding_amount, 100)

	def test_multi_party_reconciliation_of_returns(self):
		"""Returns of different parties settled by one deposit book a positive Journal Entry.

		BT deposit equals the refunded total of two return Purchase Invoices
		of different suppliers.
		"""
		supplier_a = create_supplier("_Test Reco Return Supplier A")
		supplier_b = create_supplier("_Test Reco Return Supplier B")
		return_1 = make_purchase_invoice(
			supplier=supplier_a,
			rate=100,
			qty=-1,
			is_return=1,
			cost_center="_Test Cost Center - _TC",
		)
		return_2 = make_purchase_invoice(
			supplier=supplier_b,
			rate=50,
			qty=-1,
			is_return=1,
			cost_center="_Test Cost Center - _TC",
		)
		refund_1 = abs(return_1.outstanding_amount)
		refund_2 = abs(return_2.outstanding_amount)
		bt = create_bank_transaction(
			deposit=refund_1 + refund_2,
			bank_account=self.bank_account,
			reference_no="multi-party-returns",
			reference_date=getdate(),
		)

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps(
				[
					{
						"payment_doctype": "Purchase Invoice",
						"payment_name": return_1.name,
						"party": supplier_a,
					},
					{
						"payment_doctype": "Purchase Invoice",
						"payment_name": return_2.name,
						"party": supplier_b,
					},
				]
			),
			reconcile_multi_party=True,
		)
		bt.reload()

		je = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(je.accounts[0].credit, refund_1)
		self.assertEqual(je.accounts[1].credit, refund_2)
		self.assertEqual(je.accounts[2].debit, refund_1 + refund_2)
		self.assertEqual(je.total_debit, refund_1 + refund_2)
		self.assertEqual(je.total_credit, refund_1 + refund_2)

		self.assertEqual(bt.payment_entries[0].allocated_amount, refund_1 + refund_2)
		self.assertEqual(bt.unallocated_amount, 0)
		self.assertEqual(bt.status, "Reconciled")

	def test_multi_party_reconciliation_of_oversized_returns(self):
		"""Returns exceeding the deposit are capped at the unallocated amount."""
		supplier_a = create_supplier("_Test Reco Big Return Supplier A")
		supplier_b = create_supplier("_Test Reco Big Return Supplier B")
		return_1 = make_purchase_invoice(
			supplier=supplier_a,
			rate=100,
			qty=-1,
			is_return=1,
			cost_center="_Test Cost Center - _TC",
		)
		return_2 = make_purchase_invoice(
			supplier=supplier_b,
			rate=50,
			qty=-1,
			is_return=1,
			cost_center="_Test Cost Center - _TC",
		)
		refund_1 = abs(return_1.outstanding_amount)
		bt = create_bank_transaction(
			deposit=refund_1,  # covers only the first return
			bank_account=self.bank_account,
			reference_no="oversized-multi-party-returns",
			reference_date=getdate(),
		)

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps(
				[
					{
						"payment_doctype": "Purchase Invoice",
						"payment_name": return_1.name,
						"party": supplier_a,
					},
					{
						"payment_doctype": "Purchase Invoice",
						"payment_name": return_2.name,
						"party": supplier_b,
					},
				]
			),
			reconcile_multi_party=True,
		)
		bt.reload()

		je = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(je.total_debit, refund_1)
		self.assertEqual(je.total_credit, refund_1)
		self.assertEqual(je.accounts[-1].debit, refund_1)  # bank row matches the deposit

		self.assertEqual(bt.payment_entries[0].allocated_amount, refund_1)
		self.assertEqual(bt.unallocated_amount, 0)
		self.assertEqual(bt.status, "Reconciled")

		return_2.reload()
		self.assertEqual(return_2.outstanding_amount, -50)  # untouched

	def test_configurable_reference_field(self):
		"""Test if configured reference field is considered."""
		settings = frappe.get_single("Banking Settings")
		settings.append("reference_fields", {"document_type": "Sales Invoice", "field_name": "custom_ref_no"})
		settings.save()

		bt = create_bank_transaction(
			date=getdate(),
			deposit=300,
			reference_no="ORD-WXL-03456",
			bank_account=self.bank_account,
			description="Payment for Order: ORD-WXL-03456 | 300 | Thank you",
		)
		si = create_sales_invoice(
			rate=300,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
			do_not_submit=True,
		)
		si.custom_ref_no = "ORD-WXL-03456"
		si.submit()

		si2 = create_sales_invoice(
			rate=20,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
			do_not_submit=True,
		)
		si2.custom_ref_no = "ORD-WXL-15467"
		si2.submit()

		matched_vouchers = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices"],
		)
		first_match, second_match = matched_vouchers[0], matched_vouchers[1]

		# Get linked payments and check if the custom field value is present
		self.assertEqual(len(matched_vouchers), 2)
		self.assertEqual(first_match["reference_no"], si.custom_ref_no)
		self.assertEqual(first_match["name"], si.name)
		self.assertEqual(first_match["rank"], 6)
		self.assertEqual(first_match["ref_in_desc_match"], 1)
		self.assertEqual(first_match["reference_number_match"], 1)
		self.assertEqual(second_match["ref_in_desc_match"], 0)
		self.assertEqual(second_match["reference_number_match"], 0)
		#  Check if ranking across another SI is correct
		self.assertEqual(second_match["reference_no"], si2.custom_ref_no)
		self.assertEqual(second_match["name"], si2.name)
		self.assertEqual(second_match["rank"], 3)
		self.assertEqual(second_match["ref_in_desc_match"], 0)

	def test_no_configurable_reference_field(self):
		"""Test if Name is considered as the reference field if not configured."""
		bt = create_bank_transaction(
			date=getdate(),
			deposit=300,
			reference_no="Test001",
			bank_account=self.bank_account,
			description="Payment for Order: ORD-WXL-03456 | 300 | Thank you",
		)
		si = create_sales_invoice(
			rate=300,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
			do_not_submit=True,
		)
		si.custom_ref_no = "ORD-WXL-03456"
		si.submit()

		matched_vouchers = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices"],
		)
		first_match = matched_vouchers[0]

		# Get linked payments and check if the custom field value is present
		self.assertEqual(len(matched_vouchers), 1)
		self.assertEqual(first_match["reference_no"], si.name)
		self.assertEqual(first_match["name"], si.name)
		self.assertEqual(first_match["rank"], 4)
		self.assertEqual(first_match["amount_match"], 1)
		self.assertEqual(first_match["ref_in_desc_match"], 0)

	def test_default_reference_field_matches_bank_transaction_reference_number(self):
		si = create_sales_invoice(
			rate=300,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)
		bt = create_bank_transaction(
			date=getdate(),
			deposit=300,
			reference_no=si.name,
			bank_account=self.bank_account,
			description="Customer transfer",
		)

		matched_vouchers = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices"],
		)
		first_match = matched_vouchers[0]

		self.assertEqual(first_match["reference_no"], si.name)
		self.assertEqual(first_match["name"], si.name)
		self.assertEqual(first_match["rank"], 5)
		self.assertEqual(first_match["reference_number_match"], 1)

	def test_legacy_date_filters_emit_deprecation_warning(self):
		bt = create_bank_transaction(deposit=300, bank_account=self.bank_account)

		with self.assertWarns(PendingFrappeDeprecationWarning):
			get_linked_payments(
				bank_transaction_name=bt.name,
				document_types=["sales_invoice", "unpaid_invoices"],
				from_date=add_days(getdate(), -1),
				to_date=add_days(getdate(), 1),
			)

	def test_split_jv_match_against_transaction(self):
		"""
		Test if a split JV shows up as a single consolidated row in the tool
		and fully reconciles the Bank Transaction.
		"""
		bt = create_bank_transaction(deposit=200, reference_no="abcdef123", bank_account=self.bank_account)
		journal_entry = create_journal_entry_bts(
			bank_transaction_name=bt.name,
			party_type="Customer",
			party=self.customer,
			posting_date=bt.date,
			reference_number=bt.reference_number,
			reference_date=bt.date,
			entry_type="Bank Entry",
			second_account=frappe.db.get_value("Company", bt.company, "default_receivable_account"),
			allow_edit=True,
		)

		# Detach from Edit-in-Full-Page auto-reconcile so matching can be tested independently
		journal_entry.db_set("created_from_bank_transaction", None)
		journal_entry.created_from_bank_transaction = None
		bt.db_set({"reserved_voucher_type": None, "reserved_voucher": None})

		# Split the JV Row into two
		journal_entry.accounts[1].debit_in_account_currency = 100
		journal_entry.append(
			"accounts",
			{
				"account": frappe.get_value("Bank Account", bt.bank_account, "account"),
				"bank_account": bt.bank_account,
				"credit_in_account_currency": 0.0,
				"debit_in_account_currency": 100,
				"cost_center": journal_entry.accounts[1].cost_center,
			},
		)
		journal_entry.submit()

		matched_vouchers = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["journal_entry"],
		)
		first_match = matched_vouchers[0]

		self.assertEqual(len(matched_vouchers), 1)
		self.assertEqual(first_match["reference_no"], bt.reference_number)
		self.assertEqual(first_match["name"], journal_entry.name)
		self.assertEqual(first_match["paid_amount"], 200.0)

	def test_unreconcile_reoffers_fee_journal_entry(self):
		"""Withdrawal fee JEs must be offered again once unreconciled from the BT."""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		bank = create_bank("Citi Bank Fee Reoffer", swift_number="CITIUS36")
		gl_account = create_bank_gl_account("_Test Fee Reoffer Bank - _TC")
		fee_account = create_bank_gl_account("_Test Fee Reoffer Offset - _TC")
		bank_account = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": "Fee Reoffer Account",
				"bank": bank.name,
				"account": gl_account,
				"bank_fee_account": fee_account,
				"company": "_Test Company",
				"is_company_account": 1,
			}
		).insert()

		bt = frappe.get_doc(
			{
				"doctype": "Bank Transaction",
				"company": "_Test Company",
				"description": "Withdrawal with auto-generated fee entry",
				"date": getdate(),
				"withdrawal": 5.0,
				"included_fee": 1.0,
				"currency": "INR",
				"bank_account": bank_account.name,
				"reference_number": "FEE-FILTER-002",
			}
		).insert()
		bt.submit()
		bt.reload()

		self.assertEqual(len(bt.payment_entries), 1)
		fee_journal_entry = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(str(fee_journal_entry.clearance_date), str(bt.date))

		bt.remove_payment_entries()
		bt.reload()
		fee_journal_entry.reload()

		self.assertEqual(bt.status, "Unreconciled")
		self.assertFalse(bt.payment_entries)
		self.assertIsNone(fee_journal_entry.clearance_date)

		matched_vouchers = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["journal_entry"],
		)
		matched_names = [voucher["name"] for voucher in matched_vouchers]

		self.assertIn(fee_journal_entry.name, matched_names)
		self.assertEqual(matched_vouchers[0]["paid_amount"], 1.0)

	def test_cheque_number_linked_journal_entry_is_excluded_from_matches(self):
		"""Cheque-number-linked custom JEs must stay hidden."""
		bt = create_bank_transaction(
			date=getdate(),
			withdrawal=200,
			bank_account=self.bank_account,
			reference_no="CUSTOM-JE-001",
		)
		journal_entry = create_journal_entry_bts(
			bank_transaction_name=bt.name,
			party_type="Customer",
			party=self.customer,
			posting_date=bt.date,
			reference_number=bt.name,
			reference_date=bt.date,
			entry_type="Bank Entry",
			second_account=frappe.db.get_value("Company", bt.company, "default_receivable_account"),
			allow_edit=True,
		)
		journal_entry.db_set("created_from_bank_transaction", None)
		journal_entry.created_from_bank_transaction = None
		bt.db_set({"reserved_voucher_type": None, "reserved_voucher": None})
		journal_entry.submit()

		self.assertFalse(journal_entry.is_system_generated)
		self.assertFalse(
			frappe.db.exists(
				"Journal Entry Account",
				{
					"parent": journal_entry.name,
					"reference_type": "Bank Transaction",
					"reference_name": bt.name,
				},
			)
		)

		matched_vouchers = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["journal_entry"],
		)
		matched_names = [voucher["name"] for voucher in matched_vouchers]

		self.assertNotIn(journal_entry.name, matched_names)

	def test_usd_purchase_invoice_paid_in_usd(self):
		"""Reconcile a USD Purchase Invoice via a USD bank account.

		Invoice: 100 USD, payable account in company currency (INR).
		Bank Transaction: 100 USD withdrawal.
		Expected: invoice fetched with 100 USD outstanding (converted from 8000 INR),
		multi-currency PE with paid_amount=100 USD, full reconciliation.
		"""
		_gl_account, usd_bank_account = setup_usd_bank()
		supplier = create_supplier("USD Supplier Inc.", "USD")
		create_currency_exchange("USD", "INR", 80)

		pi = make_purchase_invoice(
			supplier=supplier,
			currency="USD",
			conversion_rate=80,
			rate=100,
			qty=1,
			cost_center="_Test Cost Center - _TC",
		)

		bt = create_bank_transaction(
			withdrawal=100,
			bank_account=usd_bank_account,
			currency="USD",
		)

		# Verify the invoice is fetched with the correct outstanding and currency
		matched = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["purchase_invoice", "unpaid_invoices"],
		)
		pi_match = next(m for m in matched if m["name"] == pi.name)
		self.assertEqual(pi_match["paid_amount"], 100)  # converted from 8000 INR
		self.assertEqual(pi_match["currency"], "USD")

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}]),
		)

		bt.reload()
		pi.reload()

		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.unallocated_amount, 0)
		self.assertEqual(pi.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 100)
		self.assertEqual(pe.paid_from_account_currency, "USD")
		self.assertEqual(pe.paid_to_account_currency, "INR")

	def test_usd_purchase_invoice_paid_in_company_currency(self):
		"""Reconcile a USD Purchase Invoice via an INR bank account.

		Invoice: 100 USD (= 8000 INR outstanding), payable account in INR.
		Bank Transaction: 8000 INR withdrawal.
		Expected: invoice fetched with 8000 INR outstanding (unchanged),
		same-currency PE with paid_amount=8000 INR, full reconciliation.
		"""
		supplier = create_supplier("USD Supplier Inc.", "USD")

		pi = make_purchase_invoice(
			supplier=supplier,
			currency="USD",
			conversion_rate=80,
			rate=100,
			qty=1,
			cost_center="_Test Cost Center - _TC",
		)

		bt = create_bank_transaction(
			withdrawal=8000,
			bank_account=self.bank_account,
		)

		# Verify the invoice is fetched with unchanged INR outstanding
		matched = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["purchase_invoice", "unpaid_invoices"],
		)
		pi_match = next(m for m in matched if m["name"] == pi.name)
		self.assertEqual(pi_match["paid_amount"], 8000)  # INR, unchanged
		self.assertEqual(pi_match["currency"], "INR")

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}]),
		)

		bt.reload()
		pi.reload()

		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.unallocated_amount, 0)
		self.assertEqual(pi.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 8000)
		self.assertEqual(pe.paid_from_account_currency, "INR")
		self.assertEqual(pe.paid_to_account_currency, "INR")

	def test_usd_sales_invoice_paid_in_usd(self):
		"""Reconcile a USD Sales Invoice via a USD bank account.

		Invoice: 100 USD, receivable account in company currency (INR).
		Bank Transaction: 100 USD deposit.
		Expected: invoice fetched with 100 USD outstanding (converted from 8000 INR),
		multi-currency PE with received_amount=100 USD, full reconciliation.
		"""
		_gl_account, usd_bank_account = setup_usd_bank()
		customer = create_customer("USD Client Inc.", "USD")
		create_currency_exchange("USD", "INR", 80)

		si = create_sales_invoice(
			customer=customer,
			currency="USD",
			conversion_rate=80,
			rate=100,
			warehouse="Finished Goods - _TC",
			cost_center="Main - _TC",
			item="Reco Item",
		)

		bt = create_bank_transaction(
			deposit=100,
			bank_account=usd_bank_account,
			currency="USD",
		)

		# Verify the invoice is fetched with the correct outstanding and currency
		matched = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices"],
		)
		si_match = next(m for m in matched if m["name"] == si.name)
		self.assertEqual(si_match["paid_amount"], 100)  # converted from 8000 INR
		self.assertEqual(si_match["currency"], "USD")

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
		)

		bt.reload()
		si.reload()

		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.unallocated_amount, 0)
		self.assertEqual(si.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.received_amount, 100)
		self.assertEqual(pe.paid_from_account_currency, "INR")
		self.assertEqual(pe.paid_to_account_currency, "USD")

	def test_usd_sales_invoice_paid_in_inr_with_fee(self):
		"""Company-currency bank fees can be represented as PE deductions."""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		fee_gl_account = create_bank_gl_account("_Test INR Bank Fee USD Invoice GL")
		fee_expense_account = create_bank_gl_account("_Test INR Bank Fee USD Invoice Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="INR Account With USD Invoice Fee",
			bank_fee_account=fee_expense_account,
		)
		customer = create_customer("USD Invoice Fee Client", "USD")

		si = create_sales_invoice(
			customer=customer,
			currency="USD",
			conversion_rate=80,
			rate=100,
			warehouse="Finished Goods - _TC",
			cost_center="Main - _TC",
			item="Reco Item",
		)
		bt = create_bank_transaction(
			deposit=7987,
			included_fee=13,
			bank_account=bank_account_with_fee,
		)

		matched = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices", "exact_match"],
		)
		si_match = next(m for m in matched if m["name"] == si.name)
		self.assertEqual(si_match["paid_amount"], 8000)
		self.assertEqual(si_match["currency"], "INR")

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.unallocated_amount, 0)
		self.assertEqual(si.outstanding_amount, 0)
		self.assertEqual(bt.payment_entries[0].payment_document, "Payment Entry")
		self.assertEqual(bt.payment_entries[0].allocated_amount, 7987)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 7987)
		self.assertEqual(pe.received_amount, 7987)
		self.assertEqual(pe.difference_amount, 0)

		fee_deductions = [row for row in pe.deductions if row.account == fee_expense_account]
		self.assertEqual(len(fee_deductions), 1)
		self.assertEqual(fee_deductions[0].amount, 13)
		self.assertFalse(fee_deductions[0].is_exchange_gain_loss)

	def test_manual_fx_included_fee_deposit_adds_pe_deduction(self):
		"""Manual FX reconciliation must still book the included fee deduction."""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		fee_gl_account = create_bank_gl_account("_Test Manual FX Fee Bank GL")
		fee_expense_account = create_bank_gl_account("_Test Manual FX Fee Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Manual FX Account With Fee",
			bank_fee_account=fee_expense_account,
		)
		usd_receivable_account = frappe.get_doc(
			{
				"doctype": "Account",
				"company": "_Test Company",
				"parent_account": "Accounts Receivable - _TC",
				"account_type": "Receivable",
				"is_group": 0,
				"account_name": "Manual FX USD Receivable - _TC",
				"account_currency": "USD",
			}
		).insert()
		customer = create_customer("Manual FX Fee Customer", "USD")
		create_currency_exchange("USD", "INR", 80)

		si = create_sales_invoice(
			customer=customer,
			debit_to=usd_receivable_account.name,
			currency="USD",
			conversion_rate=80,
			rate=100,
			warehouse="Finished Goods - _TC",
			cost_center="Main - _TC",
			item="Reco Item",
		)
		bt = create_bank_transaction(
			deposit=7987,
			included_fee=13,
			bank_account=bank_account_with_fee,
		)

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
			extra_params={
				"manual_reconcile_amounts": {
					"source_amount": 7987,
					"exchange_rate": 0.0125,
					"target_amount": 100,
					"source_currency": "INR",
					"target_currency": "USD",
				}
			},
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.payment_entries[0].payment_document, "Payment Entry")
		self.assertEqual(bt.payment_entries[0].allocated_amount, 7987)
		self.assertEqual(si.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		fee_deductions = [row for row in pe.deductions if row.account == fee_expense_account]
		self.assertEqual(len(fee_deductions), 1)
		self.assertEqual(fee_deductions[0].amount, 13)
		self.assertFalse(fee_deductions[0].is_exchange_gain_loss)

	def test_rejects_foreign_fee(self):
		"""PE deductions are company-currency only, but this BT fee is in USD."""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		bank = create_bank("Citi Bank USD Fee", swift_number="CITIUS37")
		gl_account = create_bank_gl_account("_Test USD Bank Fee Reco", "USD")
		fee_account = create_bank_gl_account("_Test USD Bank Fee Expense Reco", "USD")
		usd_bank_account = create_bank_account(
			bank.name,
			gl_account,
			"USD Reco Fee Account",
			bank_fee_account=fee_account,
		)
		customer = create_customer("USD Fee Client Inc.", "USD")
		create_currency_exchange("USD", "INR", 90)

		si = create_sales_invoice(
			customer=customer,
			currency="USD",
			conversion_rate=80,
			rate=113,
			warehouse="Finished Goods - _TC",
			cost_center="Main - _TC",
			item="Reco Item",
		)
		bt = create_bank_transaction(
			deposit=100,
			included_fee=13,
			bank_account=usd_bank_account,
			currency="USD",
		)

		matched = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices", "exact_match"],
		)
		si_match = next(m for m in matched if m["name"] == si.name)
		self.assertEqual(si_match["paid_amount"], 113)

		frappe.db.savepoint("before_multicurrency_included_fee_reconcile")
		with self.assertRaises(CurrencyMismatchError):
			bulk_reconcile_vouchers(
				bt.name,
				json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
			)
		frappe.db.rollback(save_point="before_multicurrency_included_fee_reconcile")

		bt.reload()
		si.reload()

		self.assertFalse(bt.payment_entries)
		self.assertEqual(bt.unallocated_amount, 100)
		self.assertEqual(si.outstanding_amount, 9040)

	def test_usd_sales_invoice_paid_in_company_currency(self):
		"""Reconcile a USD Sales Invoice via an INR bank account.

		Invoice: 100 USD (= 8000 INR outstanding), receivable account in INR.
		Bank Transaction: 8000 INR deposit.
		Expected: invoice fetched with 8000 INR outstanding (unchanged),
		same-currency PE with paid_amount=8000 INR, full reconciliation.
		"""
		customer = create_customer("USD Client Inc.", "USD")

		si = create_sales_invoice(
			customer=customer,
			currency="USD",
			conversion_rate=80,
			rate=100,
			warehouse="Finished Goods - _TC",
			cost_center="Main - _TC",
			item="Reco Item",
		)

		bt = create_bank_transaction(
			deposit=8000,
			bank_account=self.bank_account,
		)

		# Verify the invoice is fetched with unchanged INR outstanding
		matched = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices"],
		)
		si_match = next(m for m in matched if m["name"] == si.name)
		self.assertEqual(si_match["paid_amount"], 8000)  # INR, unchanged
		self.assertEqual(si_match["currency"], "INR")

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
		)

		bt.reload()
		si.reload()

		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.unallocated_amount, 0)
		self.assertEqual(si.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 8000)
		self.assertEqual(pe.paid_from_account_currency, "INR")
		self.assertEqual(pe.paid_to_account_currency, "INR")

	def test_usd_jv_against_eur_company(self):
		"""Test if the tool can create a USD Journal Entry against a EUR company."""
		bank = create_bank("Citi Bank USD", swift_number="CITIUS34")
		gl_account = create_bank_gl_account("_Test USD Bank Reco Tool", "USD")
		usd_receivable_account = frappe.get_doc(
			{
				"doctype": "Account",
				"company": "_Test Company",
				"parent_account": "Accounts Receivable - _TC",
				"account_type": "Receivable",
				"is_group": 0,
				"account_name": "USD Receivable - _TC",
				"account_currency": "USD",
			}
		).insert()
		bank_account = create_bank_account(bank.name, gl_account, "USD Account")
		customer = create_customer(customer_name="USD Inc.", currency="USD")

		bt = create_bank_transaction(
			date=getdate(),
			deposit=200,
			reference_no="usd-jv-001",
			bank_account=bank_account,
			currency="USD",
			description="USD Inc.",
		)

		create_journal_entry_bts(
			bank_transaction_name=bt.name,
			party_type="Customer",
			party=customer,
			posting_date=bt.date,
			reference_number=bt.reference_number,
			reference_date=bt.date,
			entry_type="Bank Entry",
			second_account=usd_receivable_account.name,
		)

		bt.reload()
		self.assertEqual(bt.payment_entries[0].payment_document, "Journal Entry")

		journal_entry = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)

		self.assertTrue(journal_entry.multi_currency)
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.payment_entries[0].allocated_amount, 200)

	def test_included_fee_deposit_creates_jv_with_fee_row(self):
		"""Reconciling a deposit with included_fee must create a JE that settles
		the full invoice amount (deposit + fee) and books the fee to the bank fee account.

		BT: deposit=75, included_fee=5
		SI: 80
		Expected JE: Dr Bank 75, Dr Bank Fees 5, Cr Receivable 80
		"""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		fee_gl_account = create_bank_gl_account("_Test Bank Fee Reco GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Reco Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Fee",
			bank_fee_account=fee_expense_account,
		)

		bt = create_bank_transaction(
			deposit=75,
			included_fee=5,
			bank_account=bank_account_with_fee,
		)
		customer = create_customer()
		si = create_sales_invoice(
			rate=80,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		matched = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices", "exact_match"],
		)
		si_match = next(m for m in matched if m["name"] == si.name)
		self.assertEqual(si_match["paid_amount"], 80)

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
		)

		bt.reload()
		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.payment_entries[0].payment_document, "Journal Entry")
		self.assertEqual(bt.payment_entries[0].allocated_amount, 75)
		self.assertEqual(bt.status, "Reconciled")

		je = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(je.docstatus, 1)

		accounts = {}
		for row in je.accounts:
			accounts[row.account] = row

		# Bank debited for deposit amount only
		self.assertEqual(accounts[fee_gl_account].debit_in_account_currency, 75)
		# Fee account debited for the included fee
		self.assertEqual(accounts[fee_expense_account].debit_in_account_currency, 5)

		si.reload()
		self.assertEqual(si.outstanding_amount, 0)

	def test_included_fee_deposit_rejects_partial_reconciliation(self):
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		fee_gl_account = create_bank_gl_account("_Test Bank Fee Partial GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Partial Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Partial Fee",
			bank_fee_account=fee_expense_account,
		)

		bt = create_bank_transaction(
			deposit=110,
			included_fee=13,
			bank_account=bank_account_with_fee,
		)
		customer = create_customer("Fee Partial Customer")
		si = create_sales_invoice(
			rate=120,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		with self.assertRaises(FullReconciliationRequiredError):
			bulk_reconcile_vouchers(
				bt.name,
				json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
			)

		bt.reload()
		si.reload()
		self.assertFalse(bt.payment_entries)
		self.assertEqual(bt.unallocated_amount, 110)
		self.assertEqual(si.outstanding_amount, 120)

	def test_included_fee_deposit_rejects_followup_reconciliation(self):
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		fee_gl_account = create_bank_gl_account("_Test Bank Fee Followup GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Followup Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Followup Fee",
			bank_fee_account=fee_expense_account,
		)

		bt = create_bank_transaction(
			deposit=110,
			included_fee=13,
			bank_account=bank_account_with_fee,
		)
		customer = create_customer("Fee Followup Customer")
		si = create_sales_invoice(
			rate=120,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)
		si2 = create_sales_invoice(
			rate=120,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		bt.append(
			"payment_entries",
			{
				"payment_document": "Sales Invoice",
				"payment_entry": si.name,
				"allocated_amount": 107,
			},
		)
		bt.allocated_amount = 107
		bt.unallocated_amount = 3
		bt.save()

		with self.assertRaises(FullReconciliationRequiredError):
			bulk_reconcile_vouchers(
				bt.name,
				json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si2.name}]),
			)

		si2.reload()
		self.assertEqual(si2.outstanding_amount, 120)

	def test_included_fee_deposit_ignores_fee_when_disabled(self):
		"""With the global feature flag disabled, deposit-side included fees must
		not affect exact matching or reconciliation."""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 0)

		fee_gl_account = create_bank_gl_account("_Test Bank Fee Disabled GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Disabled Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Disabled Fee Flag",
			bank_fee_account=fee_expense_account,
		)

		bt = create_bank_transaction(
			deposit=75,
			included_fee=5,
			bank_account=bank_account_with_fee,
		)
		customer = create_customer("Fee Flag Disabled Customer")
		si = create_sales_invoice(
			rate=75,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)
		si_with_fee = create_sales_invoice(
			rate=80,
			warehouse="Finished Goods - _TC",
			customer=customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		matched = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["sales_invoice", "unpaid_invoices", "exact_match"],
		)
		matched_names = [voucher["name"] for voucher in matched]
		self.assertIn(si.name, matched_names)
		self.assertNotIn(si_with_fee.name, matched_names)

		bulk_reconcile_vouchers(
			bt.name,
			json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
		)

		bt.reload()
		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.payment_entries[0].payment_document, "Payment Entry")
		self.assertEqual(bt.payment_entries[0].allocated_amount, 75)
		self.assertEqual(bt.status, "Reconciled")

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.docstatus, 1)
		self.assertFalse(pe.deductions)

		si.reload()
		si_with_fee.reload()
		self.assertEqual(si.outstanding_amount, 0)
		self.assertEqual(si_with_fee.outstanding_amount, 80)

	def test_get_bank_transactions_exposes_deposit_fee_for_unpaid_invoices_only(self):
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		fee_gl_account = create_bank_gl_account("_Test Reco Amount Fee GL")
		fee_expense_account = create_bank_gl_account("_Test Reco Amount Fee Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Reco Amount Fee Account",
			bank_fee_account=fee_expense_account,
		)
		bt = create_bank_transaction(
			deposit=75,
			included_fee=5,
			bank_account=bank_account_with_fee,
		)

		transactions = get_bank_transactions(bank_account=bank_account_with_fee)
		row = next(transaction for transaction in transactions if transaction.name == bt.name)
		self.assertEqual(row.included_fee, 5)
		self.assertEqual(row.included_fee_for_reconciliation, 5)
		self.assertIsNone(row.get("reconcilable_amount"))

		# Flag off → fee not exposed for Match unpaid-invoice budget
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 0)
		transactions = get_bank_transactions(bank_account=bank_account_with_fee)
		row = next(transaction for transaction in transactions if transaction.name == bt.name)
		self.assertEqual(row.included_fee_for_reconciliation, 0)

	def test_get_bank_transactions_hides_fee_when_partially_allocated(self):
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		fee_gl_account = create_bank_gl_account("_Test Partial Fee Reco GL")
		fee_expense_account = create_bank_gl_account("_Test Partial Fee Reco Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Partial Fee Reco Account",
			bank_fee_account=fee_expense_account,
		)
		bt = create_bank_transaction(
			deposit=75,
			included_fee=5,
			bank_account=bank_account_with_fee,
		)
		# Simulate a prior allocation without going through fee reconcile
		frappe.db.set_value("Bank Transaction", bt.name, "unallocated_amount", 40)
		bt.reload()

		transactions = get_bank_transactions(bank_account=bank_account_with_fee)
		row = next(transaction for transaction in transactions if transaction.name == bt.name)
		self.assertEqual(row.included_fee, 5)
		self.assertEqual(row.included_fee_for_reconciliation, 0)

	def test_get_bank_transactions_exposes_fee_despite_sub_precision_rounding(self):
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		fee_gl_account = create_bank_gl_account("_Test Rounding Fee Reco GL")
		fee_expense_account = create_bank_gl_account("_Test Rounding Fee Reco Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Rounding Fee Reco Account",
			bank_fee_account=fee_expense_account,
		)
		bt = create_bank_transaction(
			deposit=75,
			included_fee=5,
			bank_account=bank_account_with_fee,
		)
		# Sub-precision drift must not count as a prior allocation
		frappe.db.set_value("Bank Transaction", bt.name, "unallocated_amount", 74.999999)

		transactions = get_bank_transactions(bank_account=bank_account_with_fee)
		row = next(transaction for transaction in transactions if transaction.name == bt.name)
		self.assertEqual(row.included_fee_for_reconciliation, 5)

	def test_get_bank_transactions_hides_fee_for_foreign_currency_bank(self):
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)

		bank = create_bank("Citi Bank USD Fee UI", swift_number="CITIUS38")
		gl_account = create_bank_gl_account("_Test USD Bank Fee UI", "USD")
		fee_account = create_bank_gl_account("_Test USD Bank Fee Expense UI", "USD")
		usd_bank_account = create_bank_account(
			bank.name,
			gl_account,
			"USD Fee UI Account",
			bank_fee_account=fee_account,
		)
		bt = create_bank_transaction(
			deposit=100,
			included_fee=13,
			bank_account=usd_bank_account,
			currency="USD",
		)

		transactions = get_bank_transactions(bank_account=usd_bank_account)
		row = next(transaction for transaction in transactions if transaction.name == bt.name)
		self.assertEqual(row.included_fee, 13)
		self.assertEqual(row.included_fee_for_reconciliation, 0)

	def test_get_bank_transactions_hides_fee_without_bank_fee_account(self):
		# Create the account while the fee feature is off so bank_fee_account can stay empty,
		# then enable the flag — enrich must not expose a fee without an expense account.
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 0)

		fee_gl_account = create_bank_gl_account("_Test Missing Fee Account GL")
		bank_account_without_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Missing Fee Account",
		)
		frappe.db.set_value("Bank Account", bank_account_without_fee, "bank_fee_account", None)
		bt = create_bank_transaction(
			deposit=75,
			included_fee=5,
			bank_account=bank_account_without_fee,
		)

		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)
		transactions = get_bank_transactions(bank_account=bank_account_without_fee)
		row = next(transaction for transaction in transactions if transaction.name == bt.name)
		self.assertEqual(row.included_fee_for_reconciliation, 0)

	def test_on_hold_transaction_is_hidden_until_the_following_day(self):
		bt = create_bank_transaction(deposit=100, bank_account=self.bank_account)

		set_bank_transaction_on_hold(bt.name, getdate())

		transactions = get_bank_transactions(bank_account=self.bank_account)
		self.assertNotIn(bt.name, [transaction.name for transaction in transactions])

		frappe.db.set_value("Bank Transaction", bt.name, "on_hold_until", add_days(getdate(), -1))
		transactions = get_bank_transactions(bank_account=self.bank_account)
		self.assertIn(bt.name, [transaction.name for transaction in transactions])

	def test_request_invoice_sends_email_and_sets_on_hold(self):
		bt = create_bank_transaction(
			deposit=100,
			bank_account=self.bank_account,
			description="Office supplies",
			bank_party_name="Acme GmbH",
		)
		hold_until = add_days(getdate(), 3)

		with patch(
			"banking.klarna_kosma_integration.doctype.bank_reconciliation_tool_beta.bank_reconciliation_tool_beta.make_communication"
		) as make_communication:
			request_invoice(bt.name, "test@example.com", hold_until)

		make_communication.assert_called_once()
		kwargs = make_communication.call_args.kwargs
		self.assertEqual(kwargs["doctype"], "Bank Transaction")
		self.assertEqual(kwargs["name"], bt.name)
		self.assertTrue(kwargs["send_email"])
		self.assertEqual(kwargs["recipients"], ["test@example.com"])
		self.assertIn(bt.name, kwargs["subject"])
		self.assertIn("Office supplies", kwargs["content"])
		self.assertIn("Acme GmbH", kwargs["content"])
		self.assertIn("100", kwargs["content"])
		self.assertEqual(frappe.db.get_value("Bank Transaction", bt.name, "on_hold_until"), hold_until)

	def test_request_invoice_omits_party_name_when_not_set(self):
		bt = create_bank_transaction(
			deposit=50,
			bank_account=self.bank_account,
			description="Rent payment",
		)

		with patch(
			"banking.klarna_kosma_integration.doctype.bank_reconciliation_tool_beta.bank_reconciliation_tool_beta.make_communication"
		) as make_communication:
			request_invoice(bt.name, "test@example.com")

		self.assertNotIn("Party Name:", make_communication.call_args.kwargs["content"])

	def test_request_invoice_escapes_bank_supplied_text(self):
		bt = create_bank_transaction(
			deposit=50,
			bank_account=self.bank_account,
			description='<a href="https://evil.example">Pay here</a>',
			bank_party_name="<b>Acme</b>",
		)

		with patch(
			"banking.klarna_kosma_integration.doctype.bank_reconciliation_tool_beta.bank_reconciliation_tool_beta.make_communication"
		) as make_communication:
			request_invoice(bt.name, "test@example.com")

		content = make_communication.call_args.kwargs["content"]
		self.assertNotIn("<a href", content)
		self.assertNotIn("<b>Acme</b>", content)
		self.assertIn("&lt;b&gt;Acme&lt;/b&gt;", content)

	def test_request_invoice_requires_email_template_in_banking_settings(self):
		bt = create_bank_transaction(deposit=100, bank_account=self.bank_account)
		frappe.db.set_single_value("Banking Settings", "invoice_request_email_template", "Missing Template")

		with self.assertRaises(frappe.ValidationError):
			request_invoice(bt.name, "test@example.com")

	def test_request_invoice_without_hold_date_leaves_on_hold_until_unset(self):
		bt = create_bank_transaction(deposit=100, bank_account=self.bank_account)

		with patch(
			"banking.klarna_kosma_integration.doctype.bank_reconciliation_tool_beta.bank_reconciliation_tool_beta.make_communication"
		):
			request_invoice(bt.name, "test@example.com")

		self.assertIsNone(frappe.db.get_value("Bank Transaction", bt.name, "on_hold_until"))

	def test_request_invoice_rejects_invalid_email(self):
		bt = create_bank_transaction(deposit=100, bank_account=self.bank_account)

		with self.assertRaises(frappe.InvalidEmailAddressError):
			request_invoice(bt.name, "not-an-email")

	def test_invoice_request_recipient_email_for_user(self):
		self.assertEqual(
			get_invoice_request_recipient_email("User", "Administrator"),
			frappe.db.get_value("User", "Administrator", "email"),
		)

	def test_invoice_request_recipient_email_falls_back_to_saved_employee_email(self):
		employee = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Invoice Request Employee",
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"company": "_Test Company",
				"company_email": "company@example.com",
				"personal_email": "personal@example.com",
			}
		).insert()

		self.assertEqual(
			get_invoice_request_recipient_email("Employee", employee.name), "company@example.com"
		)

		employee.prefered_contact_email = "Personal Email"
		employee.save()
		self.assertEqual(
			get_invoice_request_recipient_email("Employee", employee.name), "personal@example.com"
		)

	def test_invoice_request_recipient_email_hides_personal_email_without_read_access(self):
		employee = frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": "Private Invoice Request Employee",
				"gender": "Male",
				"date_of_birth": "1990-01-01",
				"date_of_joining": "2020-01-01",
				"company": "_Test Company",
				"personal_email": "private@example.com",
				"prefered_contact_email": "Personal Email",
			}
		).insert()

		accounts_user = "invoice-request-accounts-user@example.com"
		if not frappe.db.exists("User", accounts_user):
			frappe.get_doc(
				{"doctype": "User", "email": accounts_user, "first_name": "Accounts User"}
			).insert()
		frappe.get_doc("User", accounts_user).add_roles("Accounts User")

		with self.set_user(accounts_user):
			self.assertFalse(frappe.has_permission("Employee", "read", employee.name))
			self.assertIsNone(get_invoice_request_recipient_email("Employee", employee.name))

		employee.company_email = "company@example.com"
		employee.save()
		with self.set_user(accounts_user):
			self.assertEqual(
				get_invoice_request_recipient_email("Employee", employee.name), "company@example.com"
			)

	def test_invoice_request_recipient_email_rejects_other_doctypes(self):
		with self.assertRaises(frappe.ValidationError):
			get_invoice_request_recipient_email("Customer", "_Test Customer")

	def test_get_default_invoice_request_hold_date_follows_banking_settings(self):
		frappe.db.set_single_value("Banking Settings", "automatically_set_on_hold_after_invoice_request", 0)
		self.assertIsNone(get_default_invoice_request_hold_date())

		frappe.db.set_single_value("Banking Settings", "automatically_set_on_hold_after_invoice_request", 1)
		frappe.db.set_single_value("Banking Settings", "on_hold_threshold_after_invoice_request", 5)
		self.assertEqual(get_default_invoice_request_hold_date(), add_days(nowdate(), 5))

	def test_get_invoice_request_defaults_uses_recipient_type_from_banking_settings(self):
		frappe.db.set_single_value("Banking Settings", "default_recipient_type", "Contact")
		self.assertEqual(get_invoice_request_defaults()["recipient_type"], "Contact")

		frappe.db.set_single_value("Banking Settings", "default_recipient_type", "")
		self.assertEqual(get_invoice_request_defaults()["recipient_type"], "User")

	def _create_draft_journal_entry(self, bt, **kwargs):
		defaults = {
			"bank_transaction_name": bt.name,
			"party_type": "Customer",
			"party": self.customer,
			"posting_date": bt.date,
			"reference_number": bt.reference_number or bt.name,
			"reference_date": bt.date,
			"entry_type": "Bank Entry",
			"second_account": frappe.db.get_value("Company", bt.company, "default_receivable_account"),
			"allow_edit": True,
		}
		defaults.update(kwargs)
		return create_journal_entry_bts(**defaults)

	def _create_draft_payment_entry(self, bt, **kwargs):
		defaults = {
			"bank_transaction_name": bt.name,
			"reference_number": bt.reference_number or bt.name,
			"reference_date": bt.date,
			"party_type": "Customer" if bt.deposit else "Supplier",
			"party": self.customer if bt.deposit else create_supplier(),
			"posting_date": bt.date,
			"allow_edit": True,
		}
		defaults.update(kwargs)
		return create_payment_entry_bts(**defaults)

	def test_edit_in_full_page_journal_entry_reserves_transaction(self):
		bt = create_bank_transaction(deposit=200, reference_no="reserve-je", bank_account=self.bank_account)
		journal_entry = self._create_draft_journal_entry(bt)

		bt.reload()
		journal_entry.reload()

		self.assertEqual(journal_entry.created_from_bank_transaction, bt.name)
		self.assertEqual(bt.reserved_voucher_type, "Journal Entry")
		self.assertEqual(bt.reserved_voucher, journal_entry.name)

		transactions = get_bank_transactions(bank_account=self.bank_account)
		reserved_row = next(row for row in transactions if row.name == bt.name)
		self.assertEqual(reserved_row.reserved_voucher, journal_entry.name)
		self.assertEqual(reserved_row.reserved_voucher_type, "Journal Entry")

	def test_edit_in_full_page_payment_entry_reserves_transaction(self):
		bt = create_bank_transaction(deposit=150, reference_no="reserve-pe", bank_account=self.bank_account)
		payment_entry = self._create_draft_payment_entry(bt)

		bt.reload()
		payment_entry.reload()

		self.assertEqual(payment_entry.created_from_bank_transaction, bt.name)
		self.assertEqual(bt.reserved_voucher_type, "Payment Entry")
		self.assertEqual(bt.reserved_voucher, payment_entry.name)

		transactions = get_bank_transactions(bank_account=self.bank_account)
		reserved_row = next(row for row in transactions if row.name == bt.name)
		self.assertEqual(reserved_row.reserved_voucher, payment_entry.name)
		self.assertEqual(reserved_row.reserved_voucher_type, "Payment Entry")

	def test_second_draft_against_reserved_transaction_is_rejected(self):
		bt = create_bank_transaction(deposit=200, reference_no="second-draft", bank_account=self.bank_account)
		first = self._create_draft_journal_entry(bt)

		with self.assertRaises(frappe.ValidationError):
			self._create_draft_journal_entry(bt)

		bt.reload()
		self.assertEqual(bt.reserved_voucher, first.name)

	def test_unrelated_reconciliation_against_reserved_transaction_is_rejected(self):
		bt = create_bank_transaction(
			deposit=200, reference_no="unrelated-reco", bank_account=self.bank_account
		)
		self._create_draft_journal_entry(bt)

		si = create_sales_invoice(
			rate=100,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
		)

		with self.assertRaises(frappe.ValidationError):
			bulk_reconcile_vouchers(
				bt.name,
				json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}]),
			)

		bt.reload()
		self.assertTrue(bt.reserved_voucher)
		self.assertFalse(bt.payment_entries)

	def test_delete_draft_releases_reservation(self):
		bt = create_bank_transaction(deposit=200, reference_no="delete-draft", bank_account=self.bank_account)
		journal_entry = self._create_draft_journal_entry(bt)
		journal_entry.delete()

		bt.reload()
		self.assertFalse(bt.reserved_voucher)
		self.assertFalse(bt.reserved_voucher_type)

		transactions = get_bank_transactions(bank_account=self.bank_account)
		row = next(row for row in transactions if row.name == bt.name)
		self.assertFalse(row.reserved_voucher)
		self.assertFalse(row.reserved_voucher_type)

	def test_durable_provenance_survives_reload(self):
		bt = create_bank_transaction(deposit=200, reference_no="provenance", bank_account=self.bank_account)
		journal_entry = self._create_draft_journal_entry(bt)
		name = journal_entry.name

		reloaded = frappe.get_doc("Journal Entry", name)
		self.assertEqual(reloaded.created_from_bank_transaction, bt.name)

	def test_submit_draft_journal_entry_fully_reconciles(self):
		bt = create_bank_transaction(
			deposit=200, reference_no="submit-je-full", bank_account=self.bank_account
		)
		journal_entry = self._create_draft_journal_entry(bt)
		journal_entry.submit()

		bt.reload()
		journal_entry.reload()

		self.assertEqual(journal_entry.created_from_bank_transaction, bt.name)
		self.assertFalse(bt.reserved_voucher)
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(len(bt.payment_entries), 1)
		self.assertEqual(bt.payment_entries[0].payment_entry, journal_entry.name)
		self.assertEqual(bt.payment_entries[0].allocated_amount, 200)

	def test_submit_draft_payment_entry_fully_reconciles(self):
		bt = create_bank_transaction(
			deposit=175, reference_no="submit-pe-full", bank_account=self.bank_account
		)
		payment_entry = self._create_draft_payment_entry(bt)
		payment_entry.submit()

		bt.reload()
		payment_entry.reload()

		self.assertEqual(payment_entry.created_from_bank_transaction, bt.name)
		self.assertFalse(bt.reserved_voucher)
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.payment_entries[0].payment_entry, payment_entry.name)
		self.assertEqual(bt.payment_entries[0].allocated_amount, 175)

	def test_submit_draft_journal_entry_partially_reconciles(self):
		bt = create_bank_transaction(
			deposit=200, reference_no="submit-je-partial", bank_account=self.bank_account
		)
		journal_entry = self._create_draft_journal_entry(bt)

		journal_entry.accounts[0].credit_in_account_currency = 80
		journal_entry.accounts[1].debit_in_account_currency = 80
		journal_entry.save()
		journal_entry.submit()

		bt.reload()
		self.assertFalse(bt.reserved_voucher)
		self.assertEqual(bt.status, "Unreconciled")
		self.assertEqual(bt.unallocated_amount, 120)
		self.assertEqual(bt.payment_entries[0].allocated_amount, 80)

	def test_submit_rejects_wrong_bank_account_on_journal_entry(self):
		bt = create_bank_transaction(
			deposit=200, reference_no="wrong-account", bank_account=self.bank_account
		)
		journal_entry = self._create_draft_journal_entry(bt)

		other_gl = create_bank_gl_account("_Test Other Reco Bank")
		journal_entry.accounts[1].account = other_gl
		journal_entry.save()

		frappe.db.savepoint("before_failed_submit")
		with self.assertRaises(frappe.ValidationError):
			journal_entry.submit()
		frappe.db.rollback(save_point="before_failed_submit")

		bt.reload()
		journal_entry.reload()
		self.assertEqual(bt.reserved_voucher, journal_entry.name)
		self.assertEqual(journal_entry.docstatus, 0)
		self.assertFalse(bt.payment_entries)

	def test_submit_rejects_opposite_direction_payment_entry(self):
		bt = create_bank_transaction(
			deposit=200, reference_no="wrong-direction", bank_account=self.bank_account
		)
		payment_entry = self._create_draft_payment_entry(bt)

		# Flip to Pay against a deposit transaction
		company_account = frappe.get_value("Bank Account", bt.bank_account, "account")
		payment_entry.payment_type = "Pay"
		payment_entry.party_type = "Supplier"
		payment_entry.party = create_supplier("_Test Reco Direction Supplier")
		payment_entry.paid_from = company_account
		payment_entry.paid_to = frappe.db.get_value("Company", bt.company, "default_payable_account")
		payment_entry.save()

		frappe.db.savepoint("before_failed_submit")
		with self.assertRaises(frappe.ValidationError):
			payment_entry.submit()
		frappe.db.rollback(save_point="before_failed_submit")

		bt.reload()
		payment_entry.reload()
		self.assertEqual(bt.reserved_voucher, payment_entry.name)
		self.assertEqual(payment_entry.docstatus, 0)

	def test_submit_rejects_amount_above_unallocated(self):
		bt = create_bank_transaction(deposit=200, reference_no="oversized", bank_account=self.bank_account)
		journal_entry = self._create_draft_journal_entry(bt)

		journal_entry.accounts[0].credit_in_account_currency = 250
		journal_entry.accounts[1].debit_in_account_currency = 250
		journal_entry.save()

		frappe.db.savepoint("before_failed_submit")
		with self.assertRaises(frappe.ValidationError):
			journal_entry.submit()
		frappe.db.rollback(save_point="before_failed_submit")

		bt.reload()
		journal_entry.reload()
		self.assertEqual(bt.reserved_voucher, journal_entry.name)
		self.assertEqual(journal_entry.docstatus, 0)

	def test_failed_reconciliation_rolls_back_without_losing_reservation(self):
		bt = create_bank_transaction(deposit=200, reference_no="failed-reco", bank_account=self.bank_account)
		journal_entry = self._create_draft_journal_entry(bt)

		frappe.db.savepoint("before_failed_submit")
		with patch(
			"banking.overrides.bank_transaction.CustomBankTransaction.allocate_payment_entries",
			side_effect=frappe.ValidationError("forced reconciliation failure"),
		):
			with self.assertRaises(frappe.ValidationError):
				journal_entry.submit()
		frappe.db.rollback(save_point="before_failed_submit")

		bt.reload()
		journal_entry.reload()
		self.assertEqual(bt.reserved_voucher, journal_entry.name)
		self.assertEqual(journal_entry.docstatus, 0)
		self.assertFalse(bt.payment_entries)
		self.assertEqual(journal_entry.created_from_bank_transaction, bt.name)

	def test_purchase_invoice_with_early_payment_discount(self):
		"""
		PI: 510 with 2 % early payment discount
		BT: withdrawal of 499.80 before the discount date
		The discount of 10.20 settles the rest of the invoice.
		"""
		pi = make_purchase_invoice_with_early_payment_discount(rate=510)
		bt = create_bank_transaction(withdrawal=499.80, bank_account=self.bank_account)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}])
		)

		bt.reload()
		pi.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(pi.outstanding_amount, 0)
		self.assertEqual(pi.status, "Paid")

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 499.80)
		self.assertEqual(pe.references[0].allocated_amount, 510)
		self.assertEqual(pe.unallocated_amount, 0)
		self.assertEqual(len(pe.deductions), 1)
		self.assertEqual(pe.deductions[0].amount, -10.20)

	def test_purchase_invoice_paid_in_full_within_early_payment_discount_period(self):
		"""
		PI: 510 with 2 % early payment discount
		BT: withdrawal of 510 before the discount date
		The full amount was paid, so no discount is booked.
		"""
		pi = make_purchase_invoice_with_early_payment_discount(rate=510)
		bt = create_bank_transaction(withdrawal=510, bank_account=self.bank_account)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}])
		)

		bt.reload()
		pi.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(pi.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 510)
		self.assertEqual(pe.references[0].allocated_amount, 510)
		self.assertEqual(pe.unallocated_amount, 0)
		self.assertFalse(pe.deductions)

	def test_purchase_invoice_partially_paid_within_early_payment_discount_period(self):
		"""
		PI: 510 with 2 % early payment discount
		BT: withdrawal of 300 before the discount date
		The bank amount does not settle the discounted amount, so no discount is booked.
		"""
		pi = make_purchase_invoice_with_early_payment_discount(rate=510)
		bt = create_bank_transaction(withdrawal=300, bank_account=self.bank_account)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}])
		)

		bt.reload()
		pi.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(pi.outstanding_amount, 210)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 300)
		self.assertEqual(pe.references[0].allocated_amount, 300)
		self.assertEqual(pe.unallocated_amount, 0)
		self.assertFalse(pe.deductions)

	def test_purchase_invoice_underpaid_within_early_payment_discount_period(self):
		"""
		PI: 510 with 2 % early payment discount
		BT: withdrawal of 505 before the discount date
		The bank amount is between the discounted and the full amount, so no discount is booked.
		"""
		pi = make_purchase_invoice_with_early_payment_discount(rate=510)
		bt = create_bank_transaction(withdrawal=505, bank_account=self.bank_account)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}])
		)

		bt.reload()
		pi.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(pi.outstanding_amount, 5)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 505)
		self.assertEqual(pe.references[0].allocated_amount, 505)
		self.assertFalse(pe.deductions)

	def test_purchase_invoice_remaining_outstanding_smaller_than_early_payment_discount(self):
		"""
		PI: 510 with 2 % early payment discount
		BT 1: withdrawal of 502, BT 2: withdrawal of 5, both before the discount date
		The remaining outstanding (8) is smaller than the discount (10.20), so no discount is booked.
		"""
		pi = make_purchase_invoice_with_early_payment_discount(rate=510)
		for amount in (502, 5):
			bt = create_bank_transaction(withdrawal=amount, bank_account=self.bank_account)
			bulk_reconcile_vouchers(
				bt.name, json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}])
			)
			bt.reload()
			self.assertEqual(bt.status, "Reconciled")

		pi.reload()
		self.assertEqual(pi.outstanding_amount, 3)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 5)
		self.assertFalse(pe.deductions)

	def test_purchase_invoice_paid_after_early_payment_discount_date(self):
		"""
		PI: 510 with 2 % early payment discount, posted 20 days ago
		BT: withdrawal of 499.80 after the discount date
		No discount is applied, the invoice keeps an outstanding amount.
		"""
		pi = make_purchase_invoice_with_early_payment_discount(
			rate=510, posting_date=add_days(getdate(), -20)
		)
		bt = create_bank_transaction(withdrawal=499.80, bank_account=self.bank_account)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}])
		)

		bt.reload()
		pi.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(pi.outstanding_amount, 10.20)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 499.80)
		self.assertEqual(pe.references[0].allocated_amount, 499.80)
		self.assertEqual(pe.unallocated_amount, 0)
		self.assertFalse(pe.deductions)

	def test_sales_invoice_with_early_payment_discount(self):
		"""
		SI: 510 with 2 % early payment discount
		BT: deposit of 499.80 before the discount date
		"""
		create_payment_terms_template_with_early_payment_discount()
		si = create_sales_invoice(
			rate=510,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
			do_not_submit=1,
		)
		si.payment_terms_template = EARLY_PAYMENT_DISCOUNT_TEMPLATE
		si.set("payment_schedule", [])
		si.save()
		si.submit()
		bt = create_bank_transaction(deposit=499.80, bank_account=self.bank_account)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}])
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(si.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.payment_type, "Receive")
		self.assertEqual(pe.paid_amount, 499.80)
		self.assertEqual(pe.references[0].allocated_amount, 510)
		self.assertEqual(pe.unallocated_amount, 0)
		self.assertEqual(pe.deductions[0].amount, 10.20)

	def test_included_fee_deposit_with_early_payment_discount(self):
		"""
		SI: 510 with 2 % early payment discount
		BT: deposit of 494.80 with an included fee of 5, before the discount date
		Expected JE: Dr Bank 494.80, Dr Bank Fees 5, Dr Discount 10.20, Cr Receivable 510
		"""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)
		fee_gl_account = create_bank_gl_account("_Test Bank Fee Reco GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Reco Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Fee",
			bank_fee_account=fee_expense_account,
		)

		create_payment_terms_template_with_early_payment_discount()
		si = create_sales_invoice(
			rate=510,
			warehouse="Finished Goods - _TC",
			customer=self.customer,
			cost_center="Main - _TC",
			item="Reco Item",
			do_not_submit=1,
		)
		si.payment_terms_template = EARLY_PAYMENT_DISCOUNT_TEMPLATE
		si.set("payment_schedule", [])
		si.save()
		si.submit()
		bt = create_bank_transaction(deposit=494.80, included_fee=5, bank_account=bank_account_with_fee)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}])
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(bt.payment_entries[0].payment_document, "Journal Entry")
		self.assertEqual(si.outstanding_amount, 0)

		je = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)
		accounts = {row.account: row for row in je.accounts}
		self.assertEqual(accounts[fee_gl_account].debit_in_account_currency, 494.80)
		self.assertEqual(accounts[fee_expense_account].debit_in_account_currency, 5)
		self.assertEqual(accounts["Write Off - _TC"].debit_in_account_currency, 10.20)
		self.assertEqual(accounts[si.debit_to].credit_in_account_currency, 510)

	def test_included_fee_deposit_with_early_payment_discount_and_tax_loss(self):
		"""
		SI: 500 + 18 % tax = 590 with 2 % early payment discount, tax discount loss is booked
		BT: deposit of 573.20 with an included fee of 5, before the discount date
		Expected JE: Dr Discount 10 (income), Dr Tax 1.80, Cr Receivable 590
		"""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)
		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 1)
		fee_gl_account = create_bank_gl_account("_Test Bank Fee Reco GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Reco Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Fee",
			bank_fee_account=fee_expense_account,
		)

		si = make_sales_invoice_with_tax_and_early_payment_discount(self.customer, rate=500)
		bt = create_bank_transaction(deposit=573.20, included_fee=5, bank_account=bank_account_with_fee)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}])
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(si.outstanding_amount, 0)

		je = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)
		accounts = {row.account: row for row in je.accounts}
		self.assertEqual(accounts["Write Off - _TC"].debit_in_account_currency, 10)
		self.assertEqual(accounts["_Test Account Service Tax - _TC"].debit_in_account_currency, 1.80)
		self.assertEqual(accounts[si.debit_to].credit_in_account_currency, 590)

	def test_included_fee_deposit_with_early_payment_discount_and_tax_loss_rounding(self):
		"""
		SI: 101.46 + 18 % tax = 119.72 with 2 % early payment discount of 2.39
		BT: deposit of 112.33 with an included fee of 5, before the discount date
		The rounded income and tax loss (2.03 + 0.37) exceed the discount of 2.39 by a cent.
		ERPNext 16.62.0+ books this difference on the round off account, so the total stays 2.39.
		"""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)
		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 1)
		fee_gl_account = create_bank_gl_account("_Test Bank Fee Reco GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Reco Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Fee",
			bank_fee_account=fee_expense_account,
		)
		si = make_sales_invoice_with_tax_and_early_payment_discount(self.customer, rate=101.46)
		bt = create_bank_transaction(deposit=112.33, included_fee=5, bank_account=bank_account_with_fee)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}])
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(si.outstanding_amount, 0)

		je = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)
		accounts = {row.account: row for row in je.accounts}
		# ERPNext before 16.62.0 books no round off row. We correct the first deduction row instead.
		discount_accounts = ("Write Off - _TC", "_Test Account Service Tax - _TC", "Round Off - _TC")
		discount = sum(
			accounts[account].debit_in_account_currency - accounts[account].credit_in_account_currency
			for account in discount_accounts
			if account in accounts
		)
		self.assertAlmostEqual(discount, 2.39)

	def test_included_fee_deposit_with_early_payment_discount_rounded_to_zero(self):
		"""
		SI: 0.10 + 18 % tax = 0.12 with 2 % early payment discount, which rounds to 0
		BT: deposit of 0.07 with an included fee of 0.05 (full payment)
		"""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)
		fee_gl_account = create_bank_gl_account("_Test Bank Fee Reco GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Reco Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Fee",
			bank_fee_account=fee_expense_account,
		)
		si = make_sales_invoice_with_tax_and_early_payment_discount(self.customer, rate=0.10)
		bt = create_bank_transaction(deposit=0.07, included_fee=0.05, bank_account=bank_account_with_fee)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}])
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(si.outstanding_amount, 0)

	def test_included_fee_deposit_with_early_payment_discount_and_tax_loss_rounded_to_zero(self):
		"""
		SI: 0.50 + 18 % tax = 0.59 with 2 % early payment discount of 0.01, tax discount loss is booked
		BT: deposit of 0.53 with an included fee of 0.05, before the discount date
		The income loss is 0.01 and the tax loss rounds to 0. The JE must not get a zero row.
		"""
		frappe.db.set_single_value("Banking Settings", "enable_automatic_journal_entries_for_bank_fees", 1)
		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 1)
		fee_gl_account = create_bank_gl_account("_Test Bank Fee Reco GL")
		fee_expense_account = create_bank_gl_account("_Test Bank Fee Reco Expense")
		bank_account_with_fee = create_bank_account(
			gl_account=fee_gl_account,
			bank_account_name="Personal Account With Fee",
			bank_fee_account=fee_expense_account,
		)
		si = make_sales_invoice_with_tax_and_early_payment_discount(self.customer, rate=0.50)
		bt = create_bank_transaction(deposit=0.53, included_fee=0.05, bank_account=bank_account_with_fee)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}])
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(si.outstanding_amount, 0)

		je = frappe.get_doc("Journal Entry", bt.payment_entries[0].payment_entry)
		accounts = {row.account: row for row in je.accounts}
		self.assertEqual(accounts["Write Off - _TC"].debit_in_account_currency, 0.01)
		self.assertNotIn("_Test Account Service Tax - _TC", accounts)

	def test_deposit_with_early_payment_discount_and_tax_loss_rounding(self):
		"""
		SI: 101.46 + 18 % tax = 119.72 with 2 % early payment discount of 2.39
		BT: deposit of 117.33, before the discount date
		The rounded income and tax loss (2.03 + 0.37) must not exceed the discount of 2.39.
		"""
		frappe.db.set_single_value("Accounts Settings", "book_tax_discount_loss", 1)
		si = make_sales_invoice_with_tax_and_early_payment_discount(self.customer, rate=101.46)
		bt = create_bank_transaction(deposit=117.33, bank_account=self.bank_account)

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Sales Invoice", "payment_name": si.name}])
		)

		bt.reload()
		si.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(si.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 117.33)
		self.assertAlmostEqual(sum(row.amount for row in pe.deductions), 2.39)

	def test_usd_purchase_invoice_with_early_payment_discount_at_changed_rate(self):
		"""
		PI: 510 USD at 80 INR/USD with 2 % early payment discount, USD payable account
		BT: withdrawal of 499.80 USD from a USD bank account, the rate is now 90 INR/USD
		The discount of 10.20 USD settles the rest of the invoice.
		"""
		_gl_account, usd_bank_account = setup_usd_bank()
		supplier = create_supplier("USD Payable Supplier Inc.", "USD")
		create_currency_exchange("USD", "INR", 90)
		create_payment_terms_template_with_early_payment_discount()

		pi = make_purchase_invoice(
			supplier=supplier,
			currency="USD",
			conversion_rate=80,
			rate=510,
			qty=1,
			cost_center="_Test Cost Center - _TC",
			do_not_save=1,
		)
		pi.credit_to = "_Test Payable USD - _TC"
		pi.payment_terms_template = EARLY_PAYMENT_DISCOUNT_TEMPLATE
		pi.save()
		pi.submit()
		bt = create_bank_transaction(withdrawal=499.80, bank_account=usd_bank_account, currency="USD")

		bulk_reconcile_vouchers(
			bt.name, json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}])
		)

		bt.reload()
		pi.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(pi.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 499.80)
		self.assertEqual(pe.references[0].allocated_amount, 510)
		self.assertEqual(pe.unallocated_amount, 0)
		# 10.20 USD at the rate of the payment, in company currency
		self.assertEqual(pe.deductions[0].amount, -918)

	def test_usd_purchase_invoice_with_early_payment_discount_and_currency_number_format(self):
		"""
		PI: 500 USD at 80 INR/USD with 2 % early payment discount, USD payable account
		BT: withdrawal of 490 USD from a USD bank account, the rate is now 90.55 INR/USD
		USD has no decimals. The discount in company currency (905.50 INR) must keep its decimals.
		"""
		_gl_account, usd_bank_account = setup_usd_bank()
		supplier = create_supplier("USD Payable Supplier Inc.", "USD")
		create_currency_exchange("USD", "INR", 90.55)
		create_payment_terms_template_with_early_payment_discount()

		pi = make_purchase_invoice(
			supplier=supplier,
			currency="USD",
			conversion_rate=80,
			rate=500,
			qty=1,
			cost_center="_Test Cost Center - _TC",
			do_not_save=1,
		)
		pi.credit_to = "_Test Payable USD - _TC"
		pi.payment_terms_template = EARLY_PAYMENT_DISCOUNT_TEMPLATE
		pi.save()
		pi.submit()
		bt = create_bank_transaction(withdrawal=490, bank_account=usd_bank_account, currency="USD")

		def get_precision_from_currency_format(currency: str) -> int:
			return 0 if currency == "USD" else 2

		# Unsaved documents of earlier tests leave their field currencies in this cache
		frappe.local.field_currency = frappe._dict()
		with patch(
			"frappe.model.meta.get_precision_from_currency_format",
			side_effect=get_precision_from_currency_format,
		):
			bulk_reconcile_vouchers(
				bt.name, json.dumps([{"payment_doctype": "Purchase Invoice", "payment_name": pi.name}])
			)

		bt.reload()
		pi.reload()
		self.assertEqual(bt.status, "Reconciled")
		self.assertEqual(pi.outstanding_amount, 0)

		pe = frappe.get_doc("Payment Entry", bt.payment_entries[0].payment_entry)
		self.assertEqual(pe.paid_amount, 490)
		# 10 USD at the rate of the payment, in company currency
		self.assertEqual(pe.deductions[0].amount, -905.50)

	def test_unpaid_invoice_matches_amount_after_early_payment_discount(self):
		"""
		PI: 510 with 2 % early payment discount
		BT: withdrawal of 499.80 before the discount date
		The invoice is an exact amount match and shows the discount of 10.20.
		"""
		pi = make_purchase_invoice_with_early_payment_discount(rate=510)
		bt = create_bank_transaction(withdrawal=499.80, bank_account=self.bank_account)

		matched_vouchers = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["purchase_invoice", "unpaid_invoices", "exact_match"],
		)
		match = next(voucher for voucher in matched_vouchers if voucher["name"] == pi.name)

		self.assertEqual(match["paid_amount"], 510)
		self.assertEqual(match["early_payment_discount"], 10.20)
		self.assertEqual(match["amount_match"], 1)

	def test_unpaid_invoice_has_no_early_payment_discount_after_discount_date(self):
		"""
		PI: 510 with 2 % early payment discount, posted 20 days ago
		BT: withdrawal of 499.80 after the discount date
		The discount is not valid any more, so the invoice is no amount match.
		"""
		pi = make_purchase_invoice_with_early_payment_discount(
			rate=510, posting_date=add_days(getdate(), -20)
		)
		bt = create_bank_transaction(withdrawal=499.80, bank_account=self.bank_account)

		matched_vouchers = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["purchase_invoice", "unpaid_invoices"],
		)
		match = next(voucher for voucher in matched_vouchers if voucher["name"] == pi.name)

		self.assertEqual(match["early_payment_discount"], 0)
		self.assertEqual(match["amount_match"], 0)

		exact_matches = get_linked_payments(
			bank_transaction_name=bt.name,
			document_types=["purchase_invoice", "unpaid_invoices", "exact_match"],
		)
		self.assertNotIn(pi.name, [voucher["name"] for voucher in exact_matches])


EARLY_PAYMENT_DISCOUNT_TEMPLATE = "_Test 2% Early Payment Discount"


def create_payment_terms_template_with_early_payment_discount():
	"""One term: 100 %, 2 % discount valid for 1 day after the invoice date."""
	frappe.db.set_value("Company", "_Test Company", "default_discount_account", "Write Off - _TC")
	create_payment_terms_template_with_discount(
		name=EARLY_PAYMENT_DISCOUNT_TEMPLATE, discount=2, template_name=EARLY_PAYMENT_DISCOUNT_TEMPLATE
	)


def make_sales_invoice_with_tax_and_early_payment_discount(customer: str, rate: float):
	"""Sales Invoice with 18 % tax and a 2 % early payment discount."""
	create_payment_terms_template_with_early_payment_discount()
	si = create_sales_invoice(
		rate=rate,
		warehouse="Finished Goods - _TC",
		customer=customer,
		cost_center="Main - _TC",
		item="Reco Item",
		do_not_submit=1,
	)
	si.payment_terms_template = EARLY_PAYMENT_DISCOUNT_TEMPLATE
	si.set("payment_schedule", [])
	si.disable_rounded_total = 1
	si.append(
		"taxes",
		{
			"charge_type": "On Net Total",
			"account_head": "_Test Account Service Tax - _TC",
			"cost_center": "Main - _TC",
			"description": "Service Tax",
			"rate": 18,
		},
	)
	si.save()
	si.submit()
	return si


def make_purchase_invoice_with_early_payment_discount(rate: float, posting_date: str | None = None):
	create_payment_terms_template_with_early_payment_discount()
	pi = make_purchase_invoice(rate=rate, qty=1, posting_date=posting_date, do_not_save=1)
	pi.set_posting_time = 1
	pi.payment_terms_template = EARLY_PAYMENT_DISCOUNT_TEMPLATE
	pi.save()
	return pi.submit()


def get_pe_references(vouchers: list):
	return frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_name": ["in", vouchers]},
		fields=["parent", "reference_name", "allocated_amount", "outstanding_amount"],
		order_by="idx",
	)


def create_bank_transaction(
	date: str | None = None,
	deposit: float | None = None,
	withdrawal: float | None = None,
	reference_no: str | None = None,
	reference_date: str | None = None,
	bank_account: str | None = None,
	description: str | None = None,
	bank_party_name: str | None = None,
	currency: str = "INR",
	included_fee: float | None = None,
):
	values = {
		"doctype": "Bank Transaction",
		"company": "_Test Company",
		"description": description or "1512567 BG/000002918 OPSKATTUZWXXX AT776000000098709837 Herr G",
		"date": date or frappe.utils.nowdate(),
		"deposit": deposit or 0.0,
		"withdrawal": withdrawal or 0.0,
		"currency": currency,
		"bank_account": bank_account,
		"reference_number": reference_no,
	}
	if bank_party_name is not None:
		values["bank_party_name"] = bank_party_name
	if included_fee is not None:
		values["included_fee"] = included_fee

	doc = frappe.get_doc(values).insert()
	return doc.submit()


def create_customer(customer_name="_Test Customer", currency=None):
	if not frappe.db.exists("Customer", customer_name):
		customer = frappe.new_doc("Customer")
		customer.customer_name = customer_name
		customer.type = "Individual"
		customer.customer_group = "Commercial"
		customer.territory = "All Territories"

		if currency:
			customer.default_currency = currency
		customer.save()
		customer = customer.name
	else:
		customer = customer_name

	return customer


def create_bank_account(
	bank_name="Citi Bank",
	gl_account="_Test Bank - _TC",
	bank_account_name="Personal Account",
	company=None,
	bank_fee_account=None,
) -> str:
	if bank_account := frappe.db.exists(
		"Bank Account",
		{
			"account_name": bank_account_name,
			"bank": bank_name,
			"account": gl_account,
			"company": company or "_Test Company",
			"is_company_account": 1,
		},
	):
		if bank_fee_account:
			frappe.db.set_value("Bank Account", bank_account, "bank_fee_account", bank_fee_account)
		return bank_account

	values = {
		"doctype": "Bank Account",
		"account_name": bank_account_name,
		"bank": bank_name,
		"account": gl_account,
		"company": company or "_Test Company",
		"is_company_account": 1,
	}
	if bank_fee_account:
		values["bank_fee_account"] = bank_fee_account

	bank_account = frappe.get_doc(values).insert()
	return bank_account.name


def create_bank(bank_name: str = "Citi Bank", swift_number: str = "CITIUS33"):
	if not frappe.db.exists("Bank", bank_name):
		bank = frappe.new_doc("Bank")
		bank.bank_name = bank_name
		bank.swift_number = swift_number
		bank.insert()
	else:
		bank = frappe.get_doc("Bank", bank_name)
	return bank


def create_bank_gl_account(account_name: str = "_Test Bank - _TC", currency: str = "INR") -> str:
	existing = frappe.db.exists("Account", {"account_name": account_name, "company": "_Test Company"})
	if existing:
		return existing

	# Account names that already include the company suffix are stored as-is
	if frappe.db.exists("Account", account_name):
		return account_name

	gl_account = frappe.get_doc(
		{
			"doctype": "Account",
			"company": "_Test Company",
			"parent_account": "Current Assets - _TC",
			"account_type": "Bank",
			"is_group": 0,
			"account_name": account_name,
			"account_currency": currency,
		}
	).insert()
	return gl_account.name


def create_supplier(supplier_name="_Test Supplier", currency=None):
	if not frappe.db.exists("Supplier", supplier_name):
		supplier = frappe.new_doc("Supplier")
		supplier.supplier_name = supplier_name
		supplier.supplier_group = "_Test Supplier Group"
		supplier.supplier_type = "Individual"
		if currency:
			supplier.default_currency = currency
		supplier.save()
	return supplier_name


def setup_usd_bank():
	"""Create a USD bank account for multi-currency tests."""
	bank = create_bank("Citi Bank USD", swift_number="CITIUS34")
	gl_account = create_bank_gl_account("_Test USD Bank Reco Beta", "USD")
	bank_account = create_bank_account(bank.name, gl_account, "USD Reco Account")
	return gl_account, bank_account


def create_currency_exchange(from_currency, to_currency, rate, date=None):
	date = date or frappe.utils.nowdate()
	# ERPNext's test bootstrap creates its own rate for today. Replace it with ours.
	frappe.db.delete(
		"Currency Exchange", {"date": date, "from_currency": from_currency, "to_currency": to_currency}
	)
	frappe.get_doc(
		{
			"doctype": "Currency Exchange",
			"from_currency": from_currency,
			"to_currency": to_currency,
			"exchange_rate": rate,
			"date": date,
			"for_buying": 1,
			"for_selling": 1,
		}
	).insert()
