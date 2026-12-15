---
title: PayPal Integration
order: 70
roles:
  - Accounts User
  - Accounts Manager
---

You can import your **Bank Transactions** from [PayPal](https://www.paypal.com/) and reconcile them using our **Bank Reconciliation Tool Beta**.

1. For each currency of your PayPal account, create an **Account** and a **Bank Account** in ERPNext. Make sure that the **Account** uses the same currency and the **Bank Account** has _Is Company Account_ enabled.
2. In PayPal, go to https://www.paypal.com/reports/dlog ("Activity report"). Select an appropriate timespan and the format "CSV", then request the report. PayPal prepares the report and sends you an email when it is ready. Then download the CSV file.
3. In ERPNext, open **Bank Reconciliation Tool Beta** and select the appropriate **Bank Account**.
4. Open the top right "..." menu and select "Upload PayPal CSV".
5. Select the CSV file and click "Upload".

The transactions from the file are added as **Bank Transactions** against the selected **Bank Account** in ERPNext. A message shows how many transactions were created and how many rows were skipped.

You can now go ahead with the bank reconciliation.

## Field Mapping

| CSV column | **Bank Transaction** field |
|---|---|
| `Date` | _Date_ |
| `Net` | _Deposit_ or _Withdrawal_ |
| `Balance Impact` | "Credit" creates a _Deposit_, "Debit" creates a _Withdrawal_ |
| `Fee` | _Included Fee_ |
| `Currency` | _Currency_ |
| `Note` | _Description_ |
| `Name` | _Party Name/Account Holder (Bank Statement)_ |
| `Transaction ID` | _Transaction ID_ |

For a deposit, the _Deposit_ is the amount that PayPal credits to your balance, after the fee. For a withdrawal, the _Withdrawal_ includes the fee.

## Skipped Rows

The upload skips these rows:

- Rows with the `Balance Impact` "Memo", for example authorizations or holds. They do not change the balance.
- Rows with a _Transaction ID_ that already exists for the selected **Bank Account**. You can upload overlapping files again without creating duplicates.
- Rows with a currency other than the currency of the **Bank Account**. If your PayPal account holds more than one currency, upload the same file once for each **Bank Account**.

## Limitations

- The file must use the English column headers and the date format `DD/MM/YYYY`. Files with other column headers or another date format cause an error.
- If an amount in the file is not valid, the upload stops with an error and imports nothing.
- The `Status` column is not checked.
