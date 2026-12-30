"""The Google Sheet: where companies come from and where verdicts go back.

Writing is a reconcile, not an append: re-read the Sheet, find each company's row(s) by identity,
and write only the cells that differ. People can sort, insert or delete rows mid-run without a
verdict landing on the wrong company, and a failed write is repaired on the next run.
"""

import csv
import os
import re
import threading
from dataclasses import dataclass, field

import gspread
from gspread.utils import ValueInputOption, rowcol_to_a1

from app.config import get_settings
from app.net import normalize_domain

INPUTS = ["Company", "Website"]
OUTPUTS = [
    "Status",
    "Fit",
    "Confidence",
    "Reasoning",
    "Evidence",
    "Follow-up question",
    "Last checked (UTC)",
]


def company_key(name: str, website: str) -> str:
    """Identity of a row. Domain when there is one, so 'Acme' and 'ACME Inc' + acme.com merge."""
    domain = normalize_domain(website)
    if domain:
        return domain
    return "name:" + re.sub(r"[\W_]+", "-", name.strip().lower()).strip("-")[:200]


@dataclass
class Row:
    number: int  # 1-based, as shown in the Sheet
    name: str
    website: str
    outputs: dict[str, str] = field(default_factory=dict)
    key: str = ""
    error: str = ""


def parse_rows(values: list[list[str]]) -> list[Row]:
    if not values:
        return []
    header = [h.strip().lower() for h in values[0]]
    if "company" not in header:
        raise ValueError("The Sheet needs a header row with a 'Company' column")

    def cell(row: list[str], column: str) -> str:
        i = header.index(column.lower()) if column.lower() in header else -1
        return str(row[i]).strip() if 0 <= i < len(row) else ""

    rows = []
    for number, raw in enumerate(values[1:], start=2):
        name, website = cell(raw, "Company")[:200], cell(raw, "Website")
        if not name and not website:
            continue
        row = Row(number, name, website, {c: cell(raw, c) for c in OUTPUTS})
        try:
            row.key = company_key(name, website)
            row.name = name or row.key
            if row.key == "name:":
                raise ValueError(f"'{name}' is not a usable company name")
        except ValueError as exc:
            row.error = str(exc)
        rows.append(row)
    return rows


class Sheet:
    """Base class: subclasses only provide raw cell access."""

    def __init__(self) -> None:
        self._mutex = threading.Lock()

    def _values(self) -> list[list[str]]:
        raise NotImplementedError

    def _update(self, cells: list[tuple[int, int, str]]) -> None:
        raise NotImplementedError

    def _values_with_headers(self) -> list[list[str]]:
        values = self._values()
        header = [h.strip().lower() for h in values[0]] if values else []
        missing = [c for c in INPUTS + OUTPUTS if c.lower() not in header]
        if missing:
            if header and "company" not in header:
                raise ValueError("The Sheet needs a header row with a 'Company' column")
            start = len(header) + 1
            self._update([(1, start + i, name) for i, name in enumerate(missing)])
            values = self._values()
        return values

    def read(self) -> list[Row]:
        with self._mutex:
            return parse_rows(self._values_with_headers())

    def reconcile(self, wanted: dict[str, dict[str, str]]) -> int:
        """Make every row whose key is in `wanted` show those outputs. Returns cells changed."""
        with self._mutex:
            values = self._values_with_headers()
            columns = {h.strip().lower(): i for i, h in enumerate(values[0], start=1)}
            changes = []
            for row in parse_rows(values):
                target = wanted.get(row.key) if not row.error else {"Status": f"⚠ {row.error}"}
                for column, value in (target or {}).items():
                    if row.outputs[column] != value.strip():
                        changes.append((row.number, columns[column.lower()], value))
            if changes:
                self._update(changes)
            return len(changes)

    def add(self, name: str, website: str) -> bool:
        """Append a company unless it is already listed."""
        key = company_key(name, website)
        with self._mutex:
            values = self._values_with_headers()
            if any(r.key == key for r in parse_rows(values)):
                return False
            header = [h.strip().lower() for h in values[0]]
            row = len(values) + 1
            self._update(
                [
                    (row, header.index("company") + 1, name),
                    (row, header.index("website") + 1, website),
                ]
            )
            return True


class GoogleSheet(Sheet):
    def __init__(self) -> None:
        super().__init__()
        settings = get_settings()
        # Service account limited to the spreadsheets scope; it only sees Sheets shared with it.
        client = gspread.service_account_from_dict(
            settings.service_account_info,
            scopes=["https://www.googleapis.com/auth/spreadsheets"],
            http_client=gspread.BackOffHTTPClient,
        )
        client.set_timeout(30)
        book = client.open_by_key(settings.google_sheet_id)
        tab = settings.google_worksheet
        self._ws = book.worksheet(tab) if tab else book.sheet1

    def _values(self):
        return self._ws.get_all_values()

    def _update(self, cells):
        needed = max(col for _, col, _ in cells)
        if needed > self._ws.col_count:
            self._ws.add_cols(needed - self._ws.col_count)
        last_row = max(row for row, _, _ in cells)
        if last_row > self._ws.row_count:
            self._ws.add_rows(last_row - self._ws.row_count + 50)
        # RAW: scraped text such as "=IMPORTXML(...)" is stored as text, never run as a formula.
        self._ws.batch_update(
            [{"range": rowcol_to_a1(r, c), "values": [[v]]} for r, c, v in cells],
            value_input_option=ValueInputOption.raw,
        )


class CsvSheet(Sheet):
    """Same behaviour on a local CSV file, for tests and for running without Google."""

    def __init__(self, path: str | None = None) -> None:
        super().__init__()
        self.path = path or get_settings().csv_path

    def _values(self):
        if not os.path.exists(self.path):
            return []
        with open(self.path, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        width = max((len(r) for r in rows), default=0)
        return [r + [""] * (width - len(r)) for r in rows]

    def _update(self, cells):
        rows = self._values()
        height = max(len(rows), max(r for r, _, _ in cells))
        width = max(len(rows[0]) if rows else 0, max(c for _, c, _ in cells))
        rows = [r + [""] * (width - len(r)) for r in rows]
        rows += [[""] * width for _ in range(height - len(rows))]
        for r, c, value in cells:
            rows[r - 1][c - 1] = value
        with open(self.path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)


_sheet: Sheet | None = None


def get_sheet() -> Sheet:
    global _sheet
    if _sheet is None:
        _sheet = CsvSheet() if get_settings().sheet_backend == "csv" else GoogleSheet()
    return _sheet
