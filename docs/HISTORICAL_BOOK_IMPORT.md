# Historical book import (contributor attribution)

The old handwritten collection book is **already counted** in the locked
official monthly totals. Book entries only record **who** gave part of that
money. They are non-posting: they never create a transaction and never change
a collected, banked, Daily Close or reconciliation figure.

## Workflow (Admin / Data Entry)

1. **Reports -> Book Import** (or Admin -> Book Import): create a batch.
2. **Import** a CSV/JSON file (or **Add row**). The preview shows new rows,
   rows already present, possible duplicates, rows on/after the go-live date
   and errors. Nothing is saved until you confirm.
3. **Admin only:** match each book name to an *existing* contributor
   (Match button -> search -> choose). Nothing is ever matched automatically
   or by similarity. Ticking "Remember this exact name" stores an exact alias
   that later only pre-fills a suggestion; an Admin still confirms it
   (Confirm, or Confirm all).
4. Resolve flags: dates on/after go-live (fix or exclude), possible
   duplicates (Exclude one, or Keep both). A pre-go-live back-entry
   for the same person/date/amount is only noted; it never blocks finalizing.
5. **Finalize** (Admin). If some money remains unattributed you tick an
   acknowledgement; the official totals are not changed either way.
6. Check **Reports -> Historical Reconciliation** (Official total, Attributed,
   Unattributed, matched / unmatched / possible duplicates, status).

Only **finalized, matched, non-excluded, Mukululo** entries dated **before
go-live** appear in a contributor's Mukululo statement. Friday and Sunday
detail is kept (and reconciled) separately and never appears there.

## File format

| column | required | notes |
|---|---|---|
| `source_page` | yes | page label as in your photos, e.g. `12` or `12A` (max 50) |
| `collection_date` | yes | `YYYY-MM-DD`, a real past date |
| `collection_type` | yes | `MUKULULO`, `FRIDAY` or `SUNDAY` (kept separate) |
| `book_name` | yes | exactly as written/transcribed (max 200) |
| `amount` | yes | whole UGX, e.g. `10000` or `10,000`; no cents, > 0 |
| `source_row` | recommended | row/line number on the page |
| `reported_date` | no | `YYYY-MM-DD`; **only if genuinely known**. Blank shows as an em dash on the statement - the import date is never used |
| `note` | no | up to 500 characters |

CSV must be UTF-8 with a header row. JSON may be a list of objects with the
same keys, or `{"rows": [...]}`. A template with synthetic rows is in
[historical_book_import_template.csv](historical_book_import_template.csv)
(also downloadable in the app).

## Duplicate rules

* Same page + row + date + type + name + amount imported twice (even in
  another batch) is **skipped** - importing is idempotent.
* Same date + type + name + amount from a **different** page/row is **flagged
  as a possible duplicate**, never silently dropped. The Admin excludes one or
  marks "Keep" (separate contribution). Unresolved duplicates block
  finalizing.
* If `source_row` is blank, identical lines inside one file are all kept and
  flagged; re-importing the same file adds nothing.

## Importing the real transcription privately

Never commit real names, amounts or photos. Keep the reviewed file outside the
repository (for example in your own backup folder), then upload it through the
browser to the live app (Book Import -> Import), review the preview and
confirm. The repository ignores `private/` and `*.private.csv` as a safety net.


## Statement source rule (strict cutover)

Mukululo contributor/AGM statements read exactly two sources, split at the
go-live date:

- **Before go-live:** only finalized, manually matched book entries.
  Ordinary transactions dated before go-live (including back-entries) are
  never read by statements, so they cannot double-count. They are not
  deleted, voided or altered, and official totals are unchanged.
- **On/after go-live:** active Mukululo transactions.
