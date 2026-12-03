"""Persist FedWatch polling attempts and their Current probability snapshots."""

import csv
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path


DATA_DIR = Path(
    os.environ.get("FEDWATCH_DATA_DIR") or Path(__file__).resolve().parent / "data"
).expanduser().resolve()

LEGACY_FIELDS = [
    "meeting_date", "lower_bps", "upper_bps", "probability_pct",
    "source_as_of_ct", "captured_at_utc",
]
FIELDS = LEGACY_FIELDS + [
    "contract", "expires", "mid_price", "prior_volume", "prior_oi",
    "current_lower_bps", "current_upper_bps", "ease_pct", "no_change_pct", "hike_pct",
    "one_day_date", "one_day_pct", "one_week_date", "one_week_pct",
    "one_month_date", "one_month_pct",
]

_CREATE_RUNS = """
    CREATE TABLE IF NOT EXISTS poll_runs (
        run_id INTEGER PRIMARY KEY,
        dataset TEXT NOT NULL DEFAULT 'current',
        origin TEXT NOT NULL CHECK (origin IN ('poll', 'browser', 'csv_import')),
        scheduled_for_utc TEXT,
        started_at_utc TEXT,
        finished_at_utc TEXT,
        captured_at_utc TEXT,
        source_as_of TEXT,
        status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed')),
        error TEXT,
        CHECK (origin = 'csv_import' OR started_at_utc IS NOT NULL),
        CHECK ((status = 'failed') = (error IS NOT NULL))
    ) STRICT
"""
_CREATE_SNAPSHOTS = """
    CREATE TABLE IF NOT EXISTS rate_snapshots (
        run_id INTEGER NOT NULL REFERENCES poll_runs(run_id),
        meeting_date TEXT NOT NULL,
        lower_bps INTEGER NOT NULL,
        upper_bps INTEGER NOT NULL CHECK (upper_bps > lower_bps),
        probability_pct REAL CHECK (probability_pct BETWEEN 0 AND 100),
        source_as_of_ct TEXT NOT NULL,
        captured_at_utc TEXT NOT NULL,
        contract TEXT,
        expires TEXT,
        mid_price REAL,
        prior_volume INTEGER CHECK (prior_volume >= 0),
        prior_oi INTEGER CHECK (prior_oi >= 0),
        current_lower_bps INTEGER,
        current_upper_bps INTEGER CHECK (current_upper_bps > current_lower_bps),
        ease_pct REAL CHECK (ease_pct BETWEEN 0 AND 100),
        no_change_pct REAL CHECK (no_change_pct BETWEEN 0 AND 100),
        hike_pct REAL CHECK (hike_pct BETWEEN 0 AND 100),
        one_day_date TEXT,
        one_day_pct REAL CHECK (one_day_pct BETWEEN 0 AND 100),
        one_week_date TEXT,
        one_week_pct REAL CHECK (one_week_pct BETWEEN 0 AND 100),
        one_month_date TEXT,
        one_month_pct REAL CHECK (one_month_pct BETWEEN 0 AND 100),
        PRIMARY KEY (run_id, meeting_date, lower_bps, upper_bps)
    ) STRICT
"""
_INSERT_ROW = (
    f"INSERT INTO rate_snapshots (run_id, {', '.join(FIELDS)}) "
    f"VALUES (?, {', '.join('?' for _ in FIELDS)})"
)

# Typed observation columns. A table is scoped to a poll via run_id, allowing
# repeated polls to report identical values and preserving missing data as NULL.
_DATASET_COLUMNS = {
    "meeting_probabilities": {
        "method": "TEXT NOT NULL", "meeting_date": "TEXT NOT NULL",
        "lower_bps": "INTEGER NOT NULL", "upper_bps": "INTEGER NOT NULL",
        "probability_pct": "REAL CHECK (probability_pct BETWEEN 0 AND 100)",
    },
    "fed_funds_quotes": {
        "method": "TEXT NOT NULL", "contract": "TEXT NOT NULL", "price": "REAL",
    },
    "dot_points": {
        "vintage_date": "TEXT", "projection_period": "TEXT NOT NULL",
        "rate_pct": "REAL NOT NULL", "participant_count": "INTEGER NOT NULL CHECK (participant_count > 0)",
    },
    "dot_market_implied": {
        "vintage_date": "TEXT", "projection_period": "TEXT NOT NULL", "rate_pct": "REAL NOT NULL",
    },
    "dot_chart_images": {
        "vintage_date": "TEXT", "mime_type": "TEXT NOT NULL",
        "image_bytes": "BLOB NOT NULL CHECK (length(image_bytes) > 0)",
    },
    "sofr_daily": {
        "effective_date": "TEXT NOT NULL", "rate_pct": "REAL NOT NULL",
        "volume_billions_usd": "REAL", "percentile_1_pct": "REAL", "percentile_25_pct": "REAL",
        "percentile_75_pct": "REAL", "percentile_99_pct": "REAL", "revision_indicator": "TEXT",
    },
    "cvol_quotes": {
        "category": "TEXT", "product": "TEXT NOT NULL", "symbol": "TEXT",
        "cvol": "REAL", "cvol_change": "REAL", "futures_price": "REAL", "futures_change": "REAL",
    },
    "watch_meetings": {
        "meeting_date": "TEXT NOT NULL", "effective_date": "TEXT", "change_bps": "REAL",
        "target_lower_bps": "REAL", "target_upper_bps": "REAL", "target_rate_bps": "REAL",
        "spread_displayed": "REAL",
        "source_fields_json": "TEXT",
    },
    "watch_futures": {
        "contract": "TEXT NOT NULL", "contract_month": "TEXT",
        "current_price": "REAL", "implied_settlement_price": "REAL", "difference": "REAL",
    },
    "watch_fixings": {"series": "TEXT NOT NULL", "x": "TEXT NOT NULL", "value": "REAL"},
    "watch_term_curve": {"series": "TEXT NOT NULL", "x": "TEXT NOT NULL", "value": "REAL"},
}
_DATASET_TABLES = {
    "conditional": {"meeting_probabilities", "fed_funds_quotes"},
    "aggregated": {"meeting_probabilities", "fed_funds_quotes"},
    "dot_plot": {"dot_points", "dot_market_implied", "dot_chart_images"},
    "cvol": {"cvol_quotes"},
    "sofr_daily": {"sofr_daily"},
    "sofr_watch": {"watch_meetings", "watch_futures", "watch_fixings", "watch_term_curve"},
    "estr_watch": {"watch_meetings", "watch_futures", "watch_fixings", "watch_term_curve"},
}


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("UTC timestamp requires an explicit timezone")
    return value.astimezone(timezone.utc).isoformat()


def _now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _transaction(db_path):
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(_CREATE_RUNS)
        existing = {row[1] for row in conn.execute("PRAGMA table_info(poll_runs)")}
        for column, definition in (
            ("dataset", "TEXT NOT NULL DEFAULT 'current'"),
            ("captured_at_utc", "TEXT"), ("source_as_of", "TEXT"),
        ):
            if column not in existing:
                conn.execute(f"ALTER TABLE poll_runs ADD COLUMN {column} {definition}")
        conn.execute(_CREATE_SNAPSHOTS)
        conn.execute("CREATE INDEX IF NOT EXISTS snapshots_capture ON rate_snapshots(captured_at_utc)")
        if "captured_at_utc" not in existing:
            conn.execute("""
                UPDATE poll_runs SET (captured_at_utc, source_as_of) = (
                    SELECT captured_at_utc, source_as_of_ct FROM rate_snapshots
                    WHERE rate_snapshots.run_id = poll_runs.run_id LIMIT 1
                ) WHERE dataset='current' AND status='success'
            """)
        for table, columns in _DATASET_COLUMNS.items():
            definition = ", ".join(f"{name} {kind}" for name, kind in columns.items())
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS {table} ("
                f"run_id INTEGER NOT NULL REFERENCES poll_runs(run_id), {definition}) STRICT"
            )
            if table == "watch_meetings":
                present = {row[1] for row in conn.execute("PRAGMA table_info(watch_meetings)")}
                for name in columns.keys() - present:
                    conn.execute(f"ALTER TABLE watch_meetings ADD COLUMN {name} {columns[name]}")
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_run ON {table}(run_id)")
        yield conn
        conn.commit()
    finally:
        # Closing an uncommitted transaction rolls it back, including partially inserted bands.
        conn.close()


def start_run(db_path, *, scheduled_for_utc=None, origin="poll", dataset="current"):
    if origin not in ("poll", "browser"):
        raise ValueError(f"Unknown poll origin: {origin}")
    if dataset != "current" and dataset not in _DATASET_TABLES:
        raise ValueError(f"Unknown FedWatch dataset: {dataset}")
    scheduled = None if scheduled_for_utc is None else _utc(scheduled_for_utc)
    with _transaction(db_path) as conn:
        return conn.execute(
            "INSERT INTO poll_runs (origin, dataset, scheduled_for_utc, started_at_utc, status) "
            "VALUES (?, ?, ?, ?, 'running')", (origin, dataset, scheduled, _now()),
        ).lastrowid


def fail_run(db_path, run_id, error):
    with _transaction(db_path) as conn:
        conn.execute(
            "UPDATE poll_runs SET status='failed', finished_at_utc=?, error=? "
            "WHERE run_id=? AND status='running'", (_now(), str(error), run_id),
        )


def _values(run_id, record):
    values = dict(record, captured_at_utc=_utc(record["captured_at_utc"]))
    return (run_id, *(None if values.get(field) == "" else values.get(field) for field in FIELDS))


def finish_run(db_path, run_id, records):
    with _transaction(db_path) as conn:
        changed = conn.execute(
            "UPDATE poll_runs SET status='success', finished_at_utc=? "
            "WHERE run_id=? AND dataset='current' AND status='running'", (_now(), run_id),
        )
        if not changed.rowcount:
            raise ValueError(f"Run {run_id} is missing or already finished")
        rows = conn.executemany(_INSERT_ROW, (_values(run_id, record) for record in records))
        if not rows.rowcount:
            raise ValueError("A successful FedWatch run must contain at least one rate band")
        conn.execute(
            "UPDATE poll_runs SET (captured_at_utc, source_as_of) = "
            "(SELECT captured_at_utc, source_as_of_ct FROM rate_snapshots WHERE run_id=? LIMIT 1) "
            "WHERE run_id=?", (run_id, run_id),
        )


def finish_dataset(db_path, run_id, dataset, parsed, captured_at_utc, source_as_of=None):
    """Commit every observed row and the run's status in one transaction."""
    if dataset not in _DATASET_TABLES:
        raise ValueError(f"Unknown extended dataset: {dataset}")
    captured = _utc(captured_at_utc)
    with _transaction(db_path) as conn:
        changed = conn.execute(
            "UPDATE poll_runs SET status='success', finished_at_utc=?, captured_at_utc=?, "
            "source_as_of=? WHERE run_id=? AND dataset=? AND status='running'",
            (_now(), captured, source_as_of, run_id, dataset),
        )
        if not changed.rowcount:
            raise ValueError(f"Run {run_id} for {dataset} is missing or already finished")
        total = 0
        for table, rows in parsed.items():
            if table not in _DATASET_TABLES[dataset]:
                raise ValueError(f"Table {table!r} does not belong to {dataset!r}")
            columns = _DATASET_COLUMNS[table]
            sql = (f"INSERT INTO {table} (run_id, {', '.join(columns)}) "
                   f"VALUES (?, {', '.join('?' for _ in columns)})")
            for row in rows:
                extra = row.keys() - columns.keys()
                if extra:
                    raise ValueError(f"Unexpected columns for {table}: {sorted(extra)}")
                conn.execute(sql, (run_id, *(row.get(key) for key in columns)))
                total += 1
        if not total:
            raise ValueError(f"No observations for {dataset}")


def import_history(db_path, csv_path, *, only_if_empty=False):
    """Import existing Current captures; each new timestamp becomes one historical run."""
    path = Path(csv_path)
    imported = 0
    with _transaction(db_path) as conn:
        if only_if_empty and conn.execute("SELECT 1 FROM rate_snapshots LIMIT 1").fetchone():
            return 0
        if not path.exists():
            return 0
        with path.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            if reader.fieldnames is None:
                return 0
            if reader.fieldnames not in (LEGACY_FIELDS, FIELDS):
                raise ValueError(f"Unrecognized Current CSV header in {path}")
            for stamp, group in groupby(reader, key=lambda r: r["captured_at_utc"]):
                captured = _utc(stamp)
                existing = conn.execute(
                    "SELECT origin, run_id, meeting_date, lower_bps, upper_bps "
                    "FROM rate_snapshots JOIN poll_runs USING (run_id) WHERE captured_at_utc=?",
                    (captured,),
                ).fetchall()
                seen = {(meeting, lo, hi) for _, _, meeting, lo, hi in existing}
                run_id = next((rid for origin, rid, *_ in existing if origin == "csv_import"), None)
                for record in group:
                    if None in record or None in record.values():
                        raise ValueError(f"Malformed CSV row at line {reader.line_num}")
                    band = (record["meeting_date"], int(record["lower_bps"]), int(record["upper_bps"]))
                    if band in seen:
                        continue
                    if run_id is None:
                        # Historical CSV only records capture time; the poll start/end are unknown.
                        run_id = conn.execute(
                            "INSERT INTO poll_runs (origin, status, captured_at_utc, source_as_of) "
                            "VALUES ('csv_import', 'success', ?, ?)", (captured, record["source_as_of_ct"]),
                        ).lastrowid
                        imported += 1
                    record["captured_at_utc"] = captured
                    conn.execute(_INSERT_ROW, _values(run_id, record))
                    seen.add(band)
    return imported


def export_csv(db_path, csv_path):
    """Replace the CSV with a complete projection of committed observations."""
    path = Path(csv_path)
    with _transaction(db_path) as conn:
        rows = conn.execute(f"SELECT {', '.join(FIELDS)} FROM rate_snapshots ORDER BY run_id, rowid")
        tmp = tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=path.name + ".", suffix=".tmp",
            encoding="utf-8", newline="", delete=False,
        )
        try:
            with tmp:
                writer = csv.writer(tmp)
                writer.writerow(FIELDS)
                writer.writerows(rows)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
