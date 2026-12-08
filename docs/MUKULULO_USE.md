# Mukululo Use / Disbursement

Records Mukululo fund money that was **used** (land, expenses, projects...).
Contributions are never changed: a use reduces the **available fund balance**,
not anyone's contribution history.

## Three separate figures
| Figure | Meaning | Reduced by a use? |
|---|---|---|
| Gross Mukululo collected | What contributors gave (locked historical totals + live entries) | **Never** |
| Mukululo used | Valid (non-voided) uses | - |
| Available Mukululo | Collected minus used | Yes |

## Rules
- Only money **already collected** can be used. A use that exceeds the real
  available amount is **blocked** (`Available Mukululo is UGX X. You cannot
  disburse UGX Y.`). There are no negative balances, no future promises.
- The date cannot be in the future. Within the use's own month, only money
  collected **on or before the use date** counts.
- Allocation: the use's month first, then earlier months **backward**, until
  covered. Later months are never allocated. The month-by-month allocation is
  stored (it always sums exactly to the amount) and shown on the use.
- The preview and the saved allocation come from the same function; if
  balances move between preview and confirm, the save is refused and the new
  preview is shown.
- Void (Admin, reason required) keeps the record, records who/when/why and
  releases the allocations so the money is available again. Nothing is
  hard-deleted. Only purpose/recipient/reference/note can be edited (Admin);
  date and amount are fixed - void and re-enter instead.
- A use is **not** a contribution. Contributor and AGM statements, historical
  official totals, the historical book layer, banking, Daily Close and the
  Daily/Bank reconciliations are unchanged by it.

## Roles
Admin: add, view, edit details, void. Data Entry: add, view. Viewer: read-only.
Collector: no access.

## Monthly view
Opening available, collected, used (by the date of the use), closing
available, plus "funded this month's money" (how much of a month's
collections was claimed, including by uses made in later months). A December
use of November money stays a December use; November's collection month is
not rewritten.

## The older "pre-bank issued cash" deduction - read this before deploying
The app already has a *cash-position* deduction: `historical_issued_allocated`
on `HistoricalOfficialMonthlyTotal` and `HistoricalCashMovement` rows. It was
loaded from the ledger with the history import (it is **data, not a constant in
code**; no amount, date or purpose is stored in the code). It is **pooled** over Mukululo and
Friday/Sunday, and it only reduces **cash awaiting banking** (dashboard "Pre-bank
outflow already deducted", Banking > Monthly). It has never reduced any Mukululo
fund balance, and the new feature does not read, change or replace it.

So the two cannot double-deduct: they are different ledgers (cash awaiting
banking vs Mukululo fund balance). Nothing was migrated and no production
figure was invented.

**If** part of that historical issued cash was a Mukululo use (for example the
land purchase) and you want it to reduce the Mukululo *available* balance, an
Admin must enter it once, by hand, after deployment: **Banking > Mukululo Use >
Add Use** with the real date, amount, purpose (e.g. "Land"), recipient and a
reference. Date it on the real payment date. It is funded from Mukululo money
collected on/before that date. Leave the historical issued-cash records as they
are. Do not add a second entry for the same payment.

Note: because a use is a fund-ledger record only, recording it does not change
"cash awaiting banking". If a *new* use is paid out of un-banked cash, that cash
movement is a separate matter for the existing banking workflow.
