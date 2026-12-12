"""Build a self-contained FedWatch HTML report from archived market data."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile

from dashboard.app import DEFAULT_DATA, HERE, TABLES, connection, dashboard_template, read_history, read_snapshot, sources
from fedwatch_db import FIELDS, _DATASET_COLUMNS


def pack_history(history):
    """Trim only leading/trailing missing cells. Published zeroes are observations."""
    meetings = []
    for meeting in history["meetings"]:
        indexed = []
        for row in meeting["rows"]:
            reported = [i for i, value in enumerate(row) if value is not None]
            indexed.append([reported[0], *row[reported[0]:reported[-1] + 1]] if reported else [])
        meetings.append({**meeting, "rows": indexed})
    return {"dates": history["dates"], "meetings": meetings}


def public_error(text):
    if not text:
        return ""
    if "登录" in text or "login" in text.lower():
        return "登录未完成"
    if "超时" in text or "timeout" in text.lower():
        return "等待数据超时"
    return "采集未完成"


def snapshot_data(path, days):
    runs, details, blocks, images = [], {}, [], []
    known_blocks, known_images = {}, {}
    with connection(path) as db:
        moment = "coalesce(captured_at_utc, started_at_utc, finished_at_utc)"
        day = f"date({moment}, '+8 hours')"
        records = db.execute(
            f"SELECT run_id,dataset,status,started_at_utc,captured_at_utc,finished_at_utc,source_as_of,error,"
            f"{moment} AS at,{day} AS day FROM poll_runs WHERE {day} >= "
            f"(SELECT date(max({day}), ?) FROM poll_runs) ORDER BY julianday({moment}) DESC,run_id DESC",
            (f"-{days - 1} days",),
        )
        for record in records:
            run = dict(record)
            if run["dataset"] not in TABLES:
                continue
            run["error"] = public_error(run["error"])
            runs.append(run)
            if run["status"] != "success":
                continue
            data = read_snapshot(db, run["dataset"], run["run_id"])
            indexes = []
            for table in data["tables"]:
                allowed = FIELDS if table["name"] == "rate_snapshots" else _DATASET_COLUMNS[table["name"]]
                keep = [i for i, col in enumerate(table["columns"]) if col in allowed]
                block = {"name": table["name"], "columns": [table["columns"][i] for i in keep],
                         "rows": [[row[i] for i in keep] for row in table["rows"]]}
                key = hashlib.sha256(json.dumps(block, separators=(",", ":")).encode()).digest()
                if key not in known_blocks:
                    known_blocks[key] = len(blocks)
                    blocks.append(block)
                indexes.append(known_blocks[key])
            image_id = None
            if data["image"]:
                if data["image"] not in known_images:
                    known_images[data["image"]] = len(images)
                    images.append(data["image"])
                image_id = known_images[data["image"]]
            details[run["run_id"]] = {"tables": indexes, "image": image_id}
    return {"runs": runs, "details": details, "blocks": blocks, "images": images}


def write_report(root, destination, days=3):
    if days < 1:
        raise ValueError("快照天数必须为正整数")
    files = sources(root)
    histories = {}
    for entry in files["raw"][:2]:
        path = root / entry
        stat = path.stat()
        histories[path.name] = pack_history(read_history(path, (stat.st_size, stat.st_mtime_ns)))
    if not histories and not files["databases"]:
        raise ValueError("没有可导出的原始 CSV 或 SQLite 数据库")
    snapshot = snapshot_data(root / files["databases"][0], days) if files["databases"] else None
    payload = {"version": 1, "histories": histories, "snapshot": snapshot}
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    data = data.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    css = (HERE / "style.css").read_text(encoding="utf-8")
    script = "\n".join((HERE / name).read_text(encoding="utf-8") for name in ("snapshot_charts.js", "app.js"))
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    policy = (f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; "
              "img-src data:; base-uri 'none'; form-action 'none'")
    html = dashboard_template()
    html = html.replace("<!-- report-policy -->", f'<meta http-equiv="Content-Security-Policy" content="{policy}">')
    html = html.replace('<link rel="stylesheet" href="./style.css">', f"<style>{css}</style>")
    html = html.replace('  <script src="./snapshot_charts.js"></script>\n', "")
    html = html.replace('<script src="./app.js"></script>',
                        f'<script type="application/json" id="report-data">{data}</script>\n<script>{script}</script>')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as f:
        temporary = Path(f.name)
    try:
        temporary.write_bytes(html.encode("utf-8"))
        temporary.chmod(0o644)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--output", type=Path, default=HERE / "index.html")
    parser.add_argument("--days", type=int, default=3, help="采集记录覆盖的北京时间日历天数")
    args = parser.parse_args()
    write_report(args.data_dir.expanduser().resolve(), args.output.expanduser().resolve(), args.days)
    print(f"已生成静态页面 {args.output.resolve()}")


if __name__ == "__main__":
    main()
