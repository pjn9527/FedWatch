"""CME dot-plot tables and the New York Fed's published overnight SOFR."""

import base64
import binascii
import json
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from urllib.request import Request, urlopen


SOFR_URL = "https://markets.newyorkfed.org/api/rates/secured/sofr/last/5.json"


def _number(value, optional=False):
    if value is None or str(value).strip().lower() in {"", "-", "—", "–", "n/a"}:
        if optional:
            return None
        raise ValueError("Missing numeric value")
    text = str(value).strip().removesuffix("%").strip()
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid number {value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"Invalid number {value!r}")
    return format(number, "f")


def parse_sofr(payload):
    """Read the official secured-SOFR endpoint; percentages stay in percent units."""
    rows = []
    seen_dates = set()
    for raw in payload["refRates"]:
        if raw.get("type") != "SOFR":
            continue
        effective_date = date.fromisoformat(raw["effectiveDate"]).isoformat()
        if effective_date in seen_dates:
            raise ValueError(f"Duplicate SOFR observation for {effective_date}")
        seen_dates.add(effective_date)
        row = {
            "effective_date": effective_date,
            "rate_pct": _number(raw.get("percentRate", raw.get("percent"))),
            "volume_billions_usd": _number(raw.get("volumeInBillions"), optional=True),
            "revision_indicator": raw.get("revisionIndicator"),
        }
        for level in (1, 25, 75, 99):
            row[f"percentile_{level}_pct"] = _number(raw.get(f"percentPercentile{level}"), optional=True)
        rows.append(row)
    if not rows:
        raise ValueError("NY Fed response contained no SOFR observations")
    return rows


def fetch_sofr(timeout=25):
    """Fetch the latest five published effective dates, including available revisions."""
    request = Request(SOFR_URL, headers={"Accept": "application/json", "User-Agent": "FedWatch-research/1.0"})
    with urlopen(request, timeout=timeout) as response:
        return parse_sofr(json.load(response, parse_float=Decimal))


_DOT_YEAR = re.compile(r"(?:YE\s*|FY\s*)?((?:19|20)\d{2})(?:\s*[年년])?", re.I)
_LONGER_RUN = re.compile(
    r"long(?:er)?[ -]?(?:run|term)|long terme|largo plazo|largo prazo|longo prazo|"
    r"langfristig|长期|長期|长远|長遠|장기", re.I
)
_MARKET_SERIES = re.compile(
    r"futur(?:es|os)?|market[ -]?implied|implied (?:fed )?funds|"
    r"市场隐含|市場隱含|期货|期貨|先物|선물", re.I
)


def _period(value):
    text = unicodedata.normalize("NFKC", str(value)).strip()
    year = _DOT_YEAR.fullmatch(text)
    if year:
        return year[1]
    if _LONGER_RUN.fullmatch(text):
        return "Longer run"
    return None


def _explicit_vintage(payload):
    """Use only a supplied release date, selected release option or dated dot-plot title."""
    if payload.get("vintage_date"):
        return date.fromisoformat(payload["vintage_date"]).isoformat()
    candidates = []
    for option in payload.get("selected", []):
        if isinstance(option, dict):
            option = " ".join(str(option.get(key) or "") for key in
                              ("label", "name", "id", "text", "value"))
        if isinstance(option, str) and re.search(
            r"dot\s*plot|projection|\bSEP\b|点阵图|點陣圖", option, re.I
        ):
            candidates.append(option)
    titles = [payload.get("title")]
    titles.extend(chart.get("title") for chart in payload.get("charts", []))
    titles.extend(payload.get("labels", []))
    for title in titles:
        if isinstance(title, str) and re.search(
            r"dot\s*plot|economic projections|点阵图|點陣圖", title, re.I
        ) and not re.search(r"data as of|updated|更新时间|更新時間", title, re.I):
            candidates.append(title)
    result = set()
    for candidate in candidates:
        # CME can localize just the month in an otherwise US-formatted caption.
        chinese_months = ("一月", "二月", "三月", "四月", "五月", "六月",
                          "七月", "八月", "九月", "十月", "十一月", "十二月")
        for month in range(12, 0, -1):
            candidate = candidate.replace(chinese_months[month - 1],
                                          date(2000, month, 1).strftime("%b"))
        # A publication month without a day is insufficient to identify a release date.
        match = re.search(
            r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}\b|"
            r"\b[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}\b|\d{4}年\d{1,2}月\d{1,2}日",
            candidate,
        )
        if match:
            for fmt in ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%B %d %Y", "%b %d %Y", "%Y年%m月%d日"):
                try:
                    result.add(datetime.strptime(match[0].replace(",", ""), fmt).date().isoformat())
                    break
                except ValueError:
                    continue
    return result.pop() if len(result) == 1 else None


def _chart_market_rates(charts, periods):
    """Use named futures series only; chart medians and participant dots are separate."""
    rates = {}
    for chart in charts or []:
        categories = chart.get("categories") or []
        for series in chart.get("series") or []:
            if not _MARKET_SERIES.search(str(series.get("name") or "")):
                continue
            for index, point in enumerate(series.get("data") or []):
                label = None
                if isinstance(point, dict):
                    x, value = point.get("x", index), point.get("y")
                    label = _period(point.get("category")) or _period(point.get("name"))
                elif isinstance(point, (list, tuple)) and len(point) >= 2:
                    x, value = point[:2]
                else:
                    x, value = index, point
                if value is None:
                    continue
                label = label or _period(x)
                if not label and isinstance(x, (int, float)) and int(x) == x and 0 <= x < len(categories):
                    label = _period(categories[int(x)])
                if label not in periods:
                    continue
                rate = _number(value)
                if label in rates and Decimal(rates[label]) != Decimal(rate):
                    raise ValueError(f"Conflicting futures rates for {label}")
                rates[label] = rate
    return rates


def parse_dot_plot(payload):
    """Parse the selected release's table. Unpopulated cells represent no participant."""
    vintage = _explicit_vintage(payload)
    dots = []
    periods = []
    for table in payload.get("tables", []):
        table = table.get("rows", []) if isinstance(table, dict) else table
        for i, header in enumerate(table):
            labels = [_period(cell) for cell in header[1:]]
            if not labels or not all(labels) or len(set(labels)) != len(labels):
                continue
            if not any(label.isdigit() for label in labels):
                continue
            seen_rates = set()
            observations = []
            for row in table[i + 1:]:
                if not row:
                    continue
                try:
                    # Dot-plot rates are in percentage points. Some locales use a
                    # decimal comma, e.g. 4,375 for a target of 4.375 percent.
                    rate_label = unicodedata.normalize("NFKC", str(row[0])).replace(",", ".")
                    rate = _number(rate_label)
                except ValueError:
                    continue  # Footer, section heading, or a chart legend.
                if len(row) != len(header):
                    raise ValueError(f"Dot row lost one or more period cells: {row!r}")
                if Decimal(rate) in seen_rates:
                    raise ValueError(f"Duplicate dot-plot rate: {rate}")
                seen_rates.add(Decimal(rate))
                for label, value in zip(labels, row[1:]):
                    count = _number(value, optional=True)
                    if count is None:
                        continue
                    if not re.fullmatch(r"\d+", count):
                        raise ValueError(f"Invalid participant count {value!r}")
                    if int(count):
                        observations.append(dict(vintage_date=vintage, projection_period=label,
                                                 rate_pct=rate, participant_count=int(count)))
            if observations:
                if dots:
                    raise ValueError("Multiple dot grids found; select a single release")
                dots, periods = observations, labels
            break
    if not dots:
        raise ValueError("No populated dot-plot distribution was found")
    market = _chart_market_rates(payload.get("charts"), periods)
    return {
        "dot_points": dots,
        "dot_market_implied": [dict(vintage_date=vintage, projection_period=p, rate_pct=market[p])
                               for p in periods if p in market],
        "dot_chart_images": _chart_image(payload.get("chart_image"), vintage),
    }


def _chart_image(image, vintage):
    """Keep the original encoded image; no rates or release dates are inferred from pixels."""
    if image is None:
        return []
    mime_type = str(image["mime_type"]).split(";", 1)[0].strip().lower()
    try:
        data = base64.b64decode(image["data_base64"], validate=True)
    except (binascii.Error, ValueError, TypeError) as exc:
        raise ValueError("Invalid base64 in dot chart image") from exc
    signatures = {
        "image/png": b"\x89PNG\r\n\x1a\n",
        "image/jpeg": b"\xff\xd8\xff",
        "image/gif": b"GIF8",
        "image/webp": b"RIFF",
    }
    signature = signatures.get(mime_type)
    if not signature or not data.startswith(signature):
        raise ValueError(f"Unexpected dot chart image format: {mime_type}")
    complete = {
        "image/png": data[12:16] == b"IHDR" and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"),
        "image/jpeg": data.endswith(b"\xff\xd9"),
        "image/gif": data.endswith(b";"),
        "image/webp": data[8:12] == b"WEBP" and int.from_bytes(data[4:8], "little") + 8 == len(data),
    }
    if not complete[mime_type]:
        raise ValueError(f"Incomplete dot chart image: {mime_type}")
    return [dict(vintage_date=vintage, mime_type=mime_type, image_bytes=data)]
