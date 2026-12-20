# One-time Mukululo book migration

Attributes the old handwritten-book **Mukululo** lines to existing contributors.
It is **attribution only**: no amount, date, total, deposit, bank figure, Daily
Close or reconciliation changes. Friday and Sunday are never part of it.

## What it reuses
* `historical_book_batches` / `historical_book_entries` - the rows. Matching sets
  `HistoricalBookEntry.contributor_id` (the field statements already read).
* The strict-cutover statement rule: **before go-live** a statement counts only
  *confirmed*, matched, non-excluded Mukululo book entries - confirmed means an Admin
  assigned it here (`match_source = MIGRATION`) or its batch is finalized (ordinary
  back-entered transactions before go-live are never read, so nothing is counted
  twice); **on/after go-live** it counts active live Mukululo transactions.
* Per-entry audit records plus one `MukululoBookAssignment` audit record per
  spelling decision (assign / unassign / reassign / finalize).

Schema change: three nullable text columns on `historical_book_entries`
(`raw_line`, `raw_date`, `review_note`) - migration `d4e6f8a0b2c3`, additive.
The existing `historical_book_aliases` table is **not** used: it is keyed
case-insensitively (`Abbas` = `ABBAS`), whereas this workflow keeps every raw
spelling separate.

## Steps (Admin)
1. **Import the reviewed workbook** (idempotent). Either
   * in the app: Admin > Mukululo Book Migration > *Import book data* (upload the
     `.xlsx`, check the preview, confirm), or
   * on the server: `flask import-mukululo-book <file.xlsx>` (dry run) then
     `flask import-mukululo-book <file.xlsx> --commit --admin-username <admin>`.

   Only the **Book Entries** sheet is read, only `MUKULULO` rows are taken, and no
   contributor is created or matched. Rows with no readable amount are **not lost and
   not invented**: they are kept in the temporary *Needs Amount* staging table with
   every source detail (line, raw name, date as written and parsed, original book line,
   review note) and no amount, and count in no total. A row marked `Import? = NO` is
   kept but *excluded* (never attributed).
2. **Needs Amount** (Admin > Mukululo Book Migration > *Needs Amount*): open each row,
   read the amount off the physical book, enter *Amount (UGX)* and tick the confirmation.
   The row is promoted into the normal historical Mukululo entries (exact name, date, raw
   line and review note preserved; who/when audited), is **not** matched to anyone and no
   contributor is created, and its name joins the unmatched-name list (if not already
   matched). If a row truly cannot be recovered, *Exclude unresolved row* needs a reason
   and a confirmation; it stays visible under Needs Amount (Excluded), on the
   verification screen and in the history, and is never counted. An excluded row can be
   restored while the migration is open.
3. **Match**: select a system contributor (left, read live from the contributors
   table), tick every raw spelling that is theirs (right), *Assign Selected Names*,
   check the summary, *Confirm Assignment*. Matched names leave the unmatched list;
   progress is saved. Expand a name to see each contribution, raw line, page/row,
   batch and review flag.
4. **Fix mistakes** under *Assigned names*: Unassign (returns to unmatched) or
   Reassign (pick the new contributor). Each shows a preview and is audited.
5. **Verify & finalize**: needs **0 unresolved Mukululo rows** (each entered or
   explicitly excluded with a reason) *and* 0 unmatched names (or an explicit, reasoned
   exclusion of a row in Historical Records). "Unmatched names = 0" alone is not
   completion. The screen lists source rows, imported/valid, excluded duplicates,
   unresolved, excluded-unresolved, matched/unmatched names, attributed amount and the
   official remainder. It also needs no unreviewed possible duplicates and no
   rows dated on/after go-live. Finalizing finalizes the Mukululo batch(es) and marks the
   migration complete and read-only. It does NOT decide when attributed rows become
   visible (they already are). Nothing is deleted. To change an assignment later, reopen the
   batch in Historical Records (Admin, with a reason).

Attributed rows are in the contributor's totals, report, PDF and AGM statement **as soon
as the Admin assigns them** (also for assignments made before this rule - it is a query
rule, so no data migration or re-import is needed). Every contributor profile has a
**Historical Book Contributions** page (raw names, dates, amounts, historical / live /
combined subtotals, count; Admins get a link to manage assignments while the migration is
open). Statements, PDFs and AGM statements made while the migration is open are marked
**PROVISIONAL** on screen (printed and PDF reports carry the discreet note "Report based
on recorded contributions to date; historical records may be incomplete." instead); the
mark disappears on finalization (or with
`MUKULULO_MIGRATION_ENABLED=0`). No live transaction is created and no official total,
banking, cash or reconciliation figure is touched.

## Permanent result (does not need the screen)
The contributor profile shows the Mukululo summary (Historical / Live / Total, count,
first and latest date, target and remaining if one exists), the full dated contribution
history (filter All / Historical / Live), and - for Admin - *Historical book names*. The
AGM HTML/PDF statement shows book names and Historical / Live subtotals. Friday and Sunday
never appear.

## Retiring the temporary screen
* Set `MUKULULO_MIGRATION_ENABLED=0` - every `/migration/mukululo/*` route returns 404 and
  the Admin tile disappears; or
* delete `app/blueprints/mukululo_migration/`, `app/templates/mukululo_migration/`,
  `app/services/mukululo_migration.py` (and the importer in `book_workbook.py`, which uses it), the registration lines in `app/__init__.py` and the
  Admin tile. (`book_workbook.py` and the CLI command may stay or go.)

Contributor profiles, statements, attributions and the audit trail do not import any of it
(`app/services/mukululo_statement.py` holds what they need).
