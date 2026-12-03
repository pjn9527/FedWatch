"""Read CME SOFRWatch and ESTRWatch tables and chart series from browser snapshots."""

import json
import math
import re
from datetime import datetime, timezone


def _text(value):
    return " ".join(str(value).split()) if value is not None else ""


def _number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    text = _text(value).replace("−", "-").replace(",", "")
    match = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:%|bps?|basis points)?", text, re.I)
    if match:
        number = float(match[1])
        if math.isfinite(number):
            return number
    return None


def _date(value):
    """Normalize CME's English or Chinese month display without a system locale."""
    text = _text(value).replace("月", "")
    for fmt in ("%Y-%m-%d", "%d-%m-%y", "%d-%b-%y", "%d-%b-%Y",
                "%d %b %Y", "%b %d, %Y", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _futures(rows):
    """CME Diff is expressed in bp; quoted contract prices are index points."""
    fields = {"symbol": "contract", "contract month": "contract_month",
              "prediction": "implied_settlement_price", "current": "current_price",
              "diff": "difference"}
    columns = {}
    for row in rows:
        labels = [_text(cell).lower() for cell in row]
        if "symbol" in labels and "prediction" in labels and "current" in labels:
            columns = {field: labels.index(header) for header, field in fields.items()
                       if header in labels}
            continue
        if not columns or len(row) <= max(columns.values()):
            continue
        contract = _text(row[columns["contract"]])
        if not re.fullmatch(r"(?:SR[13]|ESR)[A-Z]\d{1,4}", contract, re.I):
            continue
        item = {"contract": contract}
        for field, index in columns.items():
            if field == "contract_month":
                item[field] = _text(row[index])
            elif field != "contract":
                item[field] = _number(row[index])
        if item["implied_settlement_price"] is not None or item["current_price"] is not None:
            yield item


def _chart_points(chart):
    categories = chart.get("categories") or []
    for series in chart.get("series") or []:
        name = _text(series.get("name"))
        for i, point in enumerate(series.get("data") or []):
            if isinstance(point, dict):
                x, y = point.get("x", point.get("name", i)), point.get("y")
            elif isinstance(point, (list, tuple)) and len(point) >= 2:
                x, y = point[:2]
            else:
                x, y = i, point
            if isinstance(x, int) and 0 <= x < len(categories):
                x = categories[x]
            elif isinstance(x, (float, int)) and 1e11 < x < 5e12:
                x = datetime.fromtimestamp(x / 1000, tz=timezone.utc).date().isoformat()
            y = _number(y)
            if name and y is not None and x is not None:
                yield {"series": name, "x": str(x), "value": y}


def _chart_table(chart):
    title = _text(chart.get("title")).casefold()
    series = " ".join(_text(s.get("name")) for s in chart.get("series") or []).casefold()
    if re.search(r"term structure|futures?|\bsr[13]\b|\besr\b", title):
        return "watch_term_curve"
    if re.search(r"overnight|fixings?|historical (rates?|sofr|€str)", title + " " + series):
        return "watch_fixings"
    if re.search(r"term structure|futures?", series):
        return "watch_term_curve"
    return None


def _meeting_fields(rows):
    """CME displays the FOMC horizontally and the ECB vertically."""
    dates = {}
    values = {}
    ecb_headers = []
    for row in rows:
        if not row:
            continue
        label = _text(row[0]).rstrip(":")
        if label.casefold() == "meeting date" and any(_text(c).casefold() == "hike adjustment" for c in row):
            ecb_headers = [_text(cell) for cell in row]
            continue
        if ecb_headers and (date := _date(label)):
            cells = {header: _text(cell) for header, cell in zip(ecb_headers[1:], row[1:])
                     if header and _text(cell)}
            if cells:
                yield date, cells
        elif label.casefold() in {"meeting", "meeting date", "meeting dates", "meetings"}:
            dates = {i: parsed for i, cell in enumerate(row[1:], 1)
                     if (parsed := _date(cell))}
            values = {i: {} for i in dates}
        elif label and dates:
            for i in dates:
                if i < len(row) and _text(row[i]):
                    values[i][label] = _text(row[i])
    for i, date in dates.items():
        if values[i]:
            yield date, values[i]


def _meetings(rows, spread):
    for date, fields in _meeting_fields(rows):
        item = {"meeting_date": date, "effective_date": None, "change_bps": None,
                "target_lower_bps": None, "target_upper_bps": None, "target_rate_bps": None,
                "spread_displayed": _number(next(iter(spread.values()), None)),
                "source_fields_json": json.dumps({**fields, **spread}, ensure_ascii=False)}
        for label, cell in fields.items():
            key = label.casefold()
            if "effective" in key or "maintenance" in key:
                item["effective_date"] = _date(cell)
            elif key in {"fomc decision", "hike adjustment"} or re.search(r"chang(e|es)|cut.?/.?hike|hike.?/.?cut", key):
                item["change_bps"] = _number(cell)
            elif key == "target range":
                bounds = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*[-–—]\s*([+-]?\d+(?:\.\d+)?)",
                                      cell.replace("−", "-"))
                if bounds:
                    item["target_lower_bps"], item["target_upper_bps"] = map(float, bounds.groups())
            elif key == "target rate":
                item["target_rate_bps"] = _number(cell)
        yield item


def parse_rates(payload, tool):
    """Return populated meeting, futures, and chart datasets for one watch page."""
    result = {}
    key = _text(tool).lower().replace("€", "e")
    expected = "sofr" if "sofr" in key else "estr" if "estr" in key else None
    if not expected:
        raise ValueError(f"Unknown watch tool: {tool}")
    spread = {label: _text(value) for label, value in (payload.get("inputs") or {}).items()
              if "spread" in label.lower() and expected in label.lower().replace("€", "e")}
    for table in payload.get("tables") or []:
        rows = table.get("rows", []) if isinstance(table, dict) else table
        for name, records in (("watch_futures", _futures(rows)), ("watch_meetings", _meetings(rows, spread))):
            for record in records:
                if name == "watch_futures" and record["contract"].upper().startswith("ESR") != (expected == "estr"):
                    raise ValueError(f"Unexpected contract on {tool}: {record['contract']}")
                result.setdefault(name, []).append(record)
    for chart in payload.get("charts") or []:
        name = _chart_table(chart)
        if name:
            for record in _chart_points(chart):
                result.setdefault(name, []).append(record)
    return result
