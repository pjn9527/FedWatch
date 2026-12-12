"""Local, read-only viewer for AllMeetings CSV files and FedWatch SQLite snapshots."""

import argparse
import base64
import csv
import json
import math
import os
import re
import sqlite3
import webbrowser
from collections import deque
from contextlib import closing
from datetime import date, datetime
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


HERE = Path(__file__).resolve().parent
DEFAULT_DATA = Path(os.environ.get("FEDWATCH_DATA_DIR") or HERE.parent / "data")
HISTORY = re.compile(r"History for (\d{1,2}) ([A-Za-z]{3,9}) (\d{4}) Fed meeting", re.I)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
BAND = re.compile(r"\(\s*(-?\d+)\s*[-–]\s*(-?\d+)\s*\)")
RAW_NAME = re.compile(r"FedWatch_AllMeetings_(\d{4}-\d{2}-\d{2})(?:-(\d+))?\.csv")

TABLES = {
    "current": ("rate_snapshots",),
    "conditional": ("meeting_probabilities", "fed_funds_quotes"),
    "aggregated": ("meeting_probabilities", "fed_funds_quotes"),
    "sofr_watch": ("watch_meetings", "watch_futures", "watch_fixings", "watch_term_curve"),
    "cvol": ("cvol_quotes",),
    "dot_plot": ("dot_points", "dot_market_implied", "dot_chart_images"),
    "estr_watch": ("watch_meetings", "watch_futures", "watch_fixings", "watch_term_curve"),
    "sofr_daily": ("sofr_daily",),
}
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/guide.html": ("guide.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/snapshot_charts.js": ("snapshot_charts.js", "text/javascript; charset=utf-8"),
}


def dashboard_template():
    """Include the standalone guide's main content in both dashboard modes."""
    template = (HERE / "template.html").read_text(encoding="utf-8")
    guide = (HERE / "guide.html").read_text(encoding="utf-8")
    _, main = guide.split("<main>", 1)
    content, _ = main.split("</main>", 1)
    return template.replace("<!-- reading-guide -->", content.strip())


def sources(root):
    raw = []
    for path in (root / "raw").glob("FedWatch_AllMeetings_*.csv"):
        match = RAW_NAME.fullmatch(path.name)
        if match and path.is_file():
            raw.append((match[1], int(match[2] or 0), path))
    databases = sorted(
        (p for p in (root / "cloud").glob("*/FedWatch.sqlite3")
         if not p.parent.name.startswith(".") and p.is_file()),
        key=lambda p: p.parent.name, reverse=True,
    )
    local = root / "FedWatch.sqlite3"
    if local.is_file():
        databases.append(local)
    return {
        "raw": [p.relative_to(root).as_posix() for _, _, p in sorted(raw, reverse=True)],
        "databases": [p.relative_to(root).as_posix() for p in databases],
    }


@lru_cache(maxsize=3)
def read_history(path, version):
    """Cache each on-disk version. Blank cells, reported zeroes and export dates stay distinct."""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        titles, columns = next(reader, []), next(reader, [])
        if not columns or columns[0].strip().lower() != "date":
            raise ValueError("原始 CSV 缺少 Date 列")
        meetings, positions = [], []
        for j, column in enumerate(columns[1:], start=1):
            title = titles[j].strip() if j < len(titles) else ""
            if title:
                match = HISTORY.fullmatch(title)
                if not match or match[2][:3].lower() not in MONTHS:
                    raise ValueError(f"无法识别会议表头 {title}")
                meeting = date(int(match[3]), MONTHS.index(match[2][:3].lower()) + 1, int(match[1]))
                meetings.append({"date": meeting.isoformat(), "bands": [], "rows": []})
                positions.append([])
            if not column.strip():
                continue
            band = BAND.fullmatch(column.strip())
            if not meetings or not band:
                raise ValueError(f"无法识别利率区间 {column}")
            meetings[-1]["bands"].append([int(band[1]), int(band[2])])
            positions[-1].append(j)
        if not meetings or any(not indices for indices in positions):
            raise ValueError("CSV 中缺少会议概率列")
        dated_rows = []
        for row in reader:
            if not row or not row[0].strip():
                continue
            parts = re.split(r"[/\-]", row[0].strip())
            if len(parts) != 3:
                raise ValueError(f"无法识别观测日期 {row[0]}")
            day = date(*map(int, parts)).isoformat()
            dated_rows.append((day, row))
        dated_rows.sort(key=lambda item: item[0])
        dates = [day for day, _ in dated_rows]
        if not dates or len(set(dates)) != len(dates):
            raise ValueError("CSV 观测日期为空或重复")
        for day, row in dated_rows:
            for meeting, indices in zip(meetings, positions):
                values = []
                for j in indices:
                    cell = row[j].strip() if j < len(row) else ""
                    if not cell:
                        values.append(None)
                        continue
                    number = float(cell)
                    if not math.isfinite(number) or not 0 <= number <= 1:
                        raise ValueError(f"{day} 第 {j + 1} 列不是有效概率")
                    values.append(round(number * 100, 6))
                meeting["rows"].append(values)
    return {"dates": dates, "meetings": meetings}


def connection(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return closing(db)


def run_list(db, dataset, day):
    moment = "coalesce(captured_at_utc, started_at_utc, finished_at_utc)"
    local_day = f"date({moment}, '+8 hours')"
    days = [r[0] for r in db.execute(
        f"SELECT DISTINCT {local_day} AS day FROM poll_runs WHERE {moment} IS NOT NULL ORDER BY day DESC",
    ) if r[0]]
    if day and day not in days:
        raise ValueError("所选日期没有采集记录")
    selected = day or (days[0] if days else "")
    records = db.execute(
        f"SELECT run_id, dataset, status, {moment} AS at, started_at_utc, captured_at_utc, "
        f"finished_at_utc, source_as_of, error FROM poll_runs WHERE {local_day}=? "
        f"ORDER BY julianday({moment}) DESC, run_id DESC", (selected,),
    )
    activity = [dict(r) for r in records]
    runs = [r for r in activity if r["dataset"] == dataset]
    bands = {}
    if dataset == "current" and runs:
        columns = {r[1] for r in db.execute("PRAGMA table_info(rate_snapshots)")}
        if {"run_id", "meeting_date", "lower_bps", "upper_bps", "probability_pct"} <= columns:
            records = db.execute(
                f"SELECT s.run_id,s.meeting_date,s.lower_bps,s.upper_bps,s.probability_pct FROM rate_snapshots s "
                f"JOIN (SELECT run_id FROM poll_runs WHERE dataset='current' AND status='success' AND {local_day}=?) p "
                "ON p.run_id=s.run_id ORDER BY s.run_id,s.lower_bps", (selected,))
            for run_id, meeting, low, high, probability in records:
                bands.setdefault(run_id, []).append([meeting, low, high, probability])
    return {"days": days, "day": selected, "activity": activity, "runs": runs, "currentBands": bands}


def read_snapshot(db, dataset, run_id):
    run = db.execute("SELECT status FROM poll_runs WHERE dataset=? AND run_id=?", (dataset, run_id)).fetchone()
    if not run:
        raise ValueError("所选记录不属于这个数据集")
    tables, image = [], None
    existing = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in TABLES[dataset]:
        if run[0] != "success" or table not in existing:
            continue
        if table == "dot_chart_images":
            for mime, data in db.execute("SELECT mime_type,image_bytes FROM dot_chart_images WHERE run_id=?", (run_id,)):
                if mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
                    image = "data:image/png;base64," + base64.b64encode(data).decode("ascii")
                    break
            continue
        # Names come exclusively from TABLES. Each response contains one run, including empty tables.
        cursor = db.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY rowid", (run_id,))
        columns = [col[0] for col in cursor.description if col[0] != "run_id"]
        tables.append({"name": table, "columns": columns, "rows": [[r[c] for c in columns] for r in cursor]})
    return {"tables": tables, "image": image}


RUN_START = re.compile(r"\[INFO\]\s+开始采集 #(\d+)\s*\|\s*(\w+)".encode())


@lru_cache(maxsize=4)
def log_offsets(path, version):
    offsets = {}
    previous = None
    with path.open("rb") as stream:
        for line in iter(stream.readline, b""):
            match = RUN_START.search(line)
            if match:
                start = stream.tell() - len(line)
                if previous is not None:
                    offsets[previous][1] = start
                previous = int(match[1]), match[2].decode("ascii")
                offsets[previous] = [start, None]
        if previous is not None:
            offsets[previous][1] = stream.tell()
    return offsets


def log_excerpt(path, run_id, dataset, tail):
    if not path.is_file():
        return {"present": False, "text": "", "truncated": False}
    stat = path.stat()
    with path.open("rb") as stream:
        if tail:
            start = stat.st_size
            chunks, breaks = [], 0
            while start and breaks <= 200:
                size = min(32768, start)
                start -= size
                stream.seek(start)
                chunk = stream.read(size)
                chunks.append(chunk)
                breaks += chunk.count(b"\n")
            lines = b"".join(reversed(chunks)).splitlines()
            text = b"\n".join(lines[-200:])
            truncated = bool(start or len(lines) > 200)
        else:
            offsets = log_offsets(path, (stat.st_size, stat.st_mtime_ns))
            start, end = offsets.get((run_id, dataset), (0, 0))
            stream.seek(start)
            last_lines = deque(maxlen=200)
            count = 0
            while stream.tell() < end:
                line = stream.readline()
                if not line:
                    break
                last_lines.append(line)
                count += 1
            text = b"".join(last_lines)
            truncated = count > len(last_lines)
    return {"present": True, "text": text.decode("utf-8-sig", errors="replace").rstrip(),
            "truncated": truncated}


class Viewer(BaseHTTPRequestHandler):
    def send_content(self, status, mime, data, standalone=False):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if not standalone:
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; "
                             "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def json(self, status, value):
        self.send_content(status, "application/json; charset=utf-8",
                          json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())

    def do_GET(self):
        if self.headers.get("Host") not in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}:
            self.send_error(403)
            return
        url = urlsplit(self.path)
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path in ASSETS:
                name, mime = ASSETS[url.path]
                if name == "index.html" and params.get("mode") == "local":
                    self.send_content(200, mime, dashboard_template().encode("utf-8"))
                else:
                    self.send_content(200, mime, (HERE / name).read_bytes(), standalone=name == "index.html")
                return
            if url.path not in {"/api/catalog", "/api/history", "/api/runs", "/api/snapshot", "/api/log"}:
                self.send_error(404)
                return
            root = self.server.data_dir
            catalog = sources(root)
            if url.path == "/api/catalog":
                self.json(200, catalog)
                return
            filename = params.get("file")
            kind = "raw" if url.path == "/api/history" else "databases"
            if filename not in catalog[kind]:
                self.json(404, {"error": "本机没有这个数据文件，请刷新页面"})
                return
            path = root / filename
            if kind == "raw":
                stat = path.stat()
                self.json(200, read_history(path, (stat.st_mtime_ns, stat.st_size)))
                return
            dataset = params.get("dataset")
            if dataset not in TABLES:
                raise ValueError("未知数据集")
            if url.path == "/api/log":
                log_dir = path.parent if path != root / "FedWatch.sqlite3" else Path(
                    os.environ.get("FEDWATCH_LOG_DIR") or root.parent / "logs")
                self.json(200, log_excerpt(log_dir / "fedwatch_open.log", int(params.get("run", "0")),
                                           dataset, params.get("scope") == "tail"))
                return
            with connection(path) as db:
                if url.path == "/api/runs":
                    result = run_list(db, dataset, params.get("day"))
                else:
                    result = read_snapshot(db, dataset, int(params.get("run", "0")))
            self.json(200, result)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (ValueError, OSError, sqlite3.Error, csv.Error) as exc:
            self.json(400, {"error": str(exc)})

    def log_message(self, format, *args):
        if len(args) >= 2 and str(args[0]).startswith("GET /") and str(args[1]) == "200":
            return
        super().log_message(format, *args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Viewer) as server:
        server.data_dir = args.data_dir.expanduser().resolve()
        url = f"http://127.0.0.1:{server.server_port}/?mode=local"
        print(f"FedWatch 本地页面 {url}\n数据目录 {server.data_dir}\n关闭此窗口即可停止页面。", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
