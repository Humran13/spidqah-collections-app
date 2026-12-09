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
  date, amount and payment source are fixed - void and re-enter instead.
- A use is **not** a contribution. Contributor and AGM statements, historical
  official totals, the historical book layer, Daily Close and Daily
  Reconciliation are unchanged by it. Cash and bank figures change only through
  the *payment source* below (and only as described there).

## Roles
Admin: add, view, edit details, void. Data Entry: add, view. Viewer: read-only.
Collector: no access.

## Monthly view
Opening available, collected, used (by the date of the use), closing
available, plus "funded this month's money" (how much of a month's
collections was claimed, including by uses made in later months). A December
use of November money stays a December use; November's collection month is
not rewritten.

## Fund allocation vs payment source (two different things)
**Fund allocation** = which Mukululo *collection months* economically fund the
use (Dec 300,000 / Nov 500,000 / Oct 200,000...). **Payment source** = where the
*physical money* came from when it was paid. They are stored separately and
never confused: the same allocation can be paid from any source.

Every new use must say **Paid from** (nothing is guessed):

| Paid from | Fund (available) | Cash awaiting banking | Bank account |
|---|---|---|---|
| **Unbanked cash** | down | **down by the same amount** (that cash can never be deposited again) | unchanged |
| **Banked funds** (choose account) | down | unchanged | a normal **Bank Adjustment (DECREASE)** is posted, so the account's estimated balance and the Bank Reconciliation stay correct |
| **Already recorded as historical pre-bank cash** (choose movement) | down | **unchanged** (already deducted once) | unchanged |
| **Part unbanked, part banked** | down | down by the unbanked part | decrease by the banked part |

Example: 500,000 collected and held, 500,000 awaiting banking; 200,000 used
from unbanked cash -> collected 500,000, used 200,000, available 300,000,
awaiting banking 300,000.

Checks (all server-side): unbanked cash cannot exceed the Mukululo cash that
really exists unbanked on that date (never Friday/Sunday cash); banked funds
cannot exceed the Mukululo money actually banked (recorded deposits owned by
Mukululo, less earlier banked uses) nor the chosen account's estimated balance.
Source amounts must add up to the use. A split is supported with at most one
unbanked part and one bank account; to pay from two bank accounts, record two
uses. A historical-movement link cannot be mixed with other sources.

The Add Use form shows Available Mukululo, Unbanked Mukululo cash and Banked
Mukululo, and the preview shows **Fund allocation** and **Payment source**
separately, with cash awaiting banking before -> after.

### Banking effects
* `awaiting_banking(MUKULULO)`, the pooled overall awaiting-banking figure, the
  dashboard cards, Banking > Monthly ("Mukululo Cash Used") and the Awaiting
  Banking report all subtract ACTIVE unbanked uses.
* **Hard deposit ceiling.** Once Mukululo cash has been spent by an ACTIVE
  unbanked use it cannot be banked again. A Mukululo deposit above what is left
  is refused server-side with *"Only UGX X of Mukululo cash is currently
  available to bank. UGX Y has already been used."* and **no override is
  offered or honoured**, nothing is written. The deposit override remains only
  as a soft correction for other cases (Friday/Sunday, or Mukululo with no
  active unbanked use). Banked uses and historical-link uses never reduce
  deposit capacity. If a use was entered in error: void it (with a reason),
  which restores the cash, then record the correct deposit.
* A **back-dated** deposit also cannot bank cash spent on a later date.
* Banked uses use the existing bank-adjustment mechanism (no parallel ledger).
  Bank adjustments are an immutable ledger, so a void adds the opposite
  **INCREASE** adjustment (linked on the use) instead of deleting anything.
* Every create/void writes audit entries for the use and for each adjustment.

### Void
Voiding reverses **both** sides: the allocation is released, unbanked cash
returns to cash awaiting banking, a bank adjustment is reversed, and a
historical-movement link is freed (the movement itself is never modified).

## The older "pre-bank issued cash" (historical cash movement) - read before deploying
The app already has a *cash-position* deduction: `historical_issued_allocated`
on `HistoricalOfficialMonthlyTotal` and `HistoricalCashMovement` rows. It was
loaded from the ledger with the history import (it is **data, not a constant in
code**; no amount, date or purpose is stored in the code). It is **pooled** over
Mukululo and Friday/Sunday and reduces **cash awaiting banking** only. The new
feature never reads it as a Mukululo deduction, never changes it, and nothing
was migrated or invented.

**If a historical movement and a Mukululo use are the SAME real payment** (for
example the land purchase), that cash has already been taken out of cash
awaiting banking once. Do **not** record it as unbanked cash (that would deduct
it twice). Record it with **Paid from = Already recorded as historical pre-bank
cash** and pick that movement. Then:
* the Mukululo fund recognises the use (available goes down),
* cash awaiting banking stays exactly as it is,
* the movement is untouched and is traceable from the use's detail page,
* the same movement (or part of it) cannot be linked to two active uses.

As a guard, choosing *unbanked cash* while an unlinked historical movement has
the same amount or the same date is refused until you either switch to the link
or tick "This is a different payment".

### Manual procedure for the existing land payment (after deployment)
1. Admin: find the real land payment in **Banking > Monthly > Historical
   Pre-Bank Cash Movements**. Decide whether that movement *is* the land payment.
2. If **yes**: **Banking > Mukululo Use > Add Use**: real payment date, the real
   amount, purpose "Land", recipient, reference, **Paid from = Already recorded
   as historical pre-bank cash**, select that movement. Confirm. Nothing about
   cash awaiting banking changes.
3. If it was paid from **bank** instead: Paid from = Banked funds and choose the
   account (a bank adjustment is posted - do not also post one by hand).
4. If it was a **separate, unrecorded** cash payment: Paid from = Unbanked cash
   and tick "different payment".
5. If part of one movement is the land payment (the movement was bigger), the
   link can cover part of it; the remainder stays available to link elsewhere.
Do not enter a second entry for the same payment. A wrong entry can be voided
(reason required) and re-entered; nothing is deleted.

### Uses saved before payment sources existed
A use created before this feature has no source rows. It shows **Not recorded**
and changes no cash or bank figure (exactly as when it was saved). To give it a
source, void it and add it again with the correct **Paid from**.
