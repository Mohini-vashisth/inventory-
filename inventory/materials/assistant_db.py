"""The assistant's only way into the database: a separate read-only connection.

The SQL it runs is written by a language model, which also reads text that customers typed,
so nothing here trusts the SQL. The database itself refuses whatever is not allowed."""

import sqlite3
import time
from functools import partial
from pathlib import Path

from django.db import connection

BLOCKED_TABLES = {'materials_accesscode', 'materials_whatsappmessage', 'materials_assistantexchange'}
BLOCKED_COLUMNS = {'quote_token', 'portal_token'}   # secret links: whoever has one can open a customer's pages
TIME_LIMIT_SECONDS = 5

# Ready-made answers for figures the app normally works out in Python, so the model does not have to.
VIEWS = {
    'coil_stock': """
        SELECT m.coil_no, m.date, m.grade, m.size, m.company, m.vendor, m.heat_no,
               m.quantity AS received_kg,
               ROUND(m.legacy_used_weight + COALESCE(p.picked, 0), 3) AS used_kg,
               ROUND(m.quantity - m.legacy_used_weight - COALESCE(p.picked, 0), 3) AS remaining_kg,
               m.archived_at IS NOT NULL AS archived
        FROM materials_material m
        LEFT JOIN (SELECT coil_id, SUM(weight_allocated) AS picked
                   FROM materials_ordercoilpick GROUP BY coil_id) p ON p.coil_id = m.coil_no""",
    'order_prices': """
        SELECT o.id AS order_id, o.order_no,
               COALESCE(l.rate_per_kg, o.rate_per_kg) AS rate_per_kg,
               CASE WHEN l.rate_per_kg IS NOT NULL THEN l.discount_pct ELSE 0 END AS discount_pct
        FROM materials_order o
        LEFT JOIN materials_quotationlineitem l ON l.id = o.quotation_line_id""",
}


def _authorize(real_tables, action, table, column, database, view):
    """SQLite asks this before every single thing a statement does."""
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_DENY if column == 'load_extension' else sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        if table in VIEWS or (table.startswith('materials_') and table not in BLOCKED_TABLES):
            return sqlite3.SQLITE_IGNORE if column in BLOCKED_COLUMNS else sqlite3.SQLITE_OK   # IGNORE reads as NULL
        if column == '' and database is None and table not in real_tables:
            return sqlite3.SQLITE_OK   # counting a query's own working table (WITH x AS ...)
    return sqlite3.SQLITE_DENY   # everything else: insert, update, delete, drop, attach, pragma, other tables


def _connect():
    name = str(connection.settings_dict['NAME'])
    uri = name if name.startswith('file:') else Path(name).resolve().as_uri() + '?mode=ro'
    db = sqlite3.connect(uri, uri=True, timeout=5)
    for view, sql in VIEWS.items():
        db.execute(f'CREATE TEMP VIEW {view} AS {sql}')   # temporary: lives only in this connection
    real_tables = {row[0] for row in db.execute('SELECT name FROM sqlite_master')} | {'sqlite_master', 'sqlite_schema'}
    db.set_authorizer(partial(_authorize, real_tables))                          # from here on, look but don't touch
    return db


def run_query(sql, max_rows):
    """Returns (column names, rows, truncated). Raises sqlite3.Error or sqlite3.Warning for refused or bad SQL."""
    db = _connect()
    try:
        deadline = time.monotonic() + TIME_LIMIT_SECONDS
        db.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)   # stops a runaway query
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)                   # no giant values
        cursor = db.execute(sql)   # runs one statement only
        if cursor.description is None:
            return [], [], False
        rows = cursor.fetchmany(max_rows + 1)
        return [d[0] for d in cursor.description], rows[:max_rows], len(rows) > max_rows
    finally:
        db.close()
