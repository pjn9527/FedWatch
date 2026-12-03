"""Parse the visible FedWatch probability matrices and CVOL dashboard tables."""

import re
from datetime import datetime


_MISSING = {"", "-", "–", "—", "n/a", "na"}
_RATE_BAND = re.compile(r"(-?\d+)\s*[-–—]\s*(-?\d+)(?:\s*\(current\))?", re.I)
_ZQ_SYMBOL = re.compile(r"ZQ[FGHJKMNQUVXZ]\d{1,4}", re.I)
_CVOL_HEADERS = ("product", "symbol", "cvol", "chg", "future", "chg")


def _cell(value):
    return " ".join(str(value).split()) if value is not None else ""


def _number(value, *, probability=False):
    if value.lower() in _MISSING:
        return None
    value = value.replace("−", "-")
    pattern = r"([+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?)"
    if probability:
        pattern += r"\s*%"
    match = re.fullmatch(pattern, value)
    if not match:
        raise ValueError(f"无法识别数值：{value!r}")
    number = float(match[1].replace(",", ""))
    if probability and not 0 <= number <= 100:
        raise ValueError(f"概率超出 0–100%：{value}")
    return number


def _meeting_date(value):
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%m/%d/%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"无法识别会议日期：{value!r}")


def _tables(payload):
    tables = payload.get("tables")
    if not tables:
        raise ValueError("页面没有可读取的表格")
    for table in tables:
        yield [[_cell(cell) for cell in row] for row in table]


def _nonempty(row):
    return [cell for cell in row if cell]


def _has_title(table, title):
    return any(" ".join(_nonempty(row)).casefold() == title.casefold() for row in table)


def _read_matrix(table, method):
    header_index = next((i for i, row in enumerate(table)
                         if row and row[0].casefold() == "meeting date"), None)
    if header_index is None:
        raise ValueError("会议概率表缺少 Meeting Date")
    ranges = []
    for label in table[header_index][1:]:
        match = _RATE_BAND.fullmatch(label)
        if not match:
            raise ValueError(f"无法识别目标利率区间：{label!r}")
        band = tuple(map(int, match.groups()))
        if band[0] >= band[1] or band in ranges:
            raise ValueError(f"目标利率区间顺序错误或重复：{label}")
        ranges.append(band)
    if not ranges:
        raise ValueError("会议概率表没有目标利率列")
    records = []
    meetings = set()
    for row in table[header_index + 1:]:
        if not any(row) or (len(row) == 1 and re.match(r"(?:\*|data as of\b)", row[0], re.I)):
            continue
        if len(row) != len(ranges) + 1:
            raise ValueError(f"会议概率行宽与表头不符：{row!r}")
        meeting = _meeting_date(row[0])
        if meeting in meetings:
            raise ValueError(f"会议日期重复：{meeting}")
        meetings.add(meeting)
        for (lower, upper), value in zip(ranges, row[1:]):
            records.append(dict(method=method, meeting_date=meeting, lower_bps=lower,
                                upper_bps=upper, probability_pct=_number(value, probability=True)))
    if not any(record["probability_pct"] is not None for record in records):
        raise ValueError("会议概率表没有概率数据")
    return records


def _read_futures(table, method):
    for i, names in enumerate(table[:-1]):
        if not names or not all(_ZQ_SYMBOL.fullmatch(name) for name in names):
            continue
        prices = table[i + 1]
        if len(names) != len(prices) or len({name.upper() for name in names}) != len(names):
            raise ValueError("ZQ 合约重复或价格行与合约行不匹配")
        records = [dict(method=method, contract=name.upper(), price=_number(value))
                   for name, value in zip(names, prices)]
        if not any(record["price"] is not None for record in records):
            raise ValueError("ZQ 合约报价全部为空")
        return records
    raise ValueError("找不到 Fed Fund Futures 的 ZQ 合约表头")


def parse_probabilities(payload, method):
    """Return the explicitly titled Conditional or Aggregated table and its futures strip."""
    method = method.casefold()
    if method not in {"conditional", "aggregated"}:
        raise ValueError(f"未知概率类型：{method}")
    matrix_title = f"CME FedWatch Tool - {method} Meeting Probabilities"
    matrices, futures = [], []
    for table in _tables(payload):
        if _has_title(table, matrix_title):
            matrices.append(table)
        if _has_title(table, "Fed Fund Futures"):
            futures.append(table)
    if len(matrices) != 1 or len(futures) != 1:
        raise ValueError(f"{method} 页面缺少唯一的会议概率表或 Fed Fund Futures 表")
    return {"meeting_probabilities": _read_matrix(matrices[0], method),
            "fed_funds_quotes": _read_futures(futures[0], method)}


def _cvol_header(row):
    return tuple(cell.lower().rstrip("*").strip() for cell in row) == _CVOL_HEADERS


def _category(row):
    labels = _nonempty(row)
    label = " ".join(labels)
    return re.sub(r"\s*chart these products\b.*$", "", label, flags=re.I).strip()


def parse_cvol(payload):
    """Read each category's quoted products using the visible six-column layout."""
    records = []
    seen = set()
    for table in _tables(payload):
        header = next((i for i, row in enumerate(table) if _cvol_header(row)), None)
        if header is None:
            continue
        category = _category(table[header - 1]) or None if header > 0 else None
        for i in range(header + 1, len(table)):
            row = table[i]
            if _cvol_header(row):
                continue
            if not any(row):
                continue
            if len(row) < 6 and (i + 1 < len(table) and _cvol_header(table[i + 1])
                                 or "chart these products" in " ".join(row).lower()):
                category = _category(row) or None
                continue
            if len(row) == 1 and re.match(r"(?:\*|data (?:as of|delayed)\b)", row[0], re.I):
                continue
            if len(row) != 6 or not row[0] or not row[1]:
                raise ValueError(f"无法识别 CVOL 报价行：{row!r}")
            product, symbol = row[:2]
            key = (category, symbol)
            if key in seen:
                raise ValueError(f"CVOL 产品重复：{key!r}")
            seen.add(key)
            vol, vol_chg, price, price_chg = map(_number, row[2:])
            records.append(dict(category=category, product=product, symbol=symbol, cvol=vol,
                                cvol_change=vol_chg, futures_price=price, futures_change=price_chg))
    if not records:
        raise ValueError("页面缺少包含产品报价的 CVOL 表格")
    return {"cvol_quotes": records}
