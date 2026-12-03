"""Offline FedWatch regressions. Run with python -m unittest test_fedwatch_datasets."""

import base64
import contextlib
import csv
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fedwatch_db as db
from fedwatch_dots import parse_dot_plot, parse_sofr
from fedwatch_markets import parse_cvol, parse_probabilities
from fedwatch_rates import parse_rates


def probabilities_page():
    return {"tables": [
        [["Fed Fund Futures"], ["ZQZ6", "ZQF7"], ["95.9263", "95.8225"]],
        [["CME FedWatch Tool - Conditional Meeting Probabilities"],
         ["Meeting Date", "375-400", "400-425"],
         ["2026/12/9", "0.0%", "100%"]],
    ]}


class ParserTests(unittest.TestCase):
    def test_probabilities_are_bound_to_the_selected_view(self):
        page = probabilities_page()
        parsed = parse_probabilities(page, "conditional")
        rows = parsed["meeting_probabilities"]
        self.assertEqual([r["probability_pct"] for r in rows], [0.0, 100.0])
        self.assertEqual(rows[0]["meeting_date"], "2026-12-09")
        self.assertEqual(parsed["fed_funds_quotes"][0]["contract"], "ZQZ6")
        with self.assertRaises(ValueError):
            parse_probabilities(page, "aggregated")

    def test_cvol_blank_and_zero_futures_quotes(self):
        parsed = parse_cvol({"tables": [[
            ["Tsy (Yield) Chart these products"],
            ["Product", "Symbol", "CVOL", "Chg", "Future*", "Chg"],
            ["30 Yr", "USVY", "97.82", "2.37", "105.155", "0.000"],
            ["Treasury", "TVL", "114.00", "1.70", "", ""],
        ]]})
        bond, composite = parsed["cvol_quotes"]
        self.assertEqual(bond["futures_change"], 0)
        self.assertEqual(composite["symbol"], "TVL")
        self.assertIsNone(composite["futures_price"])
        self.assertIsNone(composite["futures_change"])

    def test_dot_plot_gaps_keep_their_periods(self):
        years = ["2026", "2027", "2028", "2029", "Longer run"]
        # Valid 1x1 PNG. The archive should contain the original binary payload.
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aDv8AAAAASUVORK5CYII="
        payload = {
            "tables": [[["Target Rate", *years], ["4.375", "4", "8", "", "", ""],
                        ["4.125", "12", "6", "4", "", "1"]]],
            "vintage_date": None,
            "charts": [{"categories": years, "series": [
                {"name": "Fed Funds Futures", "data": [[0, 4.1], [1, 3.8]]},
                {"name": "Median", "data": [[0, 4.125]]},
            ]}],
            "chart_image": {"mime_type": "image/png", "data_base64": png},
        }
        parsed = parse_dot_plot(payload)
        periods = {row["projection_period"]: row["participant_count"]
                   for row in parsed["dot_points"] if float(row["rate_pct"]) == 4.125}
        self.assertEqual(periods["2028"], 4)
        self.assertNotIn("2029", periods)
        self.assertIn(1, periods.values())
        self.assertTrue(all(r["vintage_date"] is None for r in parsed["dot_points"]))
        self.assertEqual([float(r["rate_pct"]) for r in parsed["dot_market_implied"]], [4.1, 3.8])
        image, = parsed["dot_chart_images"]
        self.assertEqual(image["image_bytes"], base64.b64decode(png))
        payload["chart_image"]["data_base64"] = "not-an-image!"
        with self.assertRaises(ValueError):
            parse_dot_plot(payload)

    def test_ny_fed_dataset_rejects_a_different_reference_rate(self):
        row = {"effectiveDate": "2026-12-01", "type": "SOFR", "percentRate": 4.02,
               "percentPercentile1": 3.93, "percentPercentile25": 4.00,
               "percentPercentile75": 4.07, "percentPercentile99": 4.09,
               "volumeInBillions": 3332, "revisionIndicator": ""}
        parsed, = parse_sofr({"refRates": [row]})
        self.assertEqual(float(parsed["rate_pct"]), 4.02)
        self.assertEqual(float(parsed["volume_billions_usd"]), 3332)
        with self.assertRaises(ValueError):
            parse_sofr({"refRates": [dict(row, type="EFFR")]})

    def test_sofr_watch_contract_and_market_columns(self):
        parsed = parse_rates({"tables": [[
            ["SR3"], ["Symbol", "Contract Month", "Prediction", "Current", "Diff"],
            ["SR3U6", "9月-26", "96.058", "96.0575", "0.05"],
        ]]}, "sofr_watch")
        row, = parsed["watch_futures"]
        self.assertEqual(row["contract"], "SR3U6")
        self.assertEqual(float(row["implied_settlement_price"]), 96.058)
        self.assertEqual(float(row["current_price"]), 96.0575)
        self.assertEqual(float(row["difference"]), 0.05)

    def test_policy_decisions_in_sofr_and_estr_views(self):
        sofr = parse_rates({"tables": [[
            ["MEETING", "09-12月-26"], ["FOMC Decision", "25"], ["Target Range", "400-425"],
        ]], "inputs": {"Spread Between SOFR & FOMC target override:": "0.178"}}, "sofr_watch")
        us, = sofr["watch_meetings"]
        self.assertEqual((us["meeting_date"], us["change_bps"], us["target_lower_bps"],
                          us["target_upper_bps"]), ("2026-12-09", 25, 400, 425))
        self.assertEqual(float(us["spread_displayed"]), 0.178)

        estr = parse_rates({"tables": [[
            ["MEETING DATE", "HIKE ADJUSTMENT", "START OF MAINTENANCE PERIOD", "TARGET RATE"],
            ["2026/12/17", "0", "2026/12/23", "250"],
        ]], "inputs": {"Spread Between ESTR & ECB target:": "0.055"}}, "estr_watch")
        eu, = estr["watch_meetings"]
        self.assertEqual((eu["meeting_date"], eu["effective_date"], eu["change_bps"],
                          eu["target_rate_bps"]), ("2026-12-17", "2026-12-23", 0, 250))
        self.assertEqual(float(eu["spread_displayed"]), 0.055)


class DatasetTransactionTests(unittest.TestCase):
    def test_failed_dataset_does_not_erase_or_contaminate_success(self):
        captured = "2026-12-02T16:00:00+00:00"
        parsed = parse_probabilities(probabilities_page(), "conditional")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "polls.sqlite"
            good = db.start_run(path, dataset="conditional")
            db.finish_dataset(path, good, "conditional", parsed, captured)

            bad = db.start_run(path, dataset="conditional")
            broken = dict(parsed)
            broken["fed_funds_quotes"] = [dict(parsed["fed_funds_quotes"][0], contract=None)]
            with self.assertRaises((ValueError, sqlite3.IntegrityError)):
                db.finish_dataset(path, bad, "conditional", broken, captured)
            db.fail_run(path, bad, "missing contract")

            empty = db.start_run(path, dataset="cvol")
            with self.assertRaises(ValueError):
                db.finish_dataset(path, empty, "cvol", {"cvol_quotes": []}, captured)
            db.fail_run(path, empty, "no CVOL rows")

            conn = sqlite3.connect(path)
            try:
                self.assertEqual(conn.execute(
                    "SELECT run_id, status FROM poll_runs ORDER BY run_id"
                ).fetchall(), [(good, "success"), (bad, "failed"), (empty, "failed")])
                for table in ("meeting_probabilities", "fed_funds_quotes"):
                    self.assertEqual(conn.execute(
                        f"SELECT run_id, COUNT(*) FROM {table} GROUP BY run_id"
                    ).fetchall(), [(good, 2)])
            finally:
                conn.close()


class CurrentSnapshotTests(unittest.TestCase):
    def test_all_fields_and_repeated_source_time(self):
        import fedwatch_open as cli

        info = [
            ["Meeting Date", "Contract", "Expires", "Mid Price", "Prior Volume", "Prior OI"],
            ["9 Dec 2026", "ZQZ6", "31 Dec 2026", "95.9238", "289,447", "395,509"],
        ]
        summary = [["Ease", "No Change", "Hike"], ["0.0%", "0.0%", "100.0%"]]
        source = "2 Dec 2026 09:31:37 CT"
        rows = [
            ["Target Rate (bps)", "Probability(%)"],
            ["Now *", "1 Day 1 Dec 2026", "1 Week 25 Nov 2026", "1 Month 2 Nov 2026"],
            ["375-400 (Current)", "0.0%", "0.0%", "3.0%", "25.6%"],
            ["400-425", "91.5%", "89.6%", "97.0%", "74.4%"],
            ["425-450", "8.5%", "10.4%", "0.0%", "0.0%"],
            ["* Data as of " + source],
        ]
        captures = ["2026-12-02T16:00:00+00:00", "2026-12-02T17:00:00+00:00"]
        expected = {
            "meeting_date": "2026-12-09", "lower_bps": 400, "upper_bps": 425,
            "probability_pct": 91.5, "source_as_of_ct": source, "captured_at_utc": captures[0],
            "contract": "ZQZ6", "expires": "2026-12-31", "mid_price": 95.9238,
            "prior_volume": 289447, "prior_oi": 395509, "current_lower_bps": 375,
            "current_upper_bps": 400, "ease_pct": 0.0, "no_change_pct": 0.0,
            "hike_pct": 100.0, "one_day_date": "2026-12-01", "one_day_pct": 89.6,
            "one_week_date": "2026-11-25", "one_week_pct": 97.0,
            "one_month_date": "2026-11-02", "one_month_pct": 74.4,
        }
        self.assertEqual(len(db.FIELDS), 22)
        self.assertEqual(set(db.FIELDS), set(expected))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "current.sqlite"
            csv_path = root / "FedWatch_Current.csv"
            with patch.object(cli, "DATABASE", path), patch.object(cli, "CURRENT_CSV", csv_path):
                for stamp in captures:
                    records = cli.current_records(info, rows, summary, "", None, stamp)
                    run_id = db.start_run(path, dataset="current")
                    with contextlib.redirect_stdout(io.StringIO()):
                        cli.record_current_poll(run_id, records)

            with contextlib.closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute(
                    "SELECT r.status, COUNT(s.run_id) FROM poll_runs r "
                    "LEFT JOIN rate_snapshots s USING (run_id) WHERE r.dataset='current' "
                    "GROUP BY r.run_id ORDER BY r.run_id"
                ).fetchall(), [("success", 3), ("success", 3)])
                conn.row_factory = sqlite3.Row
                observations = conn.execute(
                    f"SELECT {', '.join(db.FIELDS)} FROM rate_snapshots "
                    "WHERE lower_bps=400 ORDER BY run_id"
                ).fetchall()
                self.assertEqual([dict(row) for row in observations], [
                    dict(expected, captured_at_utc=stamp) for stamp in captures
                ])
            with csv_path.open(encoding="utf-8", newline="") as exported:
                self.assertEqual(
                    [row["captured_at_utc"] for row in csv.DictReader(exported) if row["lower_bps"] == "400"],
                    captures,
                )


class RecordedPageTests(unittest.TestCase):
    def test_seven_recorded_sources_parse_and_commit(self):
        fixture = Path(__file__).parent / "tests" / "fedwatch_live_tables_20261202.json"
        captures = json.loads(fixture.read_text(encoding="utf-8-sig"))
        expected_rows = {
            "conditional": {"meeting_probabilities": 64, "fed_funds_quotes": 13},
            "aggregated": {"meeting_probabilities": 32, "fed_funds_quotes": 13},
            "sofr_watch": {"watch_meetings": 8, "watch_futures": 21},
            "estr_watch": {"watch_meetings": 7, "watch_futures": 7},
            "cvol": {"cvol_quotes": 38},
            "dot_plot": {},
            "sofr_daily": {"sofr_daily": 5},
        }
        self.assertEqual(set(captures), set(expected_rows))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "replay.sqlite"
            runs = {}
            for dataset, counts in expected_rows.items():
                with self.subTest(dataset=dataset):
                    capture = captures[dataset]
                    payload = capture.get("payload", capture)
                    if dataset in ("conditional", "aggregated"):
                        parsed = parse_probabilities(payload, dataset)
                    elif dataset in ("sofr_watch", "estr_watch"):
                        parsed = parse_rates(payload, dataset)
                    elif dataset == "cvol":
                        parsed = parse_cvol(payload)
                    elif dataset == "dot_plot":
                        parsed = parse_dot_plot(payload)
                    else:
                        parsed = {"sofr_daily": parse_sofr(payload)}
                    for table, count in counts.items():
                        self.assertEqual(len(parsed[table]), count, table)
                    run_id = db.start_run(path, dataset=dataset)
                    db.finish_dataset(path, run_id, dataset, parsed, capture["captured_at_utc"],
                                      capture.get("source_as_of"))
                    runs[dataset] = run_id
                    with contextlib.closing(sqlite3.connect(path)) as conn:
                        for table, observations in parsed.items():
                            stored, = conn.execute(
                                f"SELECT COUNT(*) FROM {table} WHERE run_id=?", (run_id,)
                            ).fetchone()
                            self.assertEqual(stored, len(observations), table)

            with contextlib.closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM poll_runs WHERE status='success'"
                ).fetchone(), (7,))
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM meeting_probabilities WHERE run_id=? AND probability_pct IS NULL",
                    (runs["conditional"],),
                ).fetchone(), (2,))
                for dataset, spread in (("sofr_watch", 0.178), ("estr_watch", 0.055)):
                    self.assertEqual(conn.execute(
                        "SELECT DISTINCT spread_displayed FROM watch_meetings WHERE run_id=?",
                        (runs[dataset],),
                    ).fetchall(), [(spread,)])
                self.assertEqual(conn.execute(
                    "SELECT COUNT(DISTINCT category) FROM cvol_quotes"
                ).fetchone(), (7,))
                self.assertEqual(conn.execute(
                    "SELECT cvol, futures_price FROM cvol_quotes WHERE symbol='GCVL'"
                ).fetchone(), (26.67, 3676.1))
                self.assertEqual(conn.execute(
                    "SELECT futures_price FROM cvol_quotes WHERE symbol='TVL'"
                ).fetchone(), (None,))
                dots = dict(conn.execute(
                    "SELECT projection_period, SUM(participant_count) FROM dot_points GROUP BY projection_period"
                ))
                self.assertEqual(dots, {
                    "2026": 18, "2027": 18, "2028": 17, "2029": 17, "Longer run": 18,
                })
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM dot_points").fetchone(), (26,))
                self.assertEqual(conn.execute(
                    "SELECT effective_date, rate_pct FROM sofr_daily ORDER BY effective_date DESC LIMIT 1"
                ).fetchone(), ("2026-12-01", 4.02))


@unittest.skipUnless(importlib.util.find_spec("playwright"), "CLI requires project Playwright package")
class CliTests(unittest.TestCase):
    def test_raw_downloads_keep_both_files_on_the_same_day(self):
        import fedwatch_open as cli
        from verify_fedwatch import check_history

        header = b",History for 9 Dec 2026 Fed meeting\nDate,(400-425)\n"
        first = header + b"2026/12/2,0.90\n"
        second = header + b"2026/12/2,0.91\n"
        frame = MagicMock()
        frame.evaluate.side_effect = [(200, base64.b64encode(body).decode()) for body in (first, second)]
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            data = stage / "data"
            with (
                patch.object(db, "DATA_DIR", data),
                patch.object(cli, "find_in_tool", return_value=(frame, MagicMock())),
                patch.object(cli, "datetime") as clock,
            ):
                clock.now.return_value = datetime(2026, 12, 3, tzinfo=timezone.utc)
                cli.save_history(MagicMock())
                check_history(stage, lambda _: None)
                cli.save_history(MagicMock())

            self.assertEqual((data / "raw" / "FedWatch_AllMeetings_2026-12-03.csv").read_bytes(), first)
            self.assertEqual((data / "raw" / "FedWatch_AllMeetings_2026-12-03-1.csv").read_bytes(), second)

    def test_unavailable_cme_entry_skips_second_browser_attempt_and_runs_daily(self):
        import fedwatch_open as cli
        from types import SimpleNamespace
        from unittest.mock import patch

        datasets = ["current", "conditional", "sofr_daily"]
        args = SimpleNamespace(headless=True, expect_meeting=None)
        with (
            patch.object(db, "import_history"),
            patch.object(cli, "sync_playwright"),
            patch.object(cli, "cme_page", side_effect=cli.CmeEntryUnavailable("unavailable")) as entry,
            patch.object(cli.views, "read_daily") as daily,
            patch.object(cli, "run_dataset", side_effect=lambda dataset, read: read()) as run,
        ):
            self.assertEqual(cli.collect_datasets(datasets, args), 1)

        entry.assert_called_once()
        daily.assert_called_once()
        self.assertEqual([call.args[0] for call in run.call_args_list], datasets)

    def test_batch_recovers_after_first_navigation_without_entering_another_driver(self):
        import fedwatch_open as cli

        manager, driver = MagicMock(), MagicMock()
        manager.__enter__.return_value = driver
        first, second = MagicMock(), MagicMock()

        def launch(**options):
            if driver.chromium.launch.call_count == 1:
                return first
            first.close.assert_called_once_with()
            return second

        driver.chromium.launch.side_effect = launch
        args = SimpleNamespace(dataset="all", current_only=False, headless=True, expect_meeting=None)
        stamp = "2026-12-02T16:00:00Z"
        completed = []
        navigation_failure = cli.Error("net::ERR_TIMED_OUT")
        failures = {}

        def run_dataset(name, read):
            try:
                result = read()
            except Exception as exc:
                failures[name] = exc
                raise
            completed.append(name)
            return result

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(cli, "DATABASE", Path(temp) / "batch.sqlite"),
            patch.object(cli, "sync_playwright", return_value=manager) as start_driver,
            patch.object(cli, "open_tool", side_effect=[navigation_failure, None]),
            patch.object(cli, "save_failure"),
            patch.object(cli, "run_dataset", side_effect=run_dataset) as runs,
            patch.object(cli.views, "read_view", return_value={"captured_at_utc": stamp}) as views,
            patch.object(cli.views, "parse_view", return_value={}),
            patch.object(cli.views, "read_daily", return_value=({}, stamp, None)) as daily,
        ):
            with self.assertLogs(level="ERROR") as logged:
                status = cli.collect_datasets(["conditional", "aggregated", "sofr_daily"], args)

        self.assertEqual(status, 1)  # First dataset failed, later datasets were still attempted.
        self.assertEqual(set(failures), {"conditional"})
        self.assertIs(failures["conditional"], navigation_failure)
        self.assertTrue(any("ERR_TIMED_OUT" in line for line in logged.output), logged.output)
        self.assertEqual([c.args[0] for c in runs.call_args_list], ["conditional", "aggregated", "sofr_daily"])
        self.assertEqual(completed, ["aggregated", "sofr_daily"])
        start_driver.assert_called_once_with()
        manager.__enter__.assert_called_once()
        manager.__exit__.assert_called_once()
        self.assertEqual(driver.chromium.launch.call_count, 2)
        first.close.assert_called_once_with()
        second.close.assert_called_once_with()
        self.assertEqual(views.call_args.args[1], "aggregated")
        daily.assert_called_once_with()

    def test_headless_http2_retry_closes_first_browser_before_relaunch(self):
        import fedwatch_open as cli

        for headless in (True, False):
            with self.subTest(headless=headless):
                pw = MagicMock()
                first, second = MagicMock(), MagicMock()
                launches = []

                def launch(**options):
                    if launches:
                        first.close.assert_called_once_with()
                    launches.append(options)
                    return first if len(launches) == 1 else second

                pw.chromium.launch.side_effect = launch
                failure = cli.CmeHttp2NavigationError("net::ERR_HTTP2_PROTOCOL_ERROR")
                with (
                    patch.object(cli, "open_tool", side_effect=[failure, None]) as opened,
                    patch.object(cli, "save_failure"),
                ):
                    if headless:
                        with cli.cme_page(pw, True, locale="en-US"):
                            second.close.assert_not_called()
                        self.assertEqual(len(launches), 2)
                        self.assertIn("--disable-http2", launches[1].get("args") or [])
                        self.assertEqual(opened.call_count, 2)
                        second.close.assert_called_once_with()
                    else:
                        with self.assertRaises(cli.CmeHttp2NavigationError):
                            with cli.cme_page(pw, False, locale="en-US"):
                                self.fail("failed navigation yielded a page")
                        self.assertEqual(len(launches), 1)
                        opened.assert_called_once()
                    self.assertNotIn("--disable-http2", launches[0].get("args") or [])
                    first.close.assert_called_once_with()

    def test_homepage_goto_classifies_only_http2_errors_for_retry(self):
        import fedwatch_open as cli

        page = MagicMock()
        page.goto.side_effect = cli.Error("Page.goto: net::ERR_HTTP2_PROTOCOL_ERROR at " + cli.URL)
        with self.assertRaises(cli.CmeHttp2NavigationError):
            cli.open_tool(page)
        timeout = cli.Error("Page.goto: net::ERR_TIMED_OUT at " + cli.URL)
        page.goto.side_effect = timeout
        with self.assertRaises(cli.Error) as raised:
            cli.open_tool(page)
        self.assertIs(raised.exception, timeout)

    def test_help_includes_old_and_new_modes(self):
        import fedwatch_open as cli

        output = io.StringIO()
        with patch.object(sys, "argv", ["fedwatch_open.py", "--help"]), contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as stopped:
                cli.main()
        self.assertEqual(stopped.exception.code, 0)
        for option in ("--current-only", "--dataset", "conditional", "aggregated",
                       "sofr_watch", "cvol", "dot_plot", "estr_watch", "sofr_daily", "all"):
            self.assertIn(option, output.getvalue())

    def test_attempt_is_recorded_before_reader_starts(self):
        import fedwatch_open as cli

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "polls.sqlite"

            def read():
                with contextlib.closing(sqlite3.connect(path)) as conn:
                    self.assertEqual(conn.execute(
                        "SELECT dataset, status FROM poll_runs"
                    ).fetchall(), [("conditional", "running")])
                return parse_probabilities(probabilities_page(), "conditional"), "2026-12-02T16:00:00Z", None

            with patch.object(cli, "DATABASE", path):
                cli.run_dataset("conditional", read)
            with contextlib.closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute(
                    "SELECT dataset, status FROM poll_runs"
                ).fetchall(), [("conditional", "success")])


if __name__ == "__main__":
    unittest.main()
