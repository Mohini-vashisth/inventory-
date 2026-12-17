"""Excel files for the assistant: the rows go from the database straight into the file, never through the model."""

import re
import uuid
from pathlib import Path

from django.conf import settings
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from .assistant_db import run_query

MAX_SHEETS = 10
MAX_SHEET_ROWS = 20_000


def _safe(text, forbidden, limit, fallback):
    return re.sub(forbidden, ' ', ILLEGAL_CHARACTERS_RE.sub('', str(text))).strip(' .')[:limit] or fallback


def _write_row(sheet, number, values):
    for column, value in enumerate(values, start=1):
        if isinstance(value, bytes):
            value = ''
        if isinstance(value, str):
            value = ILLEGAL_CHARACTERS_RE.sub('', value)
        cell = sheet.cell(row=number, column=column, value=value)
        if isinstance(value, str):
            cell.data_type = 's'   # text stays text: a customer's "=..." must never run as a formula


def make_spreadsheet(title, sheets):
    """sheets is [{'name':..., 'sql':...}]. Returns (path under MEDIA_ROOT, [summary of each sheet]).
    Every query runs before anything is saved, so a bad one leaves no half-made file."""
    if not 1 <= len(sheets) <= MAX_SHEETS:
        raise ValueError(f'Give between 1 and {MAX_SHEETS} sheets.')
    book = Workbook()
    book.remove(book.active)
    summary = []
    for index, wanted in enumerate(sheets, start=1):
        columns, rows, truncated = run_query(wanted['sql'], MAX_SHEET_ROWS)
        sheet = book.create_sheet(_safe(wanted['name'], r'[\[\]:*?/\\]', 31, f'Sheet {index}'))
        _write_row(sheet, 1, columns)
        for number, row in enumerate(rows, start=2):
            _write_row(sheet, number, row)
        for column, heading in enumerate(columns, start=1):
            sheet.cell(row=1, column=column).font = Font(bold=True)
            longest = max([len(str(heading))] + [len(str(row[column - 1])) for row in rows[:200]])
            sheet.column_dimensions[get_column_letter(column)].width = min(longest + 2, 60)
        sheet.freeze_panes = 'A2'   # headings stay visible while scrolling
        summary.append({'sheet': sheet.title, 'rows': len(rows), 'columns': columns, 'truncated': truncated})
    # A random folder, so a file name cannot be guessed; /media/ is staff-only besides.
    relative = f"assistant/{uuid.uuid4().hex}/{_safe(title, r'[^A-Za-z0-9 _.-]', 60, 'report')}.xlsx"
    target = Path(settings.MEDIA_ROOT) / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    book.save(target)
    return relative, summary
