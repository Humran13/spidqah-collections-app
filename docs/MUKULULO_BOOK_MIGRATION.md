# One-time Mukululo book migration

Attributes the old handwritten-book **Mukululo** lines to existing contributors.
It is **attribution only**: no amount, date, total, deposit, bank figure, Daily
Close or reconciliation changes. Friday and Sunday are never part of it.

## What it reuses
* `historical_book_batches` / `historical_book_entries` - the rows. Matching sets
  `HistoricalBookEntry.contributor_id` (the field statements already read).
* The strict-cutover statement rule is unchanged: **before go-live** a statement
  counts only *finalized*, matched, non-excluded Mukululo book entries (ordinary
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
   contributor is created or matched. Rows with no readable amount cannot be stored
   (an amount is required and none is invented) - they are listed so you can enter
   them from the book in Historical Records. A row marked `Import? = NO` is kept but
   *excluded* (never attributed).
2. **Match**: select a system contributor (left, read live from the contributors
   table), tick every raw spelling that is theirs (right), *Assign Selected Names*,
   check the summary, *Confirm Assignment*. Matched names leave the unmatched list;
   progress is saved. Expand a name to see each contribution, raw line, page/row,
   batch and review flag.
3. **Fix mistakes** under *Assigned names*: Unassign (returns to unmatched) or
   Reassign (pick the new contributor). Each shows a preview and is audited.
4. **Verify & finalize**: needs 0 unmatched names (or an explicit, reasoned
   exclusion of a row in Historical Records), no unreviewed possible duplicates and no
   rows dated on/after go-live. Finalizing finalizes the Mukululo batch(es), marks the
   migration complete and read-only and starts including the historical rows in
   contributor statements. Nothing is deleted. To change an assignment later, reopen the
   batch in Historical Records (Admin, with a reason).

Until finalization, attributed rows are shown to the Admin on the contributor profile as
"awaiting migration finalization" and are **not** in any statement total.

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
  `app/services/mukululo_migration.py`, the registration lines in `app/__init__.py` and the
  Admin tile. (`book_workbook.py` and the CLI command may stay or go.)

Contributor profiles, statements, attributions and the audit trail do not import any of it
(`app/services/mukululo_statement.py` holds what they need).
