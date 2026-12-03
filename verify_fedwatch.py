"""Run offline regressions and a full live collection against an isolated SQLite copy."""
import argparse
import csv
import os
import shutil
import sqlite3
import struct
import subprocess
import time
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from fedwatch_db import DATA_DIR

ROOT = Path(__file__).resolve().parent
DATABASE = Path("data") / "FedWatch.sqlite3"
# Each predicate requires at least one meaningful row from this particular poll.
REQUIRED = {
    "current": {"rate_snapshots": "lower_bps < upper_bps AND probability_pct IS NOT NULL"},
    "conditional": {
        "meeting_probabilities": "method = 'conditional' AND probability_pct IS NOT NULL",
        "fed_funds_quotes": "method = 'conditional' AND price IS NOT NULL",
    },
    "aggregated": {
        "meeting_probabilities": "method = 'aggregated' AND probability_pct IS NOT NULL",
        "fed_funds_quotes": "method = 'aggregated' AND price IS NOT NULL",
    },
    "sofr_watch": {
        "watch_meetings": "change_bps IS NOT NULL AND target_lower_bps IS NOT NULL",
        "watch_futures": "current_price IS NOT NULL AND implied_settlement_price IS NOT NULL",
        "watch_fixings": "x <> '' AND series <> '' AND value IS NOT NULL",
        "watch_term_curve": "x <> '' AND series <> '' AND value IS NOT NULL",
    },
    "estr_watch": {
        "watch_meetings": "effective_date IS NOT NULL AND target_rate_bps IS NOT NULL",
        "watch_futures": "current_price IS NOT NULL AND implied_settlement_price IS NOT NULL",
        "watch_fixings": "x <> '' AND series <> '' AND value IS NOT NULL",
        "watch_term_curve": "x <> '' AND series <> '' AND value IS NOT NULL",
    },
    "cvol": {"cvol_quotes": "product <> '' AND cvol IS NOT NULL"},
    "dot_plot": {"dot_points": "participant_count > 0 AND rate_pct IS NOT NULL"},
    "sofr_daily": {"sofr_daily": "effective_date IS NOT NULL AND rate_pct IS NOT NULL"},
}


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def stage_project(stage):
    for path in ROOT.glob("*.py"):
        shutil.copy2(path, stage / path.name)
    shutil.copytree(ROOT / "tests", stage / "tests")
    source_db = DATA_DIR / DATABASE.name
    if source_db.is_file():
        (stage / DATABASE).parent.mkdir(parents=True, exist_ok=True)
        with closing(readonly(source_db)) as source:
            with closing(sqlite3.connect(stage / DATABASE)) as target:
                source.backup(target)


def last_run(stage):
    if not (stage / DATABASE).exists():
        return 0
    with closing(readonly(stage / DATABASE)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='poll_runs'").fetchone():
            return 0
        return db.execute("SELECT coalesce(max(run_id), 0) FROM poll_runs").fetchone()[0]


def original_png(image):
    mime, data = image
    if mime != "image/png" or not isinstance(data, bytes) or len(data) < 45:
        return False
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        return False
    width, height = struct.unpack(">II", data[16:24])
    return width > 0 and height > 0 and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82")


def check_live(stage, before, report):
    errors = []
    with closing(readonly(stage / DATABASE)) as db:
        db.row_factory = sqlite3.Row
        runs = db.execute("SELECT * FROM poll_runs WHERE run_id > ? ORDER BY run_id", (before,)).fetchall()
        for name, tables in REQUIRED.items():
            group = [row for row in runs if row["dataset"] == name]
            if len(group) != 1:
                errors.append(f"{name}: expected one new poll, got {len(group)}")
                continue
            run = group[0]
            if (run["status"] != "success" or run["origin"] != "poll" or run["error"]
                    or not run["captured_at_utc"] or not run["finished_at_utc"]):
                errors.append(f"{name}: origin={run['origin']} status={run['status']} {run['error'] or ''}")
                continue
            counts = []
            for table, predicate in tables.items():
                total, valid = db.execute(
                    f"SELECT count(*), count(CASE WHEN {predicate} THEN 1 END) FROM {table} WHERE run_id=?",
                    (run["run_id"],),
                ).fetchone()
                counts.append(f"{table}={total}")
                if not valid:
                    errors.append(f"{name}: no populated {table} rows")
            if name == "dot_plot":
                images = db.execute(
                    "SELECT mime_type, image_bytes FROM dot_chart_images WHERE run_id=?", (run["run_id"],)
                ).fetchall()
                if not any(original_png(image) for image in images):
                    errors.append("dot_plot: no intact source PNG header and end marker")
                red = db.execute("SELECT count(*) FROM dot_market_implied WHERE run_id=?", (run["run_id"],)).fetchone()[0]
                counts.extend([f"images={len(images)}", f"numeric_market_dots={red} (optional)"])
            report(f"{name} run_id={run['run_id']} " + ", ".join(counts))
        if len(runs) != len(REQUIRED):
            errors.append(f"expected {len(REQUIRED)} new runs, got {len(runs)}")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            errors.append("SQLite integrity or foreign-key check failed")
    current_csv = stage / "data" / "FedWatch_Current.csv"
    if not current_csv.is_file():
        errors.append("Current CSV missing")
    else:
        with current_csv.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            if not next(reader, []) or not next(reader, []):
                errors.append("Current CSV has no header or data")
    if errors:
        raise ValueError("\n".join(errors))


def check_history(stage, report):
    exports = list((stage / "data" / "raw").glob("FedWatch_AllMeetings_*.csv"))
    if len(exports) != 1:
        raise ValueError(f"Expected one new AllMeetings CSV, found {len(exports)}")
    with exports[0].open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        first = ",".join(next(reader, [])).lower()
        second = next(reader, [])
        count = sum(1 for row in reader if row and row[0].strip() and any(cell.strip() for cell in row[1:]))
    if "history for" not in first or "fed meeting" not in first or not second or second[0].strip().lower() != "date" or not count:
        raise ValueError("AllMeetings CSV missing expected headers or dated observations")
    report(f"AllMeetings CSV: {count} data rows")


def wait_with_progress(child, mirror, name, timeout=600, heartbeat=15):
    """Echo completed UTF-8 log lines while the child writes directly to the original log."""
    started = time.monotonic()
    last_output = started
    pending = b""

    def show_lines(final=False):
        nonlocal pending
        data = pending + mirror.read()
        end = len(data) if final else data.rfind(b"\n") + 1
        pending = data[end:]
        if not end:
            return False
        text = data[:end].decode("utf-8", errors="replace").replace("\r\n", "\n")
        encoding = sys.stdout.encoding or "utf-8"
        print(text.encode(encoding, "backslashreplace").decode(encoding), end="", flush=True)
        return True

    try:
        while child.poll() is None:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(child.args, timeout)
            try:
                child.wait(timeout=min(1.0, remaining))
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if show_lines():
                last_output = now
            elif child.returncode is None and now - last_output >= heartbeat:
                print(f"[验收] {name} 仍在运行，已用 {now - started:.0f} 秒，等待新的日志行。", flush=True)
                last_output = now
        return child.returncode
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        show_lines(final=True)


def compare_chrome(logs, report):
    from playwright.sync_api import Error, sync_playwright
    from fedwatch_open import URL, open_tool, read_current

    trace_dir = Path(tempfile.mkdtemp(prefix="chrome-", dir=logs)).resolve()
    report(f"Chrome network logs: {trace_dir}")
    passed = 0
    with sync_playwright() as pw:
        for headless in (True, False):
            mode = "headless" if headless else "headed"
            netlog = trace_dir / f"{mode}.json"
            started = time.monotonic()
            report(f"[{mode}] Opening {URL}")

            def document_event(request, result):
                if request.resource_type == "document":
                    path = request.url.partition("?")[0].partition("#")[0]
                    try:
                        frame = "main" if request.frame == page.main_frame else "iframe"
                    except Error:
                        frame = "frame pending"
                    report(f"[{mode} +{time.monotonic() - started:.1f}s] {frame} {result} {path}")

            try:
                browser = pw.chromium.launch(
                    channel="chrome", headless=headless, args=[f"--log-net-log={netlog}"]
                )
                try:
                    report(f"[{mode}] Chrome {browser.version}")
                    page = browser.new_page()
                    page.on("request", lambda req: document_event(req, "request"))
                    page.on("response", lambda res: document_event(res.request, f"HTTP {res.status}"))
                    page.on("requestfailed", lambda req: document_event(req, req.failure))
                    open_tool(page)
                    rows = read_current(page, expected=None)
                    first = rows[0]
                    bands = ", ".join(
                        f"{row['lower_bps']}-{row['upper_bps']}={row['probability_pct']}%"
                        for row in rows if row['probability_pct'] is not None
                    )
                    report(f"[{mode}] meeting={first['meeting_date']} "
                           f"as_of_ct={first['source_as_of_ct']} Now: {bands}")
                finally:
                    browser.close()
            except (Error, RuntimeError, ValueError) as exc:
                report(f"[{mode}] FAILED: {exc}")
            else:
                passed += 1
            if not netlog.is_file():
                report(f"[{mode}] Chrome did not write {netlog.name}")
    return 0 if passed == 2 else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--headed", action="store_true", help="Use visible Chrome for the live checks.")
    parser.add_argument("--compare-chrome", action="store_true",
                        help="Compare headless and headed Chrome on the same CME Current page.")
    args = parser.parse_args()
    chrome_flags = [] if args.headed else ["--headless"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    logs = ROOT / "test-results"
    logs.mkdir(exist_ok=True)
    prefix = "compare" if args.compare_chrome else "full"
    log_path = logs / f"{prefix}-{stamp}.log"
    print(f"Log: {log_path}", flush=True)
    with log_path.open("w", encoding="utf-8", errors="backslashreplace") as log:
        def report(message):
            print(message, flush=True)
            print(message, file=log, flush=True)

        if args.compare_chrome:
            return compare_chrome(logs, report)

        def command(stage, name, arguments):
            report(f"\n{name}")
            sys.stdout.flush()
            try:
                log.flush()
                with log_path.open("rb") as mirror:
                    mirror.seek(0, os.SEEK_END)
                    with subprocess.Popen(
                        [sys.executable, "-B", *arguments], cwd=stage, stdin=subprocess.DEVNULL,
                        stdout=log, stderr=subprocess.STDOUT, env=child_environment,
                    ) as child:
                        code = wait_with_progress(child, mirror, name)
                report(f"{name}: exit {code}")
                return code == 0
            except (OSError, subprocess.TimeoutExpired) as exc:
                report(f"{name}: {exc}")
                return False

        def verify(name, callback):
            try:
                callback()
                report(f"{name}: OK")
                return True
            except (OSError, sqlite3.Error, UnicodeError, ValueError, csv.Error) as exc:
                report(f"{name}: {exc}")
                return False

        with tempfile.TemporaryDirectory(prefix="fedwatch-verify-") as tmp:
            stage = Path(tmp)
            child_environment = {
                **os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1",
                "FEDWATCH_DATA_DIR": str(stage / "data"), "FEDWATCH_LOG_DIR": str(stage / "logs"),
            }
            stage_project(stage)
            offline = command(stage, "Offline tests", ["-m", "unittest", "discover", "-v"])
            before = last_run(stage)
            report("Chrome mode: " + ("headed" if args.headed else "headless"))
            live = command(stage, "Live collection", ["fedwatch_open.py", *chrome_flags, "--dataset", "all"])
            persisted = verify("SQLite and Current CSV", lambda: check_live(stage, before, report))
            history = command(stage, "AllMeetings download", ["fedwatch_open.py", *chrome_flags])
            exported = verify("AllMeetings CSV", lambda: check_history(stage, report))
            success = all((offline, live, persisted, history, exported))
            diagnostics = stage / "logs" / "diagnostics"
            if not success and diagnostics.is_dir():
                saved = logs / f"full-{stamp}-diagnostics"
                try:
                    shutil.copytree(diagnostics, saved)
                    report(f"Saved diagnostics: {saved}")
                except OSError as exc:
                    report(f"Could not keep diagnostics: {exc}")
            report("FULL PASS" if success else "FULL TEST FAILED")
            return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
