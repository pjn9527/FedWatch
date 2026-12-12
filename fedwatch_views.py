"""Read a specific FedWatch view after its postback has completed."""

import logging
from datetime import datetime, timezone

from fedwatch_dots import fetch_sofr, parse_dot_plot
from fedwatch_markets import parse_cvol, parse_probabilities
from fedwatch_rates import parse_rates


# The marker must identify the selected data, not a permanent navigation link.
VIEWS = {
    "conditional": ("Probabilities", "Conditional Meeting Probabilities"),
    "aggregated": ("Aggregated", "Aggregated Meeting Probabilities"),
    "sofr_watch": ("SOFR Watch", "Spread Between SOFR"),
    "cvol": ("CVOL", "CVOL Data delayed"),
    "dot_plot": ("Table", "Longer run"),
    "estr_watch": ("ESTR Watch", "Spread Between ESTR"),
}
DATASETS = ("current", *VIEWS, "sofr_daily")

READ_TABLES = r"""doc => {
    const visible = e => e.getClientRects().length > 0;
    const clean = s => (s || '').replace(/\s+/g, ' ').trim();
    const tables = Array.from(doc.querySelectorAll('table'))
        .filter(t => visible(t) && !t.querySelector('table'))
        .map(t => Array.from(t.rows, r => Array.from(r.cells, c => {
            const field = c.querySelector('select,input:not([type=hidden])');
            if (!field) return clean(c.innerText);
            if (field.tagName === 'SELECT') return clean(field.selectedOptions[0]?.textContent);
            return clean(field.value);
        }))).filter(t => t.some(r => r.some(Boolean)));
    const inputs = {};
    for (const field of doc.querySelectorAll('input:not([type=hidden]),select')) {
        if (!visible(field)) continue;
        const label = [field.getAttribute('aria-label'), field.title,
            ...Array.from(field.labels || [], l => l.innerText),
            field.previousElementSibling?.innerText, field.parentElement?.innerText]
            .map(clean).find(s => /spread between/i.test(s));
        if (label) inputs[label.match(/spread between[^:\n]*:?/i)[0]] = field.value;
    }
    const charts = Array.from(doc.ownerDocument.defaultView.Highcharts?.charts || [])
        .filter(c => c && visible(c.renderTo)).map(c => {
            const axis = c.xAxis[0];
            const categories = axis?.categories || axis?.names || [];
            return {
                title: clean(c.title?.textStr || c.options.title?.text),
                categories: Array.from(categories),
                series: c.series.filter(s => !s.options.isInternal).map(s => ({
                    name:s.name,
                    data: s.points.map(p => [
                        (axis?.options.type === 'datetime' && Number.isFinite(p.x)) ?
                            new Date(p.x).toISOString() :
                            categories[p.x] ?? p.name ?? p.category ?? p.x,
                        p.y ?? null
                    ])
                }))
            };
        });
    const text = doc.innerText || '';
    const asOf = text.match(/(?:\*\s*)?Data as of\s+([^\n\r]+?\b(?:CT|ET|UTC)\b)/i);
    return {tables, inputs, charts, source_as_of:asOf ? clean(asOf[1]) : null};
}"""


def open_view(page, frame, label, marker, dismiss_cookies):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    link = frame.get_by_role("link", name=label, exact=True)
    target = frame.get_by_text(marker, exact=False).filter(visible=True).first
    view_url = frame.url.partition("?")[0]

    def view_postback(request):
        return (request.method == "POST" and request.url.partition("?")[0] == view_url
                and request.frame == frame)

    # A slow postback gets the full render timeout. A missed click gets one
    # keyboard activation of the same menu link, even if an overlay covers it.
    try:
        with page.expect_request(view_postback, timeout=5_000):
            link.click(timeout=4_000)
    except PlaywrightTimeout:
        dismiss_cookies(page)
        if not target.is_visible():
            logging.info("未检测到 %s 切页请求，使用回车打开菜单链接。", label)
            link.press("Enter", timeout=12_000)
    target.wait_for(state="visible", timeout=45_000)


def read_view(page, dataset, find_in_tool, dismiss_cookies):
    label, marker = VIEWS[dataset]
    frame, _ = find_in_tool(page, lambda f: f.get_by_role("link", name=label, exact=True), label)
    open_view(page, frame, label, marker, dismiss_cookies)
    body = frame.locator("body")
    if dataset in ("sofr_watch", "estr_watch"):
        # Wait for this view's own futures table and both plotted data series.
        prefix = "SR3" if dataset == "sofr_watch" else "ESR"
        frame.wait_for_function(
            """prefix => [...document.querySelectorAll('table td')].some(c =>
                   c.getClientRects().length && c.innerText.trim().startsWith(prefix))
                && ['fixings','term structure'].every(title =>
                   (window.Highcharts?.charts || []).some(c => c && c.renderTo.getClientRects().length
                     && (c.title?.textStr || '').toLowerCase().includes(title)
                     && c.series.some(s => s.points.length)))""", arg=prefix, timeout=45_000)
    payload = body.evaluate(READ_TABLES)
    if dataset == "dot_plot":
        open_view(page, frame, "Chart", "Each shaded circle indicates", dismiss_cookies)
        # CME can render this plot as a raster with no numeric HTML series.
        plot = frame.locator("img:visible")
        frame.wait_for_function("""() => [...document.images].some(i =>
            i.complete && i.naturalWidth >= 400 && i.getBoundingClientRect().height >= 230)""",
            timeout=25_000)
        image = plot.evaluate_all("""imgs => {
            const i = imgs.find(e => e.complete && e.naturalWidth >= 400 &&
                e.getBoundingClientRect().height >= 230);
            return i ? {src:i.currentSrc || i.src, alt:i.alt, title:i.title} : null;
        }""")
        if not image:
            raise ValueError("点阵图图片未加载完成")
        img_bytes = frame.evaluate("""async src => {
            const signal = AbortSignal.timeout(20000);
            let response, data;
            try {
                response = await fetch(src, {credentials:'same-origin', signal});
                if (!response.ok) throw Error('Dot plot HTTP ' + response.status);
                data = new Uint8Array(await response.arrayBuffer());
            } catch (error) {
                if (signal.aborted) return null;
                throw error;
            }
            let binary = '';
            for(let i=0; i<data.length; i+=16384)
                binary += String.fromCharCode(...data.subarray(i,i+16384));
            return {mime_type:(response.headers.get('content-type') || '').split(';')[0],
                    data_base64:btoa(binary)};
        }""", image["src"])
        if img_bytes is None:
            raise TimeoutError("点阵图原图下载超过 20 秒")
        payload["chart_image"] = img_bytes
        payload["charts"] = body.evaluate(READ_TABLES)["charts"]
        payload["labels"] = [image["alt"], image["title"]]
    return payload


def parse_view(dataset, payload):
    if dataset in ("conditional", "aggregated"):
        return parse_probabilities(payload, dataset)
    if dataset in ("sofr_watch", "estr_watch"):
        return parse_rates(payload, dataset)
    if dataset == "cvol":
        return parse_cvol(payload)
    if dataset == "dot_plot":
        return parse_dot_plot(payload)
    raise ValueError(f"未知页面：{dataset}")


def read_daily():
    records = fetch_sofr()
    captured = datetime.now(timezone.utc).isoformat()
    return {"sofr_daily": records}, captured, max(r["effective_date"] for r in records)
