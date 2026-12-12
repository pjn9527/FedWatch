import base64
import csv
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dashboard.app import connection, log_excerpt, read_history, read_snapshot, run_list, sources
from dashboard.export_static import write_report
from dashboard.pull_cloud import BACKUP_PROGRAM, pull, verify


class DashboardTests(unittest.TestCase):
    def test_intraday_probability_rows_match_the_selected_day_and_run(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE poll_runs(run_id,dataset,status,started_at_utc,captured_at_utc,finished_at_utc,source_as_of,error);
                INSERT INTO poll_runs VALUES
                    (8,'current','success',NULL,'2026-12-05T15:59:00Z',NULL,NULL,NULL),
                    (9,'current','success',NULL,'2026-12-05T16:00:00Z',NULL,NULL,NULL),
                    (10,'current','failed','2026-12-05T16:30:00Z',NULL,NULL,NULL,'timeout'),
                    (11,'sofr_daily','success',NULL,'2026-12-06T16:00:00Z',NULL,NULL,NULL);
                CREATE TABLE rate_snapshots(run_id,meeting_date,lower_bps,upper_bps,probability_pct);
                INSERT INTO rate_snapshots VALUES
                    (8,'2026-12-09',400,425,89.6), (9,'2026-12-09',400,425,95.6),
                    (9,'2026-12-09',375,400,0), (9,'2027-01-27',400,425,NULL);
            """)
            day = run_list(db, "current", "2026-12-06")
            self.assertEqual([r["run_id"] for r in day["runs"]], [10, 9])
            self.assertEqual(set(day["currentBands"]), {9})
            self.assertCountEqual(day["currentBands"][9], [
                ["2026-12-09", 400, 425, 95.6], ["2026-12-09", 375, 400, 0], ["2027-01-27", 400, 425, None]
            ])
            latest = run_list(db, "current", None)
            self.assertEqual((latest["day"], latest["runs"], latest["currentBands"]), ("2026-12-07", [], {}))
            self.assertEqual([r["run_id"] for r in latest["activity"]], [11])

    def test_standalone_report_embeds_its_assets_and_scopes_its_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "raw").mkdir()
            for day in ("01", "02", "03"):
                (root / "raw" / f"FedWatch_AllMeetings_2026-12-{day}.csv").write_text(
                    ",History for 9 Dec 2026 Fed meeting,,,\nDate,(350-375),(375-400),(400-425),(425-450)\n"
                    "2026/12/1,,0,,1\n2026/12/2,,,,\n", encoding="utf-8")
            with closing(sqlite3.connect(root / "FedWatch.sqlite3")) as db:
                db.executescript("""
                    CREATE TABLE poll_runs(run_id INTEGER,dataset,status,started_at_utc,captured_at_utc,
                                           finished_at_utc,source_as_of,error);
                    INSERT INTO poll_runs VALUES(1,'current','success',NULL,'2026-12-03T15:59:00Z',NULL,NULL,NULL);
                    INSERT INTO poll_runs VALUES(2,'current','success',NULL,'2026-12-03T16:00:00Z',NULL,'</script>',NULL);
                    INSERT INTO poll_runs VALUES(3,'current','success',NULL,'2026-12-05T16:00:00Z',NULL,NULL,NULL);
                    INSERT INTO poll_runs VALUES(4,'current','failed','2026-12-05T16:01:00Z',NULL,NULL,NULL,'timeout PRIVATE_TRACE');
                    CREATE TABLE rate_snapshots(run_id,probability_pct);
                    INSERT INTO rate_snapshots VALUES(2,95.6),(3,95.6);
                """)
            target = root / "public" / "index.html"
            write_report(root, target)
            html = target.read_text(encoding="utf-8")
            boundary = '<script type="application/json" id="report-data">'
            payload, script = html.split(boundary)[1].split("</script>\n<script>")
            data = json.loads(payload)
            code = script.split("</script>")[0]
            self.assertIn("sha256-" + base64.b64encode(hashlib.sha256(code.encode()).digest()).decode(), html)
            self.assertNotIn('<script src=', html)
            self.assertNotIn('rel="stylesheet"', html)
            self.assertIn('id="nav-guide" href="#guide"', html)
            self.assertNotIn("<!-- reading-guide -->", html)
            guide = html.split('<section id="guide"', 1)[1].split("<footer>", 1)[0]
            self.assertEqual(guide.count("<summary>"), 9)
            self.assertIn("黄金 CVOL", guide)
            self.assertNotIn("PRIVATE_TRACE", html)
            self.assertNotIn("</script>", payload)
            self.assertEqual(list(data["histories"]), ["FedWatch_AllMeetings_2026-12-03.csv",
                                                       "FedWatch_AllMeetings_2026-12-02.csv"])
            self.assertEqual(next(iter(data["histories"].values()))["meetings"][0]["rows"], [[1, 0, None, 100], []])
            snapshot = data["snapshot"]
            self.assertEqual([r["run_id"] for r in snapshot["runs"]], [4, 3, 2])
            self.assertEqual(snapshot["runs"][-1]["day"], "2026-12-04")
            self.assertEqual(snapshot["runs"][-1]["source_as_of"], "</script>")
            self.assertEqual(snapshot["details"]["2"], snapshot["details"]["3"])
            self.assertEqual(snapshot["blocks"][0]["rows"], [[95.6]])

    def test_raw_meetings_keep_their_own_ranges_and_missing_cells(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "archive.csv"
            with path.open("w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerows([
                    ["", "History for 9 Dec 2026 Fed meeting", "", "History for 27 Jan 2027 Fed meeting"],
                    ["Date", "(375-400)", "(400-425)", "(375-400)"],
                    ["2026/12/2", "0", "1", "0.895926"], ["2026/12/1", "0.125", "0.875", ""],
                ])
            data = read_history(path, path.stat().st_mtime_ns)
            self.assertEqual(data["dates"], ["2026-12-01", "2026-12-02"])
            self.assertEqual(data["meetings"][0]["rows"], [[12.5, 87.5], [0, 100]])
            self.assertEqual(data["meetings"][1]["rows"], [[None], [89.5926]])

    def test_log_stays_with_the_run_and_preserves_traceback_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fedwatch_open.log"
            self.assertFalse(log_excerpt(path, 1, "current", False)["present"])
            path.write_text("[INFO] 开始采集 #1 | current\n[ERROR] timeout\nCall log:\n"
                            "[INFO] 开始采集 #2 | cvol\n[INFO] SQLite 已保存 #2\n", encoding="utf-8")
            self.assertIn("Call log:", log_excerpt(path, 1, "current", False)["text"])
            self.assertNotIn("#2", log_excerpt(path, 1, "current", False)["text"])
            self.assertEqual(log_excerpt(path, 1, "cvol", False)["text"], "")
            with path.open("a", encoding="utf-8") as f:
                f.write("extra\n" * 205)
            result = log_excerpt(path, 0, "", True)
            self.assertTrue(result["truncated"])
            self.assertEqual(len(result["text"].splitlines()), 200)

    def test_cloud_backup_matches_data_and_log_without_overwriting_other_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "server"
            (state / "data").mkdir(parents=True)
            (state / "logs").mkdir()
            remote = state / "data" / "FedWatch.sqlite3"
            with closing(sqlite3.connect(remote)) as db:
                db.executescript("""
                    CREATE TABLE poll_runs(run_id, dataset, status, captured_at_utc, started_at_utc,
                                           finished_at_utc, source_as_of, error);
                    INSERT INTO poll_runs VALUES(1,'current','success','2026-12-01T17:00:00Z',NULL,NULL,'CME',NULL);
                    INSERT INTO poll_runs VALUES(2,'current','failed',NULL,'2026-12-01T17:01:00Z',NULL,NULL,'timeout');
                    CREATE TABLE rate_snapshots(run_id,probability_pct);
                    INSERT INTO rate_snapshots VALUES(1, 95.6);
                """)
            expected_log = "[INFO] 开始采集 #1 | current"
            (state / "logs" / "fedwatch_open.log").write_text(expected_log, encoding="utf-8")
            local = Path(tmp) / "local"
            real_run = subprocess.run

            def fake_transport(command, **kwargs):
                self.assertEqual(command[-2], "test-host")
                return real_run([sys.executable, "-c", BACKUP_PROGRAM, str(remote)], **kwargs)

            with patch("dashboard.pull_cloud.shutil.which", return_value="ssh"), patch(
                "dashboard.pull_cloud.subprocess.run", side_effect=fake_transport
            ):
                saved = pull("test-host", local / "cloud")
            self.assertEqual(verify(saved), verify(remote))
            self.assertEqual((saved.parent / "fedwatch_open.log").read_text(encoding="utf-8"), expected_log)
            self.assertEqual(sources(local)["databases"], [saved.relative_to(local).as_posix()])
            with connection(saved) as db:
                records = run_list(db, "current", None)
                self.assertEqual(records["days"], ["2026-12-02"])
                self.assertEqual([r["status"] for r in records["activity"]], ["failed", "success"])
                self.assertEqual(read_snapshot(db, "current", 2)["tables"], [])
                self.assertEqual(read_snapshot(db, "current", 1)["tables"][0]["rows"], [[95.6]])
                with self.assertRaises(ValueError):
                    read_snapshot(db, "cvol", 1)
