"""Read a reviewed historical-book workbook (.xlsx) and import its MUKULULO rows.

The workbook is only a SOURCE of historical book detail. Nothing here reads a
contributor column from it, matches, merges or creates a contributor, and
nothing writes a ContributionTransaction or touches an accounting total. The
rows go through the existing historical-book pipeline
(``historical_book.plan_import`` / ``commit_import``), so the existing
source-row fingerprints make a re-import idempotent.

Only the ``Book Entries`` sheet is read, only rows whose Type is MUKULULO are
taken (Friday / Sunday / OTHER are counted and ignored) and every raw value is
kept exactly: book name, dates, amount, raw book line, review note.

What cannot be imported is reported, never invented:
  * a Mukululo row with no readable amount (the model forbids a missing or
    zero amount) -> kept in ``no_amount`` and parked in the temporary
    "Needs Amount" staging table with every source detail but NO amount. It is
    counted in no total until an Admin reads the amount off the physical book
    (or explicitly excludes the row with a reason);
  * a row the reviewer marked ``Import? = NO`` is kept but EXCLUDED, so it is
    preserved without ever being attributed to a contributor.
"""
from dataclasses import dataclass, field
from datetime import date, datetime

from app.extensions import db
from app.models import BookBatchStatus, CollectionType, HistoricalBookBatch, HistoricalBookEntry
from app.services import historical_book as hb
from app.services import mukululo_migration as mm

SHEET_NAME = "Book Entries"
SOURCE_PAGE = mm.SOURCE_PAGE
DEFAULT_BATCH_NAME = mm.DEFAULT_BATCH_NAME
MAX_ROWS = 5000

# header text (case/space-insensitive) -> key
COLUMN_ALIASES = {
    "source line": "source_line",
    "raw date": "raw_date",
    "collection date": "collection_date",
    "type": "type",
    "book name": "book_name",
    "amount (ugx)": "amount",
    "raw book line": "raw_line",
    "review notes": "review_note",
    "import?": "import_flag",
}
REQUIRED = ("source_line", "collection_date", "type", "book_name", "amount")


class WorkbookError(ValueError):
    """The file cannot be used. The message is safe to show."""


@dataclass
class WorkbookData:
    sheets: list = field(default_factory=list)
    columns_used: dict = field(default_factory=dict)      # key -> the header text found
    rows_in_sheet: int = 0
    other_type_rows: dict = field(default_factory=dict)   # {"FRIDAY": n, ...} (ignored)
    rows: list = field(default_factory=list)              # importer dicts (MUKULULO, has an amount)
    excluded: dict = field(default_factory=dict)          # source_row -> reason (kept, but excluded)
    no_amount: list = field(default_factory=list)         # MUKULULO rows with no usable amount
    bad_rows: list = field(default_factory=list)          # (source_line, reason) unusable rows

    @property
    def raw_names(self):
        """Every raw Mukululo name in the sheet, including those only on rows that still need an amount."""
        return {r["book_name"] for r in self.rows} | {r["book_name"] for r in self.no_amount}

    @property
    def names_needing_amount_only(self):
        return {r["book_name"] for r in self.no_amount} - {r["book_name"] for r in self.rows}


def _s(value):
    return "" if value is None else str(value).strip()


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _s(value)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _as_amount(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if value == int(value) and value > 0 else None
    text = _s(value).replace(",", "")
    return int(text) if text.isdigit() and int(text) > 0 else None


def read_workbook(source) -> WorkbookData:
    """``source`` is a path or a binary file object."""
    try:
        import openpyxl
        wb = openpyxl.load_workbook(source, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - any parser failure is "not a usable workbook"
        raise WorkbookError(f"This is not a readable .xlsx workbook ({type(exc).__name__}).")
    data = WorkbookData(sheets=list(wb.sheetnames))
    if SHEET_NAME not in wb.sheetnames:
        raise WorkbookError(f'The workbook has no "{SHEET_NAME}" sheet (found: {", ".join(wb.sheetnames)}).')
    sheet = wb[SHEET_NAME]
    it = sheet.iter_rows(values_only=True)
    header = next(it, None)
    if not header:
        raise WorkbookError(f'The "{SHEET_NAME}" sheet is empty.')
    index = {}
    for i, h in enumerate(header):
        key = COLUMN_ALIASES.get(" ".join(_s(h).lower().split()))
        if key and key not in index:
            index[key] = i
            data.columns_used[key] = _s(h)
    missing = [k for k in REQUIRED if k not in index]
    if missing:
        raise WorkbookError("Missing column(s) in the Book Entries sheet: " + ", ".join(missing) + ".")

    def cell(row, key):
        i = index.get(key)
        return row[i] if i is not None and i < len(row) else None

    seen_lines = set()
    for raw in it:
        if raw is None or all(v is None or _s(v) == "" for v in raw):
            continue
        data.rows_in_sheet += 1
        if data.rows_in_sheet > MAX_ROWS:
            raise WorkbookError(f"At most {MAX_ROWS} rows can be read at a time.")
        ctype = _s(cell(raw, "type")).upper()
        if ctype != "MUKULULO":
            data.other_type_rows[ctype or "(blank)"] = data.other_type_rows.get(ctype or "(blank)", 0) + 1
            continue
        line = _s(cell(raw, "source_line"))
        name = " ".join(_s(cell(raw, "book_name")).split())
        d = _as_date(cell(raw, "collection_date"))
        if not line or not name or d is None:
            data.bad_rows.append((line or "?", "missing source line, book name or a readable date"))
            continue
        if line in seen_lines:
            data.bad_rows.append((line, "source line appears twice in the sheet"))
            continue
        seen_lines.add(line)
        amount = _as_amount(cell(raw, "amount"))
        review = _s(cell(raw, "review_note")) or None
        flag = _s(cell(raw, "import_flag")).upper()
        if amount is None:
            data.no_amount.append({"source_line": line, "collection_date": d, "book_name": name,
                                   "raw_date": _s(cell(raw, "raw_date")), "raw_line": _s(cell(raw, "raw_line")),
                                   "review_note": review or ""})
            continue
        row = {
            "source_page": SOURCE_PAGE, "source_row": line, "collection_date": d.isoformat(),
            "collection_type": "MUKULULO", "book_name": name, "amount": amount,
            "raw_line": _s(cell(raw, "raw_line")), "raw_date": _s(cell(raw, "raw_date")),
            "review_note": review or "",
        }
        data.rows.append(row)
        if flag == "NO":
            data.excluded[line] = (review or "Marked NO (do not import) in the reviewed workbook")[:500]
    return data


def plan(data: WorkbookData):
    """Read-only preview of what an import would do."""
    planned = hb.plan_import(data.rows)
    summary = hb.summarize_plan(planned)
    summary["names"] = len(data.raw_names)
    summary["names_waiting"] = len(data.names_needing_amount_only)
    summary["excluded"] = len(data.excluded)
    summary["no_amount"] = len(data.no_amount)
    summary["staged_new"] = summary["staged_existing"] = 0
    if data.no_amount:
        from app.models import MukululoBookStaging
        known = {r.source_row for r in MukululoBookStaging.query.filter_by(source_page=SOURCE_PAGE).all()}
        summary["staged_existing"] = sum(1 for r in data.no_amount if r["source_line"] in known)
        summary["staged_new"] = len(data.no_amount) - summary["staged_existing"]
    summary["other_type_rows"] = sum(data.other_type_rows.values())
    return planned, summary


def get_or_create_batch(name, user, description=None):
    batch = HistoricalBookBatch.query.filter_by(name=name).first()
    if batch is None:
        batch = hb.create_batch(name, description or "Mukululo rows from the reviewed book workbook", user)
    return batch


def import_data(data: WorkbookData, user, batch_name=DEFAULT_BATCH_NAME):
    """Idempotent import into one DRAFT batch. Returns the importer summary."""
    batch = get_or_create_batch(batch_name, user)
    if batch.status == BookBatchStatus.FINALIZED:
        raise WorkbookError("That batch is finalized. Reopen it in Historical Records first.")
    summary = hb.commit_import(batch, data.rows, user)
    flagged = 0
    for line, reason in data.excluded.items():
        entry = HistoricalBookEntry.query.filter_by(source_page=SOURCE_PAGE, source_row=line,
                                                    collection_type=CollectionType.MUKULULO).first()
        if entry is not None and not entry.excluded and entry.batch_id == batch.id:
            hb.set_excluded(entry, True, reason, user)
            flagged += 1
    summary["excluded_now"] = flagged
    staged = mm.stage_rows(data.no_amount, user, batch=batch)
    summary.update({"staged": staged["staged"], "staged_existing": staged["existing"],
                    "staged_present": staged["present"]})
    summary["batch_id"] = batch.id
    return summary
