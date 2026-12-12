import argparse
import base64
import calendar
import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import date, datetime, timezone
from itertools import count
from pathlib import Path
from urllib.error import URLError

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout, sync_playwright
import fedwatch_auth as auth
import fedwatch_db as db
import fedwatch_views as views


ROOT = Path(__file__).resolve().parent
DATABASE = db.DATA_DIR / "FedWatch.sqlite3"
CURRENT_CSV = db.DATA_DIR / "FedWatch_Current.csv"
LOG_DIR = Path(os.environ.get("FEDWATCH_LOG_DIR") or ROOT / "logs").expanduser().resolve()
URL = "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool"
QUIK = "https://cmegroup-tools.quikstrike.net/"
DATASET_RETRY_DELAYS = (5, 15)

COOKIE_BANNERS = (
    "#onetrust-banner-sdk, #onetrust-pc-sdk, #consent_blackbar, "
    "#truste-consent-track, #truste-consent-content, #CybotCookiebotDialog, "
    ".truste_box_overlay, .osano-cm-dialog, [id*='cookie-banner' i], "
    "[class*='cookie-banner' i], [aria-label*='cookie' i]"
)
COOKIE_TEXT = re.compile(r"cookies?", re.I)

COOKIE_CHOICES = (
    (
        "拒绝可选 Cookie",
        "#onetrust-reject-all-handler",
        re.compile(
            r"^(?:(?:reject|decline)(?: all)?(?: (?:optional |non-essential )?cookies)?|"
            r"(?:necessary|required|essential)(?: cookies)? only|"
            r"only (?:necessary|essential)(?: cookies)?|"
            r"拒[绝絕](?:全部|所有)?(?:\s*cookies?)?|"
            r"仅(?:使用)?必要(?:的)?(?:\s*cookies?)?)$",
            re.I,
        ),
    ),
    (
        "接受 Cookie",
        "#onetrust-accept-btn-handler",
        re.compile(
            r"^(?:(?:i )?(?:accept|allow)(?: all)?(?: cookies)?|"
            r"(?:i )?agree(?: (?:and|&) (?:close|continue|proceed))?|"
            r"接受(?:全部|所有)?(?:\s*cookies?)?|"
            r"同意(?:全部|所有)?(?:\s*cookies?)?)$",
            re.I,
        ),
    ),
)


def dismiss_cookie_notice(page):
    for frame in page.frames:
        banner = frame.locator(COOKIE_BANNERS).or_(
            frame.locator("dialog, [role=dialog], [role=alertdialog], [aria-modal=true]")
            .filter(has_text=COOKIE_TEXT)
        )

        for choice, selector, label in COOKIE_CHOICES:
            button = (
                frame.locator(selector)
                .or_(banner.get_by_role("button", name=label))
                .or_(banner.get_by_role("link", name=label))
                .or_(
                    frame.get_by_role("button", name=label).and_(
                        frame.get_by_role("button", name=COOKIE_TEXT)
                    )
                )
                .filter(visible=True)
                .first
            )

            try:
                if button.is_visible():
                    button.click(timeout=3_000)
                    logging.info("已处理 Cookie 弹窗：%s", choice)
                    return True
            except Error as exc:
                if frame.is_detached() or "Execution context was destroyed" in str(exc):
                    break
                if not isinstance(exc, PlaywrightTimeout):
                    raise
                # 按钮可能在检查与点击之间消失，或仍被另一层遮挡。
                break

    return False


def dismiss_notices(page):
    closed = auth.dismiss_access_notice(page)
    # On FedWatch the pricing dialog covers OneTrust's Accept All Cookies button.
    return dismiss_cookie_notice(page) or closed


def save_failure(page, step, error):
    if any(auth.host_of(frame) in auth.SSO_HOSTS for frame in page.frames):
        logging.error("失败步骤：%s；当前是 CME 登录页面，请检查登录状态。", step)
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    folder = LOG_DIR / "diagnostics" / f"{stamp}-{os.getpid()}"
    folder.mkdir(parents=True)

    report = {
        "step": step,
        "error": str(error),
        "url": page.url.partition("?")[0],
        "frames": [],
    }

    try:
        page.screenshot(path=str(folder / "page.png"), timeout=4_000)
    except (Error, OSError) as exc:
        report["screenshot_error"] = str(exc)

    for frame in page.frames:
        item = {"url": frame.url.partition("?")[0]}
        try:
            item.update(
                frame.locator("html").evaluate(
                    r"""root => {
                        const visible = e => e.getClientRects().length &&
                            getComputedStyle(e).visibility !== 'hidden' &&
                            getComputedStyle(e).opacity !== '0';

                        const text = e => (
                            e.getAttribute('aria-label') || e.innerText ||
                            e.value || e.title || ''
                        ).replace(/\s+/g, ' ').trim();

                        const labels = (selector, size, limit, read = text) =>
                            [...new Set(
                                [...root.querySelectorAll(selector)]
                                    .filter(visible)
                                    .map(e => read(e).slice(0, size))
                                    .filter(Boolean)
                            )].slice(0, limit);

                        return {
                            title: root.ownerDocument.title,
                            dialogs: labels(
                                'dialog,[role=dialog],[role=alertdialog],[aria-modal=true],'
                                + '#onetrust-banner-sdk,#truste-consent-track,#consent_blackbar,'
                                + '[id*="cookie-banner" i],[class*="cookie-banner" i],'
                                + '.modal,[popover]',
                                700, 12,
                                e => (e.innerText || text(e)).replace(/\s+/g, ' ').trim()
                            ),
                            buttons: labels(
                                'button,[role=button],input[type=button],input[type=submit]',
                                100, 100
                            ),
                            links: labels('a[href]', 100, 80)
                        };
                    }""",
                    timeout=1_000,
                )
            )
        except Error as exc:
            item["read_error"] = str(exc)

        report["frames"].append(item)

    (folder / "page.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logging.error("失败步骤：%s；现场已保存到 %s", step, folder)


class CmeHttp2NavigationError(RuntimeError):
    """Chrome could not load the top-level CME document over HTTP/2."""


class CmeEntryUnavailable(RuntimeError):
    """Both transports failed to load the common CME entry page in this poll."""


def open_tool(page, *, state_path=None, interactive=False):
    def report(request, status):
        if request.url.startswith(QUIK):
            logging.info(
                "QuikStrike %s %s %s",
                request.resource_type,
                status,
                request.url.partition("?")[0],
            )

    page.context.on("request", lambda r: report(r, "开始请求"))
    page.context.on("response", lambda r: report(r.request, f"HTTP {r.status}"))
    page.context.on("requestfailed", lambda r: report(r, r.failure))

    goto_fedwatch(page)
    if state_path is not None:
        page = auth.authenticate(page, URL, state_path, dismiss_notices, interactive)
    wait_for_widget(page)
    return page


def reopen_tool(page, *, login):
    # Reuse the current browser session without re-registering listeners or submitting credentials.
    goto_fedwatch(page)
    if login:
        try:
            signed_in = auth.at_fedwatch(page.url, URL) and auth.account_status(
                page, dismiss_notices, wait_for_session=True)
        except PlaywrightTimeout:
            raise auth.CmeLoginError("重试时核实 CME 登录状态超时。") from None
        if not signed_in:
            raise auth.CmeLoginError("重试时未能确认 CME 登录状态，本轮停止读取 CME 数据。")
    wait_for_widget(page)


def goto_fedwatch(page):
    try:
        logging.info("打开 CME 首页（导航超时上限 90 秒）")
        response = page.goto(URL, wait_until="domcontentloaded", timeout=90_000)
    except Error as exc:
        if "net::ERR_HTTP2_PROTOCOL_ERROR" not in str(exc):
            raise
        raise CmeHttp2NavigationError(str(exc)) from exc
    if response is not None and response.ok:
        logging.info("CME 首页 HTTP %s，正在等待 FedWatch 组件", response.status)
    if response and not response.ok:
        raise RuntimeError(f"打开 CME 首页失败：{auth.host_of(response)} HTTP {response.status}")


def wait_for_widget(page):
    widget = (
        page.locator(
            'iframe[title*="FedWatch" i], iframe[src*="IntegratedFedWatchTool"], '
            'iframe[data-src*="IntegratedFedWatchTool"]'
        )
        .filter(visible=True)
        .first
    )

    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        dismiss_notices(page)

        if widget.count():
            widget.scroll_into_view_if_needed(timeout=5_000)
            break

        if any(frame.url.startswith(QUIK) for frame in page.frames):
            break

        page.evaluate(
            "window.scrollBy({top: window.innerHeight * 0.65, behavior: 'instant'})"
        )
        page.wait_for_timeout(400)
    else:
        raise TimeoutError("45 秒内没有找到 FedWatch 组件")


def find_in_tool(page, lookup, label):
    deadline = time.monotonic() + 45

    while time.monotonic() < deadline:
        dismiss_notices(page)

        for frame in page.frames:
            if not frame.url.startswith(QUIK):
                continue

            item = lookup(frame).filter(visible=True).first
            try:
                if item.count():
                    return frame, item
            except Error:
                if not frame.is_detached():
                    raise

        page.wait_for_timeout(300)

    raise TimeoutError(f"45 秒内没有找到 {label}")


def save_history(page):
    _, menu = find_in_tool(
        page,
        lambda f: f.get_by_text("Downloads", exact=True),
        "Downloads 菜单",
    )

    try:
        menu.click(timeout=10_000)
    except PlaywrightTimeout:
        if not dismiss_notices(page):
            raise
        menu.click(timeout=10_000)

    frame, _ = find_in_tool(
        page,
        lambda f: f.locator(
            'a[href*="AllMeetings.aspx" i], [onclick*="AllMeetings.aspx" i]'
        ),
        "全会议导出按钮",
    )

    status, body = frame.evaluate(
        """async () => {
            const r = await fetch("/User/Export/FedWatch/AllMeetings.aspx", {
                credentials: "same-origin",
                signal: AbortSignal.timeout(30000)
            });
            return [
                r.status,
                r.ok ? new Uint8Array(await r.arrayBuffer()).toBase64() : ""
            ];
        }"""
    )

    if status != 200:
        raise RuntimeError(f"历史导出返回 HTTP {status}")

    data = base64.b64decode(body, validate=True)
    first_line = data.partition(b"\n")[0].lower()
    if b"history for " not in first_line or b"fed meeting" not in first_line:
        raise ValueError("下载内容缺少全会议历史 CSV 表头")

    raw_dir = db.DATA_DIR / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    download_date = datetime.now(timezone.utc).date().isoformat()
    for n in count():
        suffix = f"-{n}" if n else ""
        path = raw_dir / f"FedWatch_AllMeetings_{download_date}{suffix}.csv"

        try:
            out = path.open("xb")
        except FileExistsError:
            continue

        try:
            with out:
                out.write(data)
        except OSError:
            path.unlink(missing_ok=True)
            raise

        logging.info("历史数据已保存 %s（%d 字节）", path, len(data))
        return


MISSING_VALUES = {"", "-", "–", "—", "n/a", "na"}
RATE_RANGE = r"(-?\d+)\s*[-–—]\s*(-?\d+)"


def page_date(value):
    value = english_months(value)
    for fmt in ("%d %b %Y", "%d %B %Y", "%b %d, %Y", "%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"无法识别 CME 日期：{value!r}")


def english_months(value):
    # QuikStrike 有时只本地化月份（如 "9 12月 2026"）。
    return re.sub(r"\b(1[0-2]|0?[1-9])月", lambda m: calendar.month_abbr[int(m[1])], value)


def summary_values(tables, labels):
    for table in tables:
        for header, values in zip(table, table[1:]):
            names = [" ".join(cell.lower().split()) for cell in header]
            if set(labels).issubset(names) and len(names) == len(values):
                return [values[names.index(label)].strip() for label in labels]
    raise ValueError(f"页面缺少完整字段：{', '.join(labels)}")


def page_number(value, *, percent=False, integer=False):
    if value.lower() in MISSING_VALUES:
        return None
    pattern = r"(-?\d+(?:,\d{3})*(?:\.\d+)?)"
    match = re.fullmatch(pattern + (r"\s*%" if percent else ""), value)
    if not match:
        raise ValueError(f"无法识别 CME 数值：{value!r}")
    number = match[1].replace(",", "")
    if percent and not 0 <= float(number) <= 100:
        raise ValueError(f"概率超出 0–100%：{value!r}")
    return int(number) if integer else number


def parse_current(info, rows, summary, chart_text):
    tables = (info, summary)
    meeting, contract, expires, price, volume, oi = summary_values(
        tables, ("meeting date", "contract", "expires", "mid price", "prior volume", "prior oi")
    )
    ease, unchanged, hike = summary_values(tables, ("ease", "no change", "hike"))
    extra = {
        "contract": None if contract.lower() in MISSING_VALUES else contract,
        "expires": None if expires.lower() in MISSING_VALUES else page_date(expires).isoformat(),
        "mid_price": page_number(price),
        "prior_volume": page_number(volume, integer=True),
        "prior_oi": page_number(oi, integer=True),
        "ease_pct": page_number(ease, percent=True),
        "no_change_pct": page_number(unchanged, percent=True),
        "hike_pct": page_number(hike, percent=True),
    }

    footer_text = rows[-1][0] if rows and rows[-1] else ""
    footer = re.fullmatch(r"\*?\s*Data as of\s+(.+)", footer_text, re.I)
    if not footer:
        raise ValueError("Current 概率表缺少 Data as of 时间")

    for i, header in enumerate(rows[:-1]):
        if any(re.match(r"^Now\b", col, re.I) for col in header):
            break
    else:
        raise ValueError("Current 概率表缺少 Now 列")

    # Target Rate 跨两行时，它不会出现在第二行的表头中。
    offset = 0 if not header[0] or "target rate" in header[0].lower() else 1
    indices = {}
    for j, col in enumerate(header):
        if re.match(r"^Now\b", col, re.I):
            indices["now"] = j + offset
            continue
        period = re.fullmatch(r"1\s*(day|week|month)\s*(.*)", col, re.I | re.S)
        if period:
            key = "one_" + period[1].lower()
            date_text = period[2].strip()
            extra[key + "_date"] = (
                None if date_text.lower() in MISSING_VALUES else page_date(date_text).isoformat()
            )
            indices[key] = j + offset

    periods = ("now", "one_day", "one_week", "one_month")
    if any(key not in indices for key in periods):
        raise ValueError(f"概率表缺少 Now / 1 Day / 1 Week / 1 Month 列：{header!r}")

    current = re.search(r"current\s+target\s+rate\s+is\s+" + RATE_RANGE, chart_text or "", re.I)
    current_band = tuple(map(int, current.groups())) if current else None
    bands = {}
    for row in rows[i + 1:-1]:
        if len(row) != len(header) + offset:
            raise ValueError(f"Current 表头与数据列数不一致：{row!r}")
        bounds = re.fullmatch(RATE_RANGE + r"(?:\s*(\(Current\)))?", row[0], re.I)
        if not bounds:
            raise ValueError(f"无法识别目标区间：{row[0]!r}")
        band = (int(bounds[1]), int(bounds[2]))
        if band[0] >= band[1] or band in bands:
            raise ValueError(f"区间异常或重复：{band}")
        if bounds[3]:
            if current_band and band != current_band:
                raise ValueError(f"当前目标区间不一致：{band}、{current_band}")
            current_band = band
        bands[band] = tuple(page_number(row[indices[p]], percent=True) for p in periods)

    if not any(values[0] is not None for values in bands.values()):
        raise ValueError("所有 Now 概率均为空")
    for j, key in enumerate(periods[1:], start=1):
        if extra[key + "_date"] is None and any(v[j] is not None for v in bands.values()):
            raise ValueError(f"概率表 {key} 列有数据但缺少对照日期")
    if current_band is None or current_band[0] >= current_band[1]:
        raise ValueError("无法识别页面标注的当前目标利率区间")
    extra["current_lower_bps"], extra["current_upper_bps"] = current_band
    return page_date(meeting), english_months(footer[1]), extra, bands


def read_current(page, expected):
    frame, table = find_in_tool(
        page,
        lambda f: (
            f.locator("table.grid-thm")
            .filter(has_text="Target Rate (bps)")
            .filter(has_text="Data as of")
        ),
        "Current 概率表",
    )

    frame.locator("table.grid-thm:visible").filter(
        has_text="Meeting Information"
    ).first.wait_for()
    table.scroll_into_view_if_needed()

    # 同一次 DOM 读取包含合约信息、方向概率、图中当前利率和带日期的各档概率。
    info, rows, summary, chart_text = table.evaluate(
        r"""p => {
            const doc = p.ownerDocument;
            const read = t => Array.from(t.rows, r => Array.from(r.cells,
                c => c.innerText.replace(/\s+/g, " ").trim()));
            const tables = Array.from(doc.querySelectorAll("table"))
                .filter(t => t.getClientRects().length && !t.querySelector("table"))
                .map(read);
            const hasLabel = (rows, label) => rows.some(row =>
                row.some(cell => cell.toLowerCase() === label));
            const info = tables.find(t => hasLabel(t, "contract") && hasLabel(t, "prior oi"));
            const summary = tables.find(t => hasLabel(t, "ease") && hasLabel(t, "hike"));
            const subtitles = [...doc.querySelectorAll(".highcharts-subtitle,svg text")]
                .filter(e => e.getClientRects().length)
                .map(e => e.textContent).filter(t => /current\s+target\s+rate/i.test(t));
            return [info || [], read(p), summary || [], subtitles.join(" ")];
        }"""
    )

    captured = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return current_records(info, rows, summary, chart_text, expected, captured)


def current_records(info, rows, summary, chart_text, expected, captured):
    meeting, as_of, extra, bands = parse_current(info, rows, summary, chart_text)

    if expected and meeting != expected:
        raise ValueError(f"页面会议是 {meeting}，预期是 {expected}，已取消写入")

    return [
        dict(extra, meeting_date=meeting.isoformat(), lower_bps=lo, upper_bps=hi,
             probability_pct=now, source_as_of_ct=as_of, captured_at_utc=captured,
             one_day_pct=day, one_week_pct=week, one_month_pct=month)
        for (lo, hi), (now, day, week, month) in bands.items()
    ]


def record_current_poll(run_id, records):
    db.finish_run(DATABASE, run_id, records)
    first = records[0]
    logging.info("SQLite 已保存 #%s | 会议 %s | CME %s | 采集 %s | %d 档",
                 run_id, first["meeting_date"], first["source_as_of_ct"],
                 first["captured_at_utc"], len(records))
    try:
        db.export_csv(DATABASE, CURRENT_CSV)
    except (OSError, sqlite3.Error) as exc:
        raise RuntimeError(f"快照已写入 SQLite，CSV 导出失败：{exc}") from exc
    for row in records:
        p = row["probability_pct"]
        print(f"{row['lower_bps']}–{row['upper_bps']} bp  {p + '%' if p is not None else '空白'}")


@contextmanager
def cme_page(pw, headless, locale=None, login=False):
    with (auth.locked_session() if login else nullcontext(None)) as state_path:
        with open_browser_page(pw, headless, locale, state_path) as page:
            yield page


@contextmanager
def open_browser_page(pw, headless, locale, state_path):
    # Retry only the initial navigation, before collecting or writing any data.
    page_options = {"locale": locale} if locale else {}
    if state_path is not None:
        page_options["storage_state"] = (
            auth.read_state(state_path) or auth.read_state(state_path.with_suffix(".pending"))
        )
        page_options["locale"] = "en-US"
    for disable_http2 in ((False, True) if headless else (False,)):
        options = {"args": ["--disable-http2"]} if disable_http2 else {}
        browser = pw.chromium.launch(channel="chrome", headless=headless, **options)
        try:
            context = browser.new_context(**page_options)
            page = context.new_page()

            def log_page_error(error):
                logging.warning("页面 JS 错误 %s", error)

            if state_path is None:
                page.on("pageerror", log_page_error)
            try:
                page = open_tool(page, state_path=state_path, interactive=not headless and sys.stdin.isatty())
            except auth.CmeLoginError:
                raise
            except Exception as exc:
                if isinstance(exc, CmeHttp2NavigationError) and headless and not disable_http2:
                    logging.warning("CME 首页 HTTP/2 导航失败，关闭当前 Chrome 后禁用 HTTP/2 重试一次：%s", exc)
                    continue
                try:
                    save_failure(page, "打开 CME 页面并定位 FedWatch 组件", exc)
                except (Error, OSError, ValueError) as diagnostic_error:
                    logging.warning("无法保存导航失败现场：%s", diagnostic_error)
                if disable_http2 and (
                    isinstance(exc, CmeHttp2NavigationError)
                    or str(exc).startswith(f"Page.goto: net::ERR_EMPTY_RESPONSE at {URL}")
                ):
                    raise CmeEntryUnavailable(f"CME 首页两次导航均失败：{exc}") from exc
                raise
            if state_path is not None:
                page.on("pageerror", log_page_error)
            yield page
            return
        finally:
            browser.close()


def read_dataset_once(dataset, page, args):
    if dataset == "sofr_daily":
        return views.read_daily()
    if dataset == "current":
        records = read_current(page, args.expect_meeting)
        return records, records[0]["captured_at_utc"], records[0]["source_as_of_ct"]
    payload = views.read_view(page, dataset, find_in_tool, dismiss_notices)
    captured = datetime.now(timezone.utc).isoformat()
    return views.parse_view(dataset, payload), captured, payload.get("source_as_of")


def read_with_retries(dataset, page, args):
    """Retry reads within a single run, before any SQLite or CSV write."""
    attempts = len(DATASET_RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        try:
            if attempt > 1 and dataset != "sofr_daily":
                reopen_tool(page, login=getattr(args, "login", False))
            result = read_dataset_once(dataset, page, args)
        except (PlaywrightTimeout, TimeoutError, URLError) as exc:
            # urllib wraps connection timeouts in URLError, as well as non-timeout failures.
            if isinstance(exc, URLError) and not isinstance(exc.reason, TimeoutError):
                raise
            if attempt == attempts:
                logging.warning("%s 第 %d/%d 次读取超时，已用完重试次数。", dataset, attempt, attempts)
                raise
            delay = DATASET_RETRY_DELAYS[attempt - 1]
            logging.warning("%s 第 %d/%d 次读取超时，%d 秒后重试。%s",
                            dataset, attempt, attempts, delay, str(exc).partition("\n")[0])
            time.sleep(delay)
        else:
            if attempt > 1:
                logging.info("%s 第 %d/%d 次读取成功。", dataset, attempt, attempts)
            return result


def collect(args, run_id):
    with sync_playwright() as pw:
        with cme_page(pw, args.headless, "en-US" if args.current_only else None, args.login) as page:
            step = "打开 CME 页面并定位 FedWatch 组件"
            try:
                if args.current_only:
                    step = "读取并保存 Current 快照"
                    records, _, _ = read_with_retries("current", page, args)
                    record_current_poll(run_id, records)
                    if not args.headless and sys.stdin.isatty():
                        input("请对照浏览器里的 Now 列，按回车关闭 Chrome…")
                else:
                    step = "打开 Downloads 并导出全会议历史 CSV"
                    save_history(page)
            except (Error, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                try:
                    save_failure(page, step, exc)
                except (Error, OSError, ValueError) as diagnostic_error:
                    logging.warning("现场保存失败：%s", diagnostic_error)
                raise


def run_dataset(dataset, read, origin="poll"):
    run_id = db.start_run(DATABASE, origin=origin, dataset=dataset)
    logging.info("开始采集 #%d | %s", run_id, dataset)
    try:
        parsed, captured, source = read()
        if dataset == "current":
            record_current_poll(run_id, parsed)
        else:
            db.finish_dataset(DATABASE, run_id, dataset, parsed, captured, source)
            logging.info("SQLite 已保存 #%s | %s | %s | %s", run_id, dataset, captured,
                         ", ".join(f"{table}={len(rows)}" for table, rows in parsed.items()))
    except (Exception, KeyboardInterrupt) as exc:
        db.fail_run(DATABASE, run_id, str(exc) or type(exc).__name__)
        raise
    return run_id


def collect_datasets(datasets, args):
    if "current" in datasets:
        db.import_history(DATABASE, CURRENT_CSV, only_if_empty=True)
    failures = []
    with ExitStack() as stack:
        pw = None
        page = None
        entry_failure = None

        def read(dataset):
            nonlocal page, pw, entry_failure
            if dataset == "sofr_daily":
                return read_with_retries(dataset, None, args)
            if entry_failure is not None:
                raise RuntimeError(f"本轮跳过 {dataset} 的页面请求：{entry_failure}")
            try:
                if page is None:
                    if pw is None:
                        pw = stack.enter_context(sync_playwright())
                    page = stack.enter_context(cme_page(pw, args.headless, locale="en-US",
                                                        login=getattr(args, "login", False)))
                return read_with_retries(dataset, page, args)
            except (CmeEntryUnavailable, auth.CmeLoginError) as exc:
                entry_failure = str(exc).splitlines()[0]
                raise

        for dataset in datasets:
            try:
                run_dataset(dataset, lambda: read(dataset))
            except Exception as exc:
                logging.error("%s 采集失败：%s", dataset, exc)
                failures.append(dataset)
                if page is not None and entry_failure is None and dataset != "sofr_daily":
                    try:
                        save_failure(page, dataset, exc)
                    except (Error, OSError, ValueError) as diag:
                        logging.warning("现场保存失败：%s", diag)
    return int(bool(failures))


def main():
    parser = argparse.ArgumentParser(description="采集 CME FedWatch 历史或 Current 快照")
    parser.add_argument("--current-only", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--login", action="store_true",
                        help="使用 CME 账户采集；复用专用会话，过期时尝试登录")
    parser.add_argument("--expect-meeting", type=date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("--dataset", choices=(*views.DATASETS, "all"),
                        help="采集指定数据集；all 在一次浏览器会话中依次采集全部数据集")
    args = parser.parse_args()

    if args.dataset and args.current_only:
        parser.error("--dataset 和 --current-only 只能选一个")
    if args.expect_meeting and not (args.current_only or args.dataset in ("all", "current")):
        parser.error("--expect-meeting 需要选择 Current 采集")

    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(LOG_DIR / "fedwatch_open.log", encoding="utf-8"),
        ],
    )

    if args.dataset:
        datasets = views.DATASETS if args.dataset == "all" else (args.dataset,)
        return collect_datasets(datasets, args)
    run_id = None
    if args.current_only:
        imported = db.import_history(DATABASE, CURRENT_CSV, only_if_empty=True)
        if imported:
            logging.info("已从 Current CSV 导入 %d 次历史采集", imported)
        run_id = db.start_run(DATABASE)
    try:
        collect(args, run_id)
    except (Exception, KeyboardInterrupt) as exc:
        if run_id is not None:
            db.fail_run(DATABASE, run_id, str(exc) or type(exc).__name__)
        raise
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Error, OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        logging.error("采集失败：%s", exc)
        sys.exit(1)
