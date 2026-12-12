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
from unittest.mock import MagicMock, call, patch
from urllib.error import URLError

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
class DatasetRetryTests(unittest.TestCase):
    def setUp(self):
        import fedwatch_open as cli

        self.cli = cli
        self.args = SimpleNamespace(headless=False, login=True, expect_meeting=None)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(cli, "DATABASE", folder / "polls.sqlite"))
        self.enterContext(patch.object(cli, "CURRENT_CSV", folder / "current.csv"))
        self.sleep = self.enterContext(patch.object(cli.time, "sleep"))
        self.driver = self.enterContext(patch.object(cli, "sync_playwright"))
        self.page = MagicMock(url=cli.URL)
        self.page.goto.return_value = SimpleNamespace(ok=True, status=200)
        self.page.locator.return_value.filter.return_value.first.count.return_value = 1
        self.enterContext(patch.object(cli, "cme_page", return_value=contextlib.nullcontext(self.page)))
        self.enterContext(patch.object(cli, "dismiss_notices"))
        self.signed_in = self.enterContext(patch.object(cli.auth, "account_status", return_value=True))
        self.failure = self.enterContext(patch.object(cli, "save_failure"))
        self.logs = self.enterContext(self.assertLogs(level="INFO"))
        fixture = Path(__file__).parent / "tests" / "fedwatch_live_tables_20261202.json"
        self.data = json.loads(fixture.read_text(encoding="utf-8-sig"))
        self.view = self.enterContext(patch.object(cli.views, "read_view"))
        self.daily = self.enterContext(patch.object(cli.views, "fetch_sofr",
                                                   return_value=parse_sofr(self.data["sofr_daily"])))

    def query(self, sql):
        with contextlib.closing(sqlite3.connect(self.cli.DATABASE)) as conn:
            return conn.execute(sql).fetchall()

    def test_all_eight_retry_without_duplicate_runs_or_writes(self):
        cli = self.cli
        current = [dict(meeting_date="2026-12-09", lower_bps=375, upper_bps=400,
                        probability_pct="100", source_as_of_ct="2 Dec 2026 09:31:37 CT",
                        captured_at_utc="2026-12-02T16:00:00Z")]
        outcomes = []
        for dataset in cli.views.VIEWS:
            outcomes.append(cli.PlaywrightTimeout("Locator.wait_for: Timeout 45000ms exceeded."))
            if dataset == "estr_watch":
                outcomes.append(cli.PlaywrightTimeout("still waiting"))
            outcomes.append(self.data[dataset])
        self.view.side_effect = outcomes
        self.daily.side_effect = [URLError(TimeoutError("connect")), self.daily.return_value]
        with (patch.object(cli, "read_current", side_effect=[TimeoutError("table"), current]) as read,
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(cli.collect_datasets(cli.views.DATASETS, self.args), 0)

        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.daily.call_count, 2)
        self.assertEqual(self.sleep.call_args_list, [call(5)] * 7 + [call(15), call(5)])
        self.assertEqual(self.page.goto.call_count, 8)
        self.assertEqual(self.signed_in.call_count, 8)
        self.page.context.on.assert_not_called()
        self.failure.assert_not_called()
        self.assertTrue(any("estr_watch 第 3/3 次读取成功" in line for line in self.logs.output))
        self.assertEqual(self.query("SELECT dataset,status FROM poll_runs ORDER BY run_id"),
                         [(name, "success") for name in cli.views.DATASETS])
        self.assertEqual(self.query("SELECT COUNT(*) FROM rate_snapshots"), [(1,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM watch_meetings JOIN poll_runs USING(run_id) "
                                    "WHERE dataset='estr_watch'"), [(7,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM sofr_daily"), [(5,)])
        self.assertEqual(len(cli.CURRENT_CSV.read_text(encoding="utf-8").splitlines()), 2)

    def test_exhaustion_records_one_failure_then_continues(self):
        cli = self.cli
        errors = [cli.PlaywrightTimeout(f"timeout {i}") for i in range(1, 4)]
        self.view.side_effect = [self.data["conditional"], *errors, self.data["cvol"]]
        datasets = ("conditional", "estr_watch", "cvol", "sofr_daily")
        self.assertEqual(cli.collect_datasets(datasets, self.args), 1)
        self.assertEqual([c.args[1] for c in self.view.call_args_list],
                         ["conditional", "estr_watch", "estr_watch", "estr_watch", "cvol"])
        self.assertEqual(self.sleep.call_args_list, [call(5), call(15)])
        self.failure.assert_called_once_with(self.page, "estr_watch", errors[-1])
        self.assertEqual(self.query("SELECT dataset,status,error FROM poll_runs ORDER BY run_id"), [
            ("conditional", "success", None), ("estr_watch", "failed", "timeout 3"),
            ("cvol", "success", None), ("sofr_daily", "success", None)])

    def test_reopening_the_page_uses_the_same_retry_budget(self):
        self.view.side_effect = [self.cli.PlaywrightTimeout("view"), self.data["estr_watch"]]
        self.page.goto.side_effect = [self.cli.PlaywrightTimeout("navigation"), self.page.goto.return_value]
        self.assertEqual(self.cli.collect_datasets(("estr_watch",), self.args), 0)
        self.assertEqual(self.sleep.call_args_list, [call(5), call(15)])
        self.assertEqual(self.page.goto.call_count, 2)
        self.assertEqual(self.view.call_count, 2)
        self.failure.assert_not_called()
        self.assertEqual(self.query("SELECT status FROM poll_runs"), [("success",)])

    def test_daily_timeouts_do_not_open_a_browser(self):
        self.daily.side_effect = TimeoutError("read timed out")
        self.assertEqual(self.cli.collect_datasets(("sofr_daily",), self.args), 1)
        self.assertEqual(self.daily.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [call(5), call(15)])
        self.driver.assert_not_called()
        self.failure.assert_not_called()
        self.assertEqual(self.query("SELECT status FROM poll_runs"), [("failed",)])

    def test_no_retries_for_invalid_data_write_failure_or_other_network_error(self):
        self.view.side_effect = [self.data["aggregated"], self.data["cvol"]]
        self.daily.side_effect = URLError("connection refused")
        with patch.object(db, "finish_dataset", side_effect=TimeoutError("write")) as write:
            self.assertEqual(self.cli.collect_datasets(("conditional", "cvol", "sofr_daily"), self.args), 1)
        self.sleep.assert_not_called()
        self.page.goto.assert_not_called()
        write.assert_called_once()
        self.assertEqual(write.call_args.args[2], "cvol")
        self.assertEqual(self.query("SELECT status FROM poll_runs"), [("failed",)] * 3)

    def test_lost_session_on_retry_does_not_resubmit_credentials(self):
        self.view.side_effect = self.cli.PlaywrightTimeout("missing view")
        self.signed_in.return_value = False
        with patch.object(self.cli.auth, "authenticate") as login:
            self.assertEqual(self.cli.collect_datasets(("cvol", "estr_watch", "sofr_daily"), self.args), 1)
        login.assert_not_called()
        self.view.assert_called_once()
        self.sleep.assert_called_once_with(5)
        self.assertEqual(self.query("SELECT status FROM poll_runs ORDER BY run_id"),
                         [("failed",), ("failed",), ("success",)])


@unittest.skipUnless(importlib.util.find_spec("playwright"), "CLI requires project Playwright package")
class CliTests(unittest.TestCase):
    def test_dot_plot_fetch_timeout_reaches_the_dataset_retry_handler(self):
        from fedwatch_views import read_view

        page, frame = MagicMock(), MagicMock()
        frame.locator.return_value.evaluate_all.return_value = {"src": "chart.png"}
        frame.evaluate.return_value = None  # AbortSignal.timeout fired in the frame.
        with patch("fedwatch_views.open_view"), self.assertRaisesRegex(TimeoutError, "点阵图"):
            read_view(page, "dot_plot", lambda *args: (frame, None), MagicMock())

    def test_view_retries_a_missed_click_only_while_the_old_view_is_visible(self):
        from fedwatch_views import open_view
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        for posted, visible, retry in [(False, False, True), (False, True, False), (True, False, False)]:
            with self.subTest(posted=posted, visible=visible):
                page, frame = MagicMock(), MagicMock()
                frame.url = "https://example.invalid/view"
                link = frame.get_by_role.return_value
                target = frame.get_by_text.return_value.filter.return_value.first
                target.is_visible.return_value = visible
                if not posted:
                    page.expect_request.return_value.__exit__.side_effect = PlaywrightTimeout("no postback")
                open_view(page, frame, "CVOL", "CVOL Data delayed", MagicMock())
                if retry:
                    link.press.assert_called_once_with("Enter", timeout=unittest.mock.ANY)
                else:
                    link.press.assert_not_called()
                target.wait_for.assert_called_once_with(state="visible", timeout=unittest.mock.ANY)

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
            patch.object(cli, "open_tool", side_effect=[navigation_failure, second.new_context.return_value.new_page.return_value]),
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


@unittest.skipUnless(importlib.util.find_spec("playwright"), "CME login uses Playwright")
class AccountTests(unittest.TestCase):
    def test_two_runs_restore_verified_state_without_logging_in_again(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        state = {"cookies": [], "origins": []}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(auth, "auth_directory", return_value=Path(tmp)),
            patch.object(auth, "account_status", return_value=True),
            patch.object(auth, "credentials", side_effect=AssertionError("unexpected login")),
            patch.object(cli, "open_tool", side_effect=lambda page, **kw: auth.authenticate(
                page, cli.URL, kw["state_path"], MagicMock(), False)),
        ):
            for expected in (None, state):
                driver = MagicMock()
                new_context = driver.chromium.launch.return_value.new_context
                page = new_context.return_value.new_page.return_value
                page.context = new_context.return_value
                page.url = cli.URL
                page.context.storage_state.return_value = state
                with cli.cme_page(driver, True, login=True) as ready_page:
                    self.assertIs(ready_page, page)
                self.assertEqual(new_context.call_args.kwargs["storage_state"], expected)
                page.context.storage_state.assert_called_once_with(indexed_db=True)

    def test_login_submits_once_and_saves_only_after_verified_return(self):
        import fedwatch_auth as auth
        from fedwatch_open import URL

        for outcome in ("success", "challenge", "still_guest", "other_host"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                page, tab = MagicMock(), MagicMock()
                path = Path(tmp) / "session.json"
                path.write_text("previous state", encoding="utf-8")
                page.url = URL
                page.context.pages = [tab]
                tab.context = page.context
                page.context.new_page.return_value.url = URL
                tab.url = "https://login.cmegroup.com/sso/accountstatus/showAuth.action"
                tab.get_by_text.return_value.first.is_visible.return_value = False
                if outcome == "other_host":
                    tab.url = "https://login.cmegroup.com.example.invalid/"
                form = MagicMock()
                profile = MagicMock()
                profile.is_visible.return_value = False
                tab.get_by_role.side_effect = lambda role, **kw: profile if role == "link" else form
                if outcome in ("success", "still_guest"):
                    form.click.side_effect = lambda **kw: setattr(tab, "url", URL)
                page.context.storage_state.return_value = {"cookies": [], "origins": []}
                control = MagicMock()
                control.is_visible.return_value = False
                with (
                    patch.object(auth, "account_status", side_effect=[False, outcome == "success", False]),
                    patch.object(auth, "credentials", return_value=("sample-user", "sample-password")),
                    patch.object(auth, "action", return_value=control),
                    patch.object(auth.time, "monotonic", side_effect=[0, 1, 2, 3, 241]),
                ):
                    if outcome == "success":
                        auth.authenticate(page, URL, path, MagicMock(), False)
                        self.assertEqual(auth.read_state(path), {"cookies": [], "origins": []})
                    else:
                        with self.assertRaises(auth.CmeLoginError):
                            auth.authenticate(page, URL, path, MagicMock(), False)
                        self.assertEqual(path.read_text(encoding="utf-8"), "previous state")
                        if outcome == "still_guest":
                            self.assertTrue(path.with_suffix(".pending").is_file())
                            tab.goto.assert_called_once_with(URL, wait_until="domcontentloaded", timeout=90_000)
                self.assertEqual(form.click.call_count, int(outcome != "other_host"))
                self.assertEqual(tab.locator.return_value.fill.call_count,
                                 0 if outcome == "other_host" else 2)

    def test_sso_return_without_account_controls_reopens_fedwatch_before_reading_widget(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        for landing in ("original_tab", "popup", "background_tab"):
            with self.subTest(landing=landing), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "session.json"
                checkpoint = path.with_suffix(".pending")
                page, context, target = MagicMock(), MagicMock(), MagicMock()
                tab = page if landing == "original_tab" else MagicMock()
                page.context = target.context = tab.context = context
                context.pages = [page]
                page.url = cli.URL
                tab.get_by_text.return_value.first.is_visible.return_value = False
                portal = "https://www.cmegroup.com/landing"
                state = {"cookies": [], "origins": [{"origin": portal, "localStorage": []}]}
                context.storage_state.return_value = state
                context.new_page.return_value = target
                context.wait_for_event.side_effect = auth.PlaywrightTimeout("only one website return")
                handlers = {}
                context.on.side_effect = lambda event, callback: handlers.update({event: callback})

                def land(**kwargs):
                    # The site redirects from the login host to a public-looking
                    # dashboard; the new website document has no account controls.
                    if tab is not page:
                        context.pages.append(tab)
                    if landing == "background_tab":
                        newest = MagicMock()
                        newest.url = "about:blank"
                        newest.wait_for_timeout.side_effect = AssertionError("waiting on an unrelated tab")
                        context.pages.append(newest)
                    for url, method, status in [(auth.OFFICIAL_LOGIN, "GET", 200),
                                                (portal, "POST", 302), (portal, "GET", 200)]:
                        request = SimpleNamespace(resource_type="document", method=method,
                                                  frame=SimpleNamespace(parent_frame=None, page=tab))
                        handlers["response"](SimpleNamespace(url=url, request=request, status=status))
                    tab.url = portal

                header_login = MagicMock()
                header_login.click.side_effect = land

                def open_target(url, **kwargs):
                    self.assertEqual(auth.read_state(checkpoint), state)
                    self.assertFalse(path.exists())
                    self.assertEqual(url, cli.URL)
                    # The account tab is still open. Its error must not invalidate
                    # a healthy response from the separate FedWatch tab.
                    req = SimpleNamespace(resource_type="document", method="GET",
                                          frame=SimpleNamespace(parent_frame=None, page=tab))
                    handlers["response"](SimpleNamespace(url=portal, request=req, status=502))
                    target.url = url
                    return SimpleNamespace(ok=True)

                target.goto.side_effect = open_target
                target.locator.return_value.filter.return_value.first.count.return_value = 1
                with (patch.object(auth, "credentials", return_value=("sample", "sample")),
                      patch.object(auth, "account_status", side_effect=[False, True]) as account,
                      patch.object(auth, "action", return_value=header_login),
                      patch.object(cli, "dismiss_notices")):
                    self.assertIs(cli.open_tool(page, state_path=path), target)
                self.assertEqual([c.args[0] for c in account.call_args_list], [page, target])
                target.bring_to_front.assert_called_once()
                target.locator.return_value.filter.return_value.first.scroll_into_view_if_needed.assert_called_once()
                self.assertEqual(auth.read_state(path), state)
                self.assertFalse(checkpoint.exists())

    def test_sso_popup_closing_during_a_page_check_preserves_the_opener(self):
        import fedwatch_auth as auth
        from fedwatch_open import URL

        page, popup = MagicMock(), MagicMock()
        page.url, popup.url = URL, auth.OFFICIAL_LOGIN
        page.context.pages = [page, popup]
        popup.is_closed.return_value = True

        def close_popup():
            page.context.pages = [page]
            raise auth.Error("Target page has been closed")

        check = popup.get_by_text.return_value.first.is_visible
        check.side_effect = close_popup
        auth.wait_for_login(page, None, False, auth.LoginNavigation(), MagicMock())
        check.assert_called_once()
        page.goto.assert_not_called()

    def test_already_open_sso_form_can_return_to_a_landing_without_a_header(self):
        import fedwatch_auth as auth

        page, profile, submit = MagicMock(), MagicMock(), MagicMock()
        page.context.pages = [page]
        page.url = auth.OFFICIAL_LOGIN
        page.get_by_text.return_value.first.is_visible.return_value = False
        profile.is_visible.return_value = False
        page.get_by_role.side_effect = lambda role, **kw: profile if role == "link" else submit
        navigation = auth.LoginNavigation()

        def land(**kwargs):
            page.url = "https://www.cmegroup.com/account"
            request = SimpleNamespace(resource_type="document", method="GET", frame=page.main_frame)
            page.main_frame.parent_frame = None
            navigation.response(SimpleNamespace(url=page.url, request=request, status=200))

        submit.click.side_effect = land
        dismiss = MagicMock(side_effect=AssertionError("reading the account landing page"))
        auth.wait_for_login(page, ("sample", "sample"), False, navigation, dismiss)
        submit.click.assert_called_once()
        self.assertTrue(navigation.website_returned)

    def test_reopened_fedwatch_waits_for_an_automatic_sso_callback(self):
        import fedwatch_auth as auth
        from fedwatch_open import URL

        with tempfile.TemporaryDirectory() as tmp:
            pending = Path(tmp) / "session.pending"
            landing, target = MagicMock(), MagicMock()
            landing.context.new_page.return_value = target
            landing.context.storage_state.return_value = {"cookies": [], "origins": []}
            target.url = auth.OFFICIAL_LOGIN

            def complete(matches, **kwargs):
                self.assertTrue(pending.is_file())
                self.assertFalse(matches(target.url))
                self.assertFalse(matches(URL.replace("www.cmegroup.com", "other.example")))
                target.url = URL + ".html"
                self.assertTrue(matches(target.url))

            target.wait_for_url.side_effect = complete
            with patch.object(auth, "account_status", return_value=True) as account:
                self.assertIs(auth.reopen_fedwatch(landing, URL, MagicMock(),
                                                   auth.LoginNavigation(), pending), target)
            target.wait_for_url.assert_called_once()
            self.assertIs(account.call_args.args[0], target)

            target.url = auth.OFFICIAL_LOGIN
            target.wait_for_url.side_effect = auth.PlaywrightTimeout("callback timed out")
            with (patch.object(auth, "account_status") as account,
                  self.assertRaisesRegex(auth.CmeLoginError, "仍停留在 CME 跳转页")):
                auth.reopen_fedwatch(landing, URL, MagicMock(), auth.LoginNavigation(), pending)
            account.assert_not_called()
            self.assertTrue(pending.is_file())

    def test_second_sso_return_and_guest_new_tab_use_the_tab_that_finished_login(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.json"
            pending = path.with_suffix(".pending")
            opener, landing, target, context = (MagicMock() for _ in range(4))
            opener.context = landing.context = target.context = context
            opener.url = target.url = cli.URL
            landing.url = "https://www.cmegroup.com/account"
            context.pages = [opener, landing]
            context.new_page.return_value = target
            early = {"cookies": [], "origins": []}
            settled = {"cookies": [], "origins": [{"origin": "https://www.cmegroup.com", "localStorage": []}]}
            context.storage_state.return_value = early
            handlers = {}
            context.on.side_effect = lambda event, callback: handlers.update({event: callback})

            def document(tab, url, method, status):
                request = SimpleNamespace(method=method, resource_type="document",
                                          frame=SimpleNamespace(parent_frame=None, page=tab))
                response = SimpleNamespace(request=request, url=url, status=status)
                handlers["response"](response)
                return response

            def login(**kwargs):
                document(landing, auth.OFFICIAL_LOGIN, "GET", 200)
                document(landing, landing.url, "POST", 302)
                document(landing, landing.url, "GET", 200)

            def next_return(event, *, predicate, timeout):
                self.assertEqual(event, "response")
                self.assertEqual(auth.read_state(pending), early)
                context.new_page.assert_not_called()
                self.assertFalse(predicate(document(landing, landing.url, "GET", 200)))
                self.assertFalse(predicate(document(landing, auth.OFFICIAL_LOGIN, "GET", 200)))
                self.assertFalse(predicate(document(landing, landing.url, "POST", 302)))
                context.storage_state.return_value = settled
                self.assertTrue(predicate(document(landing, landing.url, "GET", 200)))

            context.wait_for_event.side_effect = next_return
            header_login = MagicMock()
            header_login.click.side_effect = login
            landing.goto.side_effect = lambda url, **kw: setattr(landing, "url", url)
            with (patch.object(auth, "action", return_value=header_login),
                  patch.object(auth, "credentials", return_value=("sample", "sample")),
                  patch.object(auth, "account_status", side_effect=[False, False, True]) as account):
                self.assertIs(auth.authenticate(opener, cli.URL, path, MagicMock(), False), landing)
            self.assertEqual([c.args[0] for c in account.call_args_list], [opener, target, landing])
            header_login.click.assert_called_once()
            context.wait_for_event.assert_called_once()
            landing.goto.assert_called_once_with(cli.URL, wait_until="domcontentloaded", timeout=90_000)
            self.assertEqual(auth.read_state(path), settled)
            self.assertFalse(pending.exists())

    def test_visible_guest_link_does_not_hide_logout_in_account_menu(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        page, login, logout, menu = (MagicMock() for _ in range(4))
        page.url = cli.URL
        header = page.get_by_role("banner").first
        header.get_by_role.return_value = menu
        login.is_visible.return_value = menu.is_visible.return_value = True
        login.wait_for.side_effect = auth.PlaywrightTimeout("guest link stays visible")
        menu.get_attribute.return_value = "false"
        logout.is_visible.return_value = False
        menu.click.side_effect = lambda **kw: setattr(logout.is_visible, "return_value", not logout.is_visible())

        def check_logout(**kwargs):
            self.assertTrue(logout.is_visible())

        logout.wait_for.side_effect = check_logout
        with patch.object(auth, "action", side_effect=lambda container, label: login if label is auth.LOGIN_LABEL else logout):
            self.assertTrue(auth.account_status(page, MagicMock(), wait_for_session=True))
        self.assertEqual(menu.click.call_count, 2)
        menu.click.reset_mock(side_effect=True)
        logout.wait_for.side_effect = auth.PlaywrightTimeout("guest menu has no sign-out action")
        with patch.object(auth, "action", side_effect=lambda container, label: login if label is auth.LOGIN_LABEL else logout):
            self.assertFalse(auth.account_status(page, MagicMock(), wait_for_session=True))
        self.assertEqual(menu.click.call_count, 2)

    def test_menu_close_timeout_preserves_observed_login_state(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        page, login, logout, menu = (MagicMock() for _ in range(4))
        page.url = cli.URL
        page.get_by_role("banner").first.get_by_role.return_value = menu
        login.is_visible.return_value = menu.is_visible.return_value = True
        logout.is_visible.return_value = False
        menu.get_attribute.return_value = "false"

        for signed_in in (False, True):
            with self.subTest(signed_in=signed_in):
                menu.click.side_effect = [None, auth.PlaywrightTimeout("close blocked")]
                logout.wait_for.side_effect = None if signed_in else auth.PlaywrightTimeout("no logout")
                with patch.object(auth, "action", side_effect=[login, logout]):
                    observed = auth.account_status(page, MagicMock(), wait_for_session=signed_in)
                self.assertEqual(observed, signed_in)

    def test_interrupted_return_resumes_checkpoint_without_another_form_submission(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        previous = {"cookies": [], "origins": []}
        latest = {"cookies": [], "origins": [{"origin": "https://www.cmegroup.com", "localStorage": []}]}
        for restored_page in ("pending_only", "guest", "redirect_to_sso"):
            with self.subTest(restored_page=restored_page), tempfile.TemporaryDirectory() as temp:
                has_previous = restored_page != "pending_only"
                path = Path(temp) / "session.json"
                pending = path.with_suffix(".pending")
                if has_previous:
                    path.write_text(json.dumps(previous), encoding="utf-8")
                landing = MagicMock()
                landing.url = "https://www.cmegroup.com/account"
                landing.context.storage_state.return_value = latest
                landing.context.new_page.return_value.goto.return_value = SimpleNamespace(ok=False, status=503)
                with (patch.object(auth, "account_status", return_value=True),
                      self.assertRaisesRegex(auth.CmeLoginError, "503")):
                    auth.authenticate(landing, cli.URL, path, MagicMock(), False)
                self.assertEqual(auth.read_state(pending), latest)
                self.assertEqual(auth.read_state(path), previous if has_previous else None)

                pw = MagicMock()
                new_context = pw.chromium.launch.return_value.new_context
                context = new_context.return_value
                page = context.new_page.return_value
                page.context = context
                page.url = cli.URL
                context.storage_state.return_value = latest
                page.locator.return_value.filter.return_value.first.count.return_value = 1
                if restored_page == "redirect_to_sso":
                    locations = iter([auth.OFFICIAL_LOGIN, cli.URL])
                    page.goto.side_effect = lambda *args, **kw: setattr(page, "url", next(locations))
                accounts = [False, True] if restored_page == "guest" else [True]
                with (patch.object(auth, "account_status", side_effect=accounts),
                      patch.object(auth, "credentials", side_effect=AssertionError("unexpected re-login")),
                      patch.object(cli, "LOG_DIR", Path(temp)),
                      patch.object(cli, "dismiss_notices")):
                    with cli.open_browser_page(pw, True, "en-US", path) as ready:
                        self.assertIs(ready, page)
                self.assertEqual(new_context.call_args.kwargs["storage_state"], previous if has_previous else latest)
                if has_previous:
                    context.set_storage_state.assert_called_once_with(latest)
                self.assertEqual(auth.read_state(path), latest)
                self.assertFalse(pending.exists())

    def test_pricing_notice_is_confirmed_hidden_before_cookie_action(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        page = MagicMock()
        notice = auth.access_notice(page)
        events = []
        notice.is_visible.return_value = True
        notice.get_by_role.return_value.click.side_effect = lambda **kw: events.append("close")

        def hidden(**kwargs):
            self.assertEqual(kwargs["state"], "hidden")
            events.append("hidden")
            notice.is_visible.return_value = False

        notice.wait_for.side_effect = hidden
        with patch.object(cli, "dismiss_cookie_notice", side_effect=lambda p: events.append("cookies")):
            self.assertTrue(cli.dismiss_notices(page))
            self.assertFalse(cli.dismiss_notices(page))
        notice.get_by_role.assert_called_once_with("button", name="Close modal", exact=True)
        self.assertEqual(events, ["close", "hidden", "cookies", "cookies"])

    def test_notice_arriving_after_header_click_is_closed_while_waiting(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        page = MagicMock()
        page.url = cli.URL
        page.context.pages = [page]
        page.get_by_text.return_value.first.is_visible.return_value = False
        notice = auth.access_notice(page)
        notice.is_visible.return_value = False
        page.wait_for_timeout.side_effect = lambda ms: setattr(notice.is_visible, "return_value", True)
        close = notice.get_by_role.return_value.click
        close.side_effect = lambda **kwargs: setattr(notice.is_visible, "return_value", False)
        with (patch.object(auth.time, "monotonic", side_effect=[0, 1, 9]),
              patch.object(cli, "dismiss_cookie_notice", return_value=False),
              self.assertRaisesRegex(auth.LoginEntranceError, "LOG IN")):
            auth.wait_for_login(page, None, False, auth.LoginNavigation(), cli.dismiss_notices,
                                from_header=True)
        close.assert_called_once()
        notice.wait_for.assert_called_once_with(state="hidden", timeout=4_000)

    def test_header_chrome_error_opens_official_form_once(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        page, header_login, profile, submit = (MagicMock() for _ in range(4))
        user, password, error_label = (MagicMock() for _ in range(3))
        page.url = cli.URL
        page.context.pages = [page]
        page.get_by_text.return_value.first.is_visible.return_value = False
        profile.is_visible.return_value = False
        for control in (user, password, submit):
            control.is_visible.return_value = True
        page.get_by_role.side_effect = lambda role, **kw: submit if role == "button" else profile
        error_label.all_text_contents.return_value = []
        inputs = {".error-code": error_label, "input#user": user, "input#pwd[type=password]": password}
        page.locator.side_effect = inputs.__getitem__
        navigation = auth.LoginNavigation()
        header_login.click.side_effect = lambda **kw: setattr(page, "url", "chrome-error://chromewebdata/")
        page.goto.side_effect = lambda url, **kw: setattr(page, "url", url)

        def finish_login(**kwargs):
            page.url = "https://www.cmegroup.com/account"
            navigation.website_returned = True
            navigation.landing_tab = page

        submit.click.side_effect = finish_login
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(auth, "account_status", return_value=False),
              patch.object(auth, "credentials", return_value=("fixture-user", "fixture-password")),
              patch.object(auth, "access_notice"),
              patch.object(auth, "action", return_value=header_login),
              patch.object(auth, "reopen_fedwatch", return_value=page),
              patch.object(auth.time, "monotonic", side_effect=range(0, 300, 2))):
            target = auth.sign_in(page, cli.URL, MagicMock(), False, navigation, Path(tmp) / "session.json")

        self.assertIs(target, page)
        header_login.click.assert_called_once()
        page.goto.assert_called_once_with(auth.OFFICIAL_LOGIN, wait_until="domcontentloaded", timeout=45_000)
        user.fill.assert_called_once_with("fixture-user", timeout=5_000)
        password.fill.assert_called_once_with("fixture-password", timeout=5_000)
        submit.click.assert_called_once()

    def test_chrome_error_at_official_entry_or_after_form_does_not_retry(self):
        import fedwatch_auth as auth

        page = MagicMock()
        page.url = "chrome-error://chromewebdata/"
        page.context.pages = [page]
        page.get_by_text.return_value.first.is_visible.return_value = False
        page.locator.return_value.all_text_contents.return_value = ["ERR_CONNECTION_RESET private-detail"]
        for from_header, form_seen in ((False, False), (True, True)):
            with self.subTest(from_header=from_header, form_seen=form_seen):
                navigation = auth.LoginNavigation()
                navigation.form_seen = form_seen
                with (patch.object(auth.time, "monotonic", side_effect=[0, 1, 50]),
                      self.assertRaisesRegex(auth.CmeLoginError, "ERR_CONNECTION_RESET") as caught):
                    auth.wait_for_login(page, None, False, navigation, MagicMock(), from_header=from_header)
                self.assertNotIsInstance(caught.exception, auth.LoginEntranceError)
                self.assertNotIn("private-detail", str(caught.exception))
        page.goto.assert_not_called()

    def test_visible_gateway_without_http_response_opens_official_login_once(self):
        import fedwatch_auth as auth
        from fedwatch_open import URL

        for previous_method in (None, "GET", "POST"):
            with self.subTest(previous_method=previous_method):
                page, navigation = MagicMock(), auth.LoginNavigation()
                page.url = URL
                page.context.pages = [page]
                if previous_method:
                    navigation.last_document = (previous_method, "auth.cmegroup.com")
                header_login = MagicMock()
                header_login.click.side_effect = lambda **kw: setattr(page, "url", "chrome-error://chromewebdata/")
                # The first attempt and the official fallback both show Chrome's error page.
                page.get_by_text.return_value.first.is_visible.return_value = True
                with (tempfile.TemporaryDirectory() as tmp,
                      patch.object(auth, "action", return_value=header_login),
                      patch.object(auth, "account_status", return_value=False),
                      patch.object(auth, "credentials", return_value=("sample", "sample")),
                      self.assertRaisesRegex(auth.CmeLoginError, "502 Bad Gateway")):
                    auth.sign_in(page, URL, MagicMock(), False, navigation, Path(tmp) / "session.json")
                if previous_method == "POST":
                    page.goto.assert_not_called()
                else:
                    page.goto.assert_called_once_with(auth.OFFICIAL_LOGIN, wait_until="domcontentloaded",
                                                      timeout=45_000)
                self.assertFalse(navigation.form_seen)

    def test_gateway_fallback_is_limited_to_one_get_before_credentials(self):
        import fedwatch_auth as auth
        from fedwatch_open import URL

        for method, seen, fallback_result in (
            ("GET", False, 200), ("GET", False, 502), ("POST", False, 502), ("GET", True, 502)
        ):
            with self.subTest(method=method, seen=seen, result=fallback_result):
                page = MagicMock()
                page.url = URL
                page.context.pages = [page]
                page.context.storage_state.return_value = {"cookies": [], "origins": []}
                page.context.new_page.return_value.url = URL
                trace = auth.LoginNavigation()
                def wait_for_login(*args, **kwargs):
                    if waiter.call_count == 1:
                        trace.form_seen = seen
                        trace.gateway = (method, auth.LOGIN_HOST, 502)
                    elif fallback_result == 502:
                        trace.gateway = ("GET", auth.LOGIN_HOST, 502)
                    trace.check_gateway()
                    return page

                with (tempfile.TemporaryDirectory() as tmp,
                      patch.object(auth, "account_status", side_effect=[False, True]),
                      patch.object(auth, "credentials", return_value=("sample", "sample")),
                      patch.object(auth, "wait_for_login", side_effect=wait_for_login) as waiter):
                    if fallback_result == 200:
                        auth.sign_in(page, URL, MagicMock(), False, trace, Path(tmp) / "session.json")
                    else:
                        with self.assertRaisesRegex(auth.CmeLoginError, "502"):
                            auth.sign_in(page, URL, MagicMock(), False, trace, Path(tmp) / "session.json")
                fallback_urls = [c.args[0] for c in page.goto.call_args_list if c.args[0] == auth.OFFICIAL_LOGIN]
                self.assertEqual(len(fallback_urls), int(method == "GET" and not seen))

    def test_gateway_logs_only_first_party_navigation_without_query_or_form_values(self):
        import fedwatch_auth as auth

        navigation = auth.LoginNavigation()
        request = SimpleNamespace(method="GET", resource_type="document", frame=SimpleNamespace(parent_frame=None))
        response = SimpleNamespace(url="https://auth.cmegroup.com/authorize?state=private-marker",
                                   request=request, status=502)
        with self.assertLogs(level="INFO") as logs:
            navigation.response(response)
        self.assertEqual(navigation.gateway, ("GET", "auth.cmegroup.com", 502))
        self.assertNotIn("private-marker", str(logs.output))
        with self.assertRaisesRegex(auth.CmeLoginError, "auth.cmegroup.com HTTP 502"):
            navigation.check_gateway()
        navigation.gateway = None
        request.resource_type = "image"
        navigation.response(response)
        self.assertIsNone(navigation.gateway)

    def test_auth_failure_skips_remaining_cme_requests_and_preserves_ny_fed(self):
        import fedwatch_auth as auth
        import fedwatch_open as cli

        rows = parse_sofr({"refRates": [
            {"type": "SOFR", "effectiveDate": "2026-12-04", "percentRate": "4.02"}
        ]})
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(cli, "DATABASE", Path(temp) / "db.sqlite"),
            patch.object(cli, "sync_playwright"),
            patch.object(cli, "cme_page", side_effect=auth.CmeLoginError("login required")) as entry,
            patch.object(cli.views, "read_daily",
                         return_value=({"sofr_daily": rows}, "2026-12-06T12:00:00Z", None)) as daily,
            self.assertLogs(level="ERROR"),
        ):
            result = cli.collect_datasets(("conditional", "sofr_watch", "sofr_daily"),
                                          SimpleNamespace(headless=True, login=True))
            entry.assert_called_once()
            daily.assert_called_once()
            self.assertEqual(result, 1)
            with contextlib.closing(sqlite3.connect(cli.DATABASE)) as conn:
                self.assertEqual(conn.execute(
                    "SELECT dataset, status FROM poll_runs ORDER BY run_id").fetchall(),
                    [("conditional", "failed"), ("sofr_watch", "failed"), ("sofr_daily", "success")])


if __name__ == "__main__":
    unittest.main()
