"""Tests for gcp_postgres_sandbox/technical_analysis/db_write.py against a real Postgres.

Run (any throwaway Postgres you own, never production):

    TEST_DATABASE_URL=postgresql+psycopg2://postgres@127.0.0.1:5432/postgres \
        python -m pytest tests/ -v

The tests create and drop their own tables (prefixed ``dbw_test_``).
Without TEST_DATABASE_URL they are skipped.
"""

import datetime as dt
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gcp_postgres_sandbox" / "technical_analysis"))
from db_write import write_table  # noqa: E402

DB_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def engine():
    eng = create_engine(DB_URL)
    yield eng
    with eng.begin() as conn:
        for (name,) in conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() "
            "AND tablename ILIKE 'dbw_test_%'"
        )):
            conn.exec_driver_sql(f'DROP TABLE IF EXISTS "{name}"')
    eng.dispose()


def column_types(engine, table):
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid "
            "WHERE c.relname = :t AND c.relnamespace = current_schema()::regnamespace "
            "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"
        ), {"t": table}).fetchall()


def read(engine, table):
    return pd.read_sql(f'SELECT * FROM "{table}"', engine)


def tricky_frame(n=50):
    rng = np.random.default_rng(7)
    ts = pd.date_range("2026-12-25 00:00", periods=n, freq="h", tz="UTC")
    df = pd.DataFrame({
        "slug": [f"coin-{i}" for i in range(n)],
        "Name With Caps": ['quote "x", comma' if i % 7 == 0 else f"Coin {i}" for i in range(n)],
        "timestamp": ts,
        "naive_ts": ts.tz_localize(None) + pd.Timedelta(microseconds=123456),
        "day": [dt.date(2026, 12, 1) + dt.timedelta(days=i % 20) for i in range(n)],
        "close": rng.normal(100, 30, n) * 1e-3 + 1 / 3,
        "m_pct_1d": rng.normal(0, 1, n),
        "volume": rng.integers(0, 2**53, n),
        "flag": rng.integers(0, 2, n).astype(bool),
        "rank": pd.array([i if i % 5 else None for i in range(n)], dtype="Int64"),
        "note": [None if i % 3 == 0 else ("" if i % 3 == 1 else "line1\nline2 ü") for i in range(n)],
    })
    df.loc[::4, "close"] = np.nan
    df.loc[1, "m_pct_1d"] = np.inf
    df.loc[2, "m_pct_1d"] = -np.inf
    df.loc[3, "timestamp"] = pd.NaT
    return df


def test_same_result_as_to_sql_replace(engine):
    df = tricky_frame()
    df.to_sql("dbw_test_old", engine, if_exists="replace", index=False)
    assert write_table(df, "dbw_test_New", engine) == len(df)

    assert [t for _, t in column_types(engine, "dbw_test_old")] == \
        [t for _, t in column_types(engine, "dbw_test_New")]
    old, new = read(engine, "dbw_test_old"), read(engine, "dbw_test_New")
    pd.testing.assert_frame_equal(old, new, check_exact=True)

    # And the values match what went in.
    assert new["close"].isna().sum() == df["close"].isna().sum()
    assert new.loc[1, "m_pct_1d"] == np.inf and new.loc[2, "m_pct_1d"] == -np.inf
    assert pd.isna(new.loc[3, "timestamp"])
    assert new.loc[0, "timestamp"] == df.loc[0, "timestamp"]
    assert new.loc[0, "naive_ts"] == df.loc[0, "naive_ts"]
    assert list(new["note"][:3]) == [None, "", "line1\nline2 ü"]
    assert new["volume"].tolist() == df["volume"].tolist()
    np.testing.assert_array_equal(new["close"].to_numpy(), df["close"].to_numpy())


def test_rewrite_keeps_table_grants_and_indexes(engine):
    write_table(tricky_frame(30), "dbw_test_keep", engine)
    with engine.begin() as conn:
        conn.exec_driver_sql('CREATE INDEX dbw_test_keep_slug ON "dbw_test_keep" (slug)')
        conn.exec_driver_sql('GRANT SELECT ON "dbw_test_keep" TO PUBLIC')
        oid_before = conn.exec_driver_sql("SELECT 'dbw_test_keep'::regclass::oid").scalar()

    df2 = tricky_frame(40)
    write_table(df2, "dbw_test_keep", engine)

    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT 'dbw_test_keep'::regclass::oid").scalar() == oid_before
        assert conn.exec_driver_sql("SELECT to_regclass('dbw_test_keep_slug')").scalar() is not None
        assert conn.exec_driver_sql(
            "SELECT has_table_privilege('public', 'dbw_test_keep', 'SELECT')"
        ).scalar()
    assert len(read(engine, "dbw_test_keep")) == 40


def test_changed_columns_recreate_table(engine):
    write_table(tricky_frame(10), "dbw_test_cols", engine)

    df2 = pd.DataFrame({"slug": ["a", "b"], "new_col": [1.5, None]})
    write_table(df2, "dbw_test_cols", engine)
    assert [c for c, _ in column_types(engine, "dbw_test_cols")] == ["slug", "new_col"]
    pd.testing.assert_frame_equal(read(engine, "dbw_test_cols"), df2)

    # A type change on the same column name also recreates (float -> text).
    df3 = pd.DataFrame({"slug": ["a"], "new_col": ["now text"]})
    write_table(df3, "dbw_test_cols", engine)
    assert column_types(engine, "dbw_test_cols")[1][1] == "text"
    pd.testing.assert_frame_equal(read(engine, "dbw_test_cols"), df3)


def test_series_is_written_like_to_sql(engine):
    s = pd.Series([1.5, None, 3.0], name="close")
    s.to_sql("dbw_test_s_old", engine, if_exists="replace", index=False)
    write_table(s, "dbw_test_s_new", engine)
    pd.testing.assert_frame_equal(read(engine, "dbw_test_s_old"), read(engine, "dbw_test_s_new"))


def test_empty_frame_empties_table_but_keeps_it(engine):
    df = tricky_frame(5)
    write_table(df, "dbw_test_empty", engine)
    write_table(df.head(0), "dbw_test_empty", engine)
    assert len(read(engine, "dbw_test_empty")) == 0
    assert len(column_types(engine, "dbw_test_empty")) == df.shape[1]


def _hold_lock(engine, sql, ready, release):
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        conn.exec_driver_sql(sql)
        ready.set()
        release.wait(30)
        conn.exec_driver_sql("ROLLBACK")


def _with_lock_held(engine, sql):
    ready, release = threading.Event(), threading.Event()
    t = threading.Thread(target=_hold_lock, args=(engine, sql, ready, release), daemon=True)
    t.start()
    assert ready.wait(10)
    return release, t


def test_open_reader_does_not_block_write(engine):
    """An idle-in-transaction reader (the API / leaked connection case) used to
    block DROP TABLE forever. DELETE + COPY does not need that lock."""
    df = tricky_frame(20)
    write_table(df, "dbw_test_reader", engine)
    release, t = _with_lock_held(engine, 'SELECT count(*) FROM "dbw_test_reader"')
    try:
        started = time.monotonic()
        write_table(tricky_frame(25), "dbw_test_reader", engine, lock_timeout="2s")
        assert time.monotonic() - started < 2

        # The old method waits on the same reader (here cut off by a lock_timeout).
        old_engine = create_engine(DB_URL, connect_args={"options": "-c lock_timeout=1000"})
        with pytest.raises(OperationalError, match="lock timeout"):
            df.to_sql("dbw_test_reader", old_engine, if_exists="replace", index=False)
        old_engine.dispose()
    finally:
        release.set()
        t.join()
    assert len(read(engine, "dbw_test_reader")) == 25


@pytest.mark.parametrize("case", ["conflicting_lock", "schema_change_with_reader"])
def test_blocked_write_fails_fast_and_changes_nothing(engine, case):
    df = tricky_frame(20)
    write_table(df, "dbw_test_block", engine)
    if case == "conflicting_lock":
        lock_sql, new_df = 'LOCK TABLE "dbw_test_block" IN SHARE MODE', tricky_frame(30)
    else:
        lock_sql, new_df = 'SELECT 1 FROM "dbw_test_block" LIMIT 1', pd.DataFrame({"x": [1]})

    release, t = _with_lock_held(engine, lock_sql)
    try:
        started = time.monotonic()
        with pytest.raises(OperationalError, match="lock timeout"):
            write_table(new_df, "dbw_test_block", engine, lock_timeout="1s")
        assert time.monotonic() - started < 5
    finally:
        release.set()
        t.join()
    assert len(read(engine, "dbw_test_block")) == 20
    assert column_types(engine, "dbw_test_block")[0][0] == "slug"


def test_concurrent_reader_never_sees_empty_or_missing_table(engine):
    n_old, n_new = 200_000, 200_001
    big = pd.DataFrame({"slug": np.arange(n_new).astype(str), "v": np.random.default_rng(1).random(n_new)})
    write_table(big.head(n_old), "dbw_test_live", engine)

    seen, errors, stop = set(), [], threading.Event()

    def reader():
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            while not stop.is_set():
                try:
                    seen.add(conn.exec_driver_sql('SELECT count(*) FROM "dbw_test_live"').scalar())
                except Exception as exc:  # table missing would land here
                    errors.append(exc)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    time.sleep(0.2)
    write_table(big, "dbw_test_live", engine)
    time.sleep(0.2)
    stop.set()
    t.join()

    assert not errors
    assert seen <= {n_old, n_new}
    assert n_new in seen
