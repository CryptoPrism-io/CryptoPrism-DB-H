"""Fast, lock-safe replacement for ``df.to_sql(table, engine, if_exists="replace")``.

``to_sql(..., if_exists="replace")`` runs DROP TABLE + CREATE TABLE + INSERT.
DROP needs an ACCESS EXCLUSIVE lock, so it queues behind every open reader
(API, dashboards, idle-in-transaction sessions) and can hang a cron run. While
the table is dropped, other sessions see it missing or empty, and grants and
indexes are lost on every run.

``write_table`` keeps the same result (same table name, same columns and types
that ``to_sql`` would create, same rows) but, in one transaction:

1. ``SET LOCAL lock_timeout`` so a blocked lock fails fast instead of hanging.
2. If the table exists with the same columns (same names, same order,
   compatible types): ``DELETE FROM`` it. DELETE only takes ROW EXCLUSIVE,
   which plain readers do not block. Readers keep seeing the old rows until
   commit, then the new rows. Grants and indexes survive.
3. Otherwise (missing table, or the columns changed): create it with
   ``df.head(0).to_sql(..., if_exists="replace")`` inside the same transaction.
4. Load the rows with one ``COPY ... FROM STDIN`` from an in-memory CSV.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import time

import pandas as pd
from pandas.io.sql import SQLDatabase, SQLTable
from sqlalchemy.engine import Connection, Engine

logger = logging.getLogger("db_write")

# Marker for NULL in the CSV sent to COPY. Using a marker (not the empty
# string) keeps empty strings as '' and missing values as NULL, like to_sql.
_NULL = r"\N"

# Existing column types that can take the type to_sql would create, without
# changing the stored values. Anything else means the table is recreated.
_COMPATIBLE = {
    "double precision": {"double precision"},
    "real": {"real", "double precision"},
    "bigint": {"bigint"},
    "integer": {"integer", "bigint"},
    "smallint": {"smallint", "integer", "bigint"},
    "text": {"text", "character varying"},
    "boolean": {"boolean"},
    "date": {"date"},
    "timestamp with time zone": {"timestamp with time zone"},
    "timestamp without time zone": {"timestamp without time zone"},
    "time without time zone": {"time without time zone"},
    "time with time zone": {"time with time zone"},
}

_TYPE_ALIASES = {"float": "double precision", "float(53)": "double precision", "float(24)": "real"}

_LOCK_TIMEOUT_RE = re.compile(r"^\d+(ms|s|min)?$")


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _desired_columns(conn: Connection, df: pd.DataFrame, table: str) -> list:
    """SQLAlchemy columns exactly as to_sql would create them for the full df."""
    return list(SQLTable(table, SQLDatabase(conn), frame=df, index=False).table.columns)


def _pg_type_name(conn: Connection, column) -> str:
    type_name = column.type.compile(dialect=conn.dialect).lower()
    return _TYPE_ALIASES.get(type_name, type_name)


def _existing_types(conn: Connection, table: str) -> list[tuple[str, str]] | None:
    """Columns of ``table`` in the current schema, in order, or None if missing."""
    rows = conn.exec_driver_sql(
        """
        SELECT a.attname, format_type(a.atttypid, NULL)
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = current_schema()
          AND c.relname = %(table)s
          AND c.relkind IN ('r', 'p')
          AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attnum
        """,
        {"table": table},
    ).fetchall()
    return [(r[0], r[1]) for r in rows] or None


def _columns_match(existing: list[tuple[str, str]], desired: list[tuple[str, str]]) -> bool:
    if [n for n, _ in existing] != [n for n, _ in desired]:
        return False
    return all(
        have in _COMPATIBLE.get(want, {want})
        for (_, have), (_, want) in zip(existing, desired)
    )


def _to_csv_buffer(df: pd.DataFrame) -> io.StringIO:
    buf = io.StringIO()
    df.to_csv(
        buf,
        index=False,
        header=False,
        na_rep=_NULL,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator="\n",
    )
    buf.seek(0)
    return buf


def write_table(
    df: pd.DataFrame | pd.Series,
    table: str,
    engine: Engine,
    lock_timeout: str = "15s",
) -> int:
    """Replace all rows of ``table`` with ``df`` in one transaction.

    Same result as ``df.to_sql(table, engine, if_exists="replace", index=False)``
    but without DROP TABLE on the normal path. Returns the number of rows written.
    Raises the database error (after one clear log line) if a lock cannot be
    taken within ``lock_timeout``.
    """
    if isinstance(df, pd.Series):  # to_sql accepts a Series too
        df = df.to_frame()
    if not _LOCK_TIMEOUT_RE.match(lock_timeout):
        raise ValueError(f"bad lock_timeout: {lock_timeout!r}")

    started = time.monotonic()
    database = engine.url.database
    mode = "delete+copy"
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"SET LOCAL lock_timeout = '{lock_timeout}'")
            existing = _existing_types(conn, table)
            columns = _desired_columns(conn, df, table)
            desired = [(c.name, _pg_type_name(conn, c)) for c in columns]
            if existing is not None and _columns_match(existing, desired):
                conn.exec_driver_sql(f"DELETE FROM {_quote_ident(table)}")
            else:
                mode = "create+copy" if existing is None else "recreate+copy"
                # Types come from the full df: an empty frame would lose the
                # inference for object columns holding dates or datetimes.
                df.head(0).to_sql(
                    table, conn, if_exists="replace", index=False,
                    dtype={c.name: c.type for c in columns},
                )

            if len(df):
                column_list = ", ".join(_quote_ident(str(c)) for c in df.columns)
                copy_sql = (
                    f"COPY {_quote_ident(table)} ({column_list}) FROM STDIN "
                    f"WITH (FORMAT csv, NULL '{_NULL}')"
                )
                cursor = conn.connection.cursor()
                try:
                    cursor.copy_expert(copy_sql, _to_csv_buffer(df))
                finally:
                    cursor.close()
    except Exception as exc:
        elapsed = time.monotonic() - started
        pgcode = getattr(exc, "pgcode", None) or getattr(getattr(exc, "orig", None), "pgcode", None)
        if pgcode == "55P03":  # lock_not_available
            logger.error(
                "write_table %s.%s: lock not acquired within %s (%.1fs); another "
                "session holds a conflicting lock. Nothing was changed.",
                database, table, lock_timeout, elapsed,
            )
        else:
            logger.error("write_table %s.%s failed after %.1fs: %s", database, table, elapsed, exc)
        raise

    elapsed = time.monotonic() - started
    logger.info("write_table %s.%s: %d rows in %.2fs (%s)", database, table, len(df), elapsed, mode)
    return len(df)
