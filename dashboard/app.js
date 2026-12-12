"use strict";

const byId = id => document.getElementById(id);
const percent = value => value === null || value === undefined ? "—" :
  value.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 4});
const bandName = band => band.map(bp => (bp / 100).toFixed(2)).join("–");
const clock = new Intl.DateTimeFormat("en-GB", {timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
const embeddedData = byId("report-data");
const report = embeddedData ? JSON.parse(embeddedData.textContent) : null;
document.body.classList.toggle("embedded", new URLSearchParams(location.search).get("embed") === "1");
const linePatterns = [
  {border: "dotted", dash: [2, 4]}, {border: "solid", dash: []}, {border: "dashed", dash: [6, 4]}
];
function bandColor(index, lightness = 70.2, alpha = 1) {
  // A golden-angle hue step separates neighboring bands, regardless of their probability rank.
  const hue = (207 + index * 222.5) % 360;
  return "hsl(" + hue + " 65% " + lightness + "% / " + alpha + ")";
}
const signed = value => (value > 0 ? "+" : value < 0 ? "−" : "") + percent(Math.abs(value));
const statuses = {success: "成功", failed: "失败", running: "进行中"};
const datasets = {
  current: "FedWatch Current", conditional: "Conditional 会议概率", aggregated: "Aggregated 会议概率",
  sofr_watch: "SOFR Watch", cvol: "CVOL 波动率", dot_plot: "美联储点阵图", estr_watch: "€STR Watch", sofr_daily: "纽约联储每日 SOFR"
};
const tableNames = {
  rate_snapshots: "利率区间", meeting_probabilities: "会议概率", fed_funds_quotes: "期货报价",
  watch_meetings: "会议", watch_futures: "期货", watch_fixings: "定盘利率", watch_term_curve: "期限结构",
  cvol_quotes: "波动率报价", dot_points: "官员人数", dot_market_implied: "市场隐含利率", sofr_daily: "公布日利率"
};
const fields = {
  meeting_date:"会议日期", lower_bps:"区间下限（bp）", upper_bps:"区间上限（bp）", probability_pct:"概率（%）",
  source_as_of_ct:"CME 更新时间", captured_at_utc:"采集时间（UTC）", contract:"合约", expires:"到期日",
  mid_price:"中间价", prior_volume:"前期成交量", prior_oi:"前期持仓量", current_lower_bps:"当前下限（bp）",
  current_upper_bps:"当前上限（bp）", ease_pct:"降息概率（%）", no_change_pct:"维持概率（%）", hike_pct:"加息概率（%）",
  one_day_date:"前一日日期", one_day_pct:"前一日（%）", one_week_date:"前一周日期", one_week_pct:"前一周（%）",
  one_month_date:"前一月日期", one_month_pct:"前一月（%）", method:"口径", price:"价格",
  vintage_date:"预测发布日期", projection_period:"预测期间", rate_pct:"利率（%）", participant_count:"官员人数",
  effective_date:"生效日期", volume_billions_usd:"成交额（十亿美元）", percentile_1_pct:"第 1 百分位（%）",
  percentile_25_pct:"第 25 百分位（%）", percentile_75_pct:"第 75 百分位（%）", percentile_99_pct:"第 99 百分位（%）",
  revision_indicator:"修订标记", category:"类别", product:"产品", symbol:"代码", cvol:"CVOL",
  cvol_change:"CVOL 变动", futures_price:"期货价格", futures_change:"期货变动",
  change_bps:"利率调整（bp）", target_lower_bps:"目标下限（bp）", target_upper_bps:"目标上限（bp）",
  target_rate_bps:"目标利率（bp）", spread_displayed:"页面利差", source_fields_json:"来源字段",
  contract_month:"合约月份", current_price:"当前价", implied_settlement_price:"预测结算价", difference:"差值",
  series:"序列", x:"日期或期限", value:"数值"
};

let catalog = {raw: [], databases: []};
let historyData = null, selected = 0, period = "90", chartType = "trend", chartLayout = null, histSeq = 0;
let runs = [], activity = [], tables = [], tableIndex = 0, pageIndex = 0, logScope = "run";
let currentBands = {};
let daysSeq = 0, snapshotSeq = 0, logSeq = 0;
let activeView, catalogRequest;
const dashboardTitle = document.title;

function node(tag, text, cls) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function options(id, pairs, preferred) {
  const el = byId(id);
  el.replaceChildren(...pairs.map(([value, label]) => new Option(label, value)));
  if (preferred !== undefined && pairs.some(([v]) => String(v) === String(preferred))) el.value = preferred;
  el.disabled = !pairs.length;
}
function notice(text = "") {
  byId("feedback").textContent = text;
  byId("feedback").hidden = !text;
}
function storedData(route, params) {
  const snapshot = report.snapshot;
  if (route === "catalog") return {raw: Object.keys(report.histories), databases: snapshot?.runs.length ? ["archive"] : []};
  if (route === "history") {
    const {dates, meetings} = report.histories[params.file];
    return {dates, meetings: meetings.map(m => ({...m, rows: m.rows.map(packed => {
      const row = Array(m.bands.length).fill(null);
      for (let j = 1; j < packed.length; j++) row[packed[0] + j - 1] = packed[j];
      return row;
    })}))};
  }
  if (route === "runs") {
    const days = [...new Set(snapshot.runs.map(r => r.day))];
    const day = params.day || days[0];
    const activity = snapshot.runs.filter(r => r.day === day);
    const runs = activity.filter(r => r.dataset === params.dataset), currentBands = {};
    if (params.dataset === "current") {
      for (const r of runs.filter(r => r.status === "success")) {
        const block = snapshot.details[r.run_id]?.tables.map(i => snapshot.blocks[i]).find(t => t.name === "rate_snapshots");
        if (block) currentBands[r.run_id] = snapshotCharts.records(block).map(row =>
          [row.meeting_date, row.lower_bps, row.upper_bps, row.probability_pct]);
      }
    }
    return {days, day, activity, runs, currentBands};
  }
  if (route === "snapshot") {
    const detail = snapshot.details[params.run];
    return {tables: detail.tables.map(i => snapshot.blocks[i]), image: snapshot.images[detail.image] ?? null};
  }
  throw Error("无法读取这类静态记录");
}
async function api(route, params = {}) {
  if (report) return storedData(route, params);
  const response = await fetch("./api/" + route + "?" + new URLSearchParams(params), {cache: "no-store"});
  const result = await response.json();
  if (!response.ok) throw Error(result.error || "读取失败");
  return result;
}
function pressed(container, attr, active) {
  byId(container).querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset[attr] === active)));
}
function showView(view) {
  activeView = view;
  for (const name of ["snapshot", "history", "guide"]) {
    byId(name).hidden = name !== view;
    const link = byId("nav-" + name);
    if (name === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  byId("source-path").hidden = byId("mode-label").hidden = view === "guide";
  document.title = view === "guide" ? "读图指南 · FedWatch" : dashboardTitle;
  notice();
}

async function loadHistory() {
  const seq = ++histSeq;
  historyData = null;
  chartLayout = null;
  byId("history-data").hidden = byId("all-bands").hidden = true;
  options("meeting", []); options("observation", []);
  byId("source-path").textContent = "";
  const file = byId("archive").value;
  if (!file) { notice("当前数据中没有 AllMeetings 日频历史。"); return; }
  try {
    const data = await api("history", {file});
    if (seq !== histSeq) return;
    historyData = data;
    options("meeting", data.meetings.map((m, i) => [i, m.date]));
    options("observation", data.dates.map((d, i) => [i, d]).reverse());
    selected = data.dates.length - 1;
    if (activeView === "history") { notice(); renderHistory(); }
  } catch (e) { if (seq === histSeq && activeView === "history") notice(e.message); }
}
function windowStart() {
  const dates = historyData.dates;
  if (period === "all") return 0;
  const last = Date.parse(dates[dates.length - 1] + "T00:00:00Z");
  const threshold = new Date(last - (Number(period) - 1) * 86400000).toISOString().slice(0, 10);
  return dates.findIndex(d => d >= threshold);
}
function renderHistory() {
  const {dates, meetings} = historyData;
  const m = meetings[Number(byId("meeting").value)], values = m.rows[selected];
  const previous = selected ? m.rows[selected - 1] : Array(m.bands.length).fill(null);
  const start = windowStart();
  byId("history-data").hidden = byId("all-bands").hidden = false;
  byId("observation").value = selected;
  byId("source-path").textContent = byId("archive").value.split("/").at(-1);
  byId("history-meta").textContent = "CME AllMeetings · " + meetings.length + " 场会议 · 日频历史截至 " + dates.at(-1);
  byId("focus-day").textContent = dates[selected];
  byId("focus-day").dateTime = dates[selected];
  byId("window-label").textContent = dates[start] + " 至 " + dates.at(-1) + " · " + (dates.length - start) + " 个观测日";
  byId("tip").hidden = true;
  pressed("window", "range", period);
  pressed("chart-mode", "chart", chartType);
  const ranked = values.map((value, i) => ({value, i})).filter(r => r.value > 0).sort((a,b) => b.value - a.value);
  const lead = byId("leader"), bars = byId("bars");
  lead.replaceChildren(); bars.replaceChildren();
  if (ranked.length) {
    const first = ranked[0], highest = node("div", undefined, "lead");
    const names = ranked.filter(r => r.value === first.value).map(r => bandName(m.bands[r.i]) + "%");
    const value = node("div", undefined, "value");
    value.append(node("b", first.value.toFixed(2)), node("span", "%", "unit"));
    highest.append(node("p", names.join("、") + (names.length > 1 ? " · 并列最高" : " · 概率最高"), "band-name"), value);
    if (previous[first.i] !== null) {
      const change = first.value - previous[first.i], delta = node("div", undefined, "delta");
      delta.append(node("strong", (change > 0 ? "+" : change < 0 ? "−" : "") + Math.abs(change).toFixed(2) + " 个百分点", change < 0 ? "down" : ""),
        node("span", "较 " + dates[selected - 1].slice(5)));
      highest.append(delta);
    }
    lead.append(highest);
    bars.append(node("h3", "当日非零概率分布"));
    for (const {value, i} of ranked) {
      const row = node("div", undefined, "bar-row"), label = node("div", undefined, "bar-label");
      label.append(node("span", bandName(m.bands[i]) + "%"), node("strong", value < 0.005 ? "<0.01%" : value.toFixed(2) + "%"));
      const track = node("div", undefined, "bar-track"), fill = node("div", undefined, "bar-fill");
      fill.style.width = value + "%";
      fill.style.backgroundColor = bandColor(i, 39);
      track.append(fill); row.append(label, track); bars.append(row);
    }
  } else {
    lead.append(node("p", values.some(p => p !== null) ? "该日已报告的区间概率均为零。" : "来源未提供这一天的会议概率。", "empty"));
  }
  const rows = [];
  for (const [i, band] of m.bands.entries()) {
    if (!byId("show-all").checked && !(values[i] > 0 || previous[i] > 0)) continue;
    const tr = node("tr"), delta = values[i] === null || previous[i] === null ? null : values[i] - previous[i];
    tr.append(node("td", bandName(band) + "%"), node("td", values[i] === null ? "—" : percent(values[i]) + "%", "numeric"),
      node("td", previous[i] === null ? "—" : percent(previous[i]) + "%", "numeric"),
      node("td", delta === null ? "—" : signed(delta), delta > 0 ? "change-positive" : delta < 0 ? "change-negative" : ""));
    rows.push(tr);
  }
  byId("band-count").textContent = "显示 " + rows.length + " / " + m.bands.length + " 档" +
    (selected ? " · 对比 " + dates[selected - 1] : " · 首个观测日");
  if (!rows.length) {
    const tr = node("tr"), td = node("td", "没有非零区间。勾选“显示全部区间”可查看源文件中的数值和空值。");
    td.colSpan = 4; tr.append(td); rows.push(tr);
  }
  byId("band-table").replaceChildren(...rows);
  const series = ranked.map(r => r.i);
  const key = byId("chart-key"); key.replaceChildren();
  if (chartType === "trend") {
    byId("heat-heading").textContent = "目标区间概率走势";
    series.forEach(b => {
      const label = node("span", undefined, "series-key"), mark = node("i");
      mark.style.borderTopColor = bandColor(b);
      mark.style.borderTopStyle = linePatterns[b % linePatterns.length].border;
      label.append(mark, bandName(m.bands[b]) + "%"); key.append(label);
    });
    byId("chart-note").textContent = "所选观测日 · " + series.length + " 档非零区间";
  } else {
    byId("heat-heading").textContent = "目标区间概率热力图";
    key.append("概率", node("span", "0%"), node("i", undefined, "ramp"), node("span", "100%"), node("i", undefined, "missing"), "来源留空");
    byId("chart-note").textContent = "所选时段内出现过非零概率的区间";
  }
  paintChart(m, series);
}

const heatPalette = [[41,64,80],[44,97,99],[62,136,125],[112,188,159],[184,241,213]];
const heatColors = Array.from({length:101}, (_, p) => {
  const j = Math.min(3, Math.floor(p / 25)), fraction = p / 25 - j;
  return "rgb(" + heatPalette[j].map((a,k) => Math.round(a + (heatPalette[j + 1][k] - a) * fraction)).join(",") + ")";
});
function paintChart(m, series) {
  const canvas = byId("heat"), w = canvas.parentElement.clientWidth;
  if (w < 50) return;
  const dates = historyData.dates, first = windowStart(), count = dates.length - first;
  const trend = chartType === "trend";
  const visible = trend ? series : m.bands.map((_, i) => i).filter(i => m.rows.slice(first).some(row => row[i] > 0)).reverse();
  const left = trend ? 40 : 79, right = w < 450 ? 9 : 16, top = 10;
  const cellH = Math.min(31, Math.max(16, Math.floor(222 / Math.max(1, visible.length))));
  const h = trend ? (w < 440 ? 203 : 240) : Math.max(145, top + visible.length * cellH + 25);
  const bottom = trend ? h - 28 : top + visible.length * cellH;
  const width = w - left - right;
  const step = width / Math.max(1, trend ? count - 1 : count);
  const xAt = index => left + (trend && count === 1 ? width / 2 : (index - first + (trend ? 0 : .5)) * step);
  const ratio = window.devicePixelRatio || 1;
  canvas.style.height = h + "px"; canvas.width = Math.round(w * ratio); canvas.height = Math.round(h * ratio);
  const ctx = canvas.getContext("2d"); ctx.scale(ratio, ratio);
  ctx.font = '12px "Segoe UI", "Microsoft YaHei", sans-serif'; ctx.textBaseline = "middle";
  chartLayout = {left, rightEdge: w - right, top, bottom, first, count, step, visible, cellH, m, trend};
  if (!visible.length) {
    ctx.fillStyle = "#c1d2da";
    ctx.fillText(trend ? "所选观测日没有非零概率记录" : "所选时段没有非零概率记录", 8, 37);
    return;
  }
  if (trend) {
    const yAt = p => bottom - p / 100 * (bottom - top);
    for (const p of [0,25,50,75,100]) {
      const y = yAt(p);
      ctx.setLineDash([3,4]); ctx.lineWidth = 1; ctx.strokeStyle = "#98b1bb47";
      ctx.beginPath(); ctx.moveTo(left,y); ctx.lineTo(w-right,y); ctx.stroke();
      ctx.fillStyle = "#b8cbd0"; ctx.textAlign = "right"; ctx.fillText(p + "%",left-8,y);
    }
    ctx.setLineDash([]);
    const fill = ctx.createLinearGradient(0,top,0,bottom);
    fill.addColorStop(0,bandColor(visible[0],70.2,.24)); fill.addColorStop(1,bandColor(visible[0],70.2,.015));
    for (const [j, b] of visible.entries()) {
      let begin = first;
      while (begin < dates.length) {
        while (begin < dates.length && m.rows[begin][b] === null) begin++;
        if (begin >= dates.length) break;
        let end = begin;
        const line = new Path2D(); line.moveTo(xAt(begin),yAt(m.rows[begin][b]));
        while (end + 1 < dates.length && m.rows[end + 1][b] !== null) {
          end++; line.lineTo(xAt(end),yAt(m.rows[end][b]));
        }
        if (j === 0 && end > begin) {
          const area = new Path2D(line); area.lineTo(xAt(end),bottom); area.lineTo(xAt(begin),bottom); area.closePath();
          ctx.fillStyle = fill; ctx.fill(area);
        }
        ctx.strokeStyle = bandColor(b); ctx.fillStyle = ctx.strokeStyle; ctx.lineWidth = j ? 2 : 2.6;
        ctx.lineJoin = "round"; ctx.setLineDash(linePatterns[b % linePatterns.length].dash); ctx.stroke(line);
        if (begin === end) { ctx.beginPath(); ctx.arc(xAt(begin),yAt(m.rows[begin][b]),2,0,2*Math.PI); ctx.fill(); }
        begin = end + 1;
      }
    }
    ctx.lineWidth = 1; ctx.setLineDash([2,4]); ctx.strokeStyle = "#d8ede991";
    ctx.beginPath(); ctx.moveTo(xAt(selected),top); ctx.lineTo(xAt(selected),bottom); ctx.stroke(); ctx.setLineDash([]);
    visible.forEach(b => {
      const p = m.rows[selected][b];
      if (p === null) return;
      ctx.fillStyle = bandColor(b); ctx.strokeStyle = "#18323f"; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(xAt(selected),yAt(p),4.3,0,2*Math.PI); ctx.fill(); ctx.stroke();
    });
  } else {
    const tile = document.createElement("canvas"); tile.width = tile.height = 6;
    const t = tile.getContext("2d"); t.fillStyle = "#243a48"; t.fillRect(0,0,6,6);
    t.strokeStyle = "#58727d"; t.beginPath(); t.moveTo(0,6); t.lineTo(6,0); t.stroke();
    const missing = ctx.createPattern(tile,"repeat");
    for (const [row, b] of visible.entries()) {
      const y = top + row * cellH;
      ctx.fillStyle = "#cadbe1"; ctx.textAlign = "right"; ctx.fillText(bandName(m.bands[b]) + "%", left-7, y+cellH/2);
      for (let i = first; i < dates.length; i++) {
        const p = m.rows[i][b]; ctx.fillStyle = p === null ? missing : heatColors[Math.round(p)];
        ctx.fillRect(left+(i-first)*step, y, step+.16, cellH-1);
      }
    }
    ctx.strokeStyle = "#ffe4a7"; ctx.lineWidth = 1.3;
    ctx.strokeRect(left+(selected-first)*step+.6,top,Math.max(.5,step-1.2),bottom-top-1);
  }
  const ticks = Math.min(count, w < 440 ? 3 : 6);
  ctx.fillStyle = "#b8cbd0";
  for (let j = 0; j < ticks; j++) {
    const i = first + (ticks === 1 ? 0 : Math.round(j * (count - 1) / (ticks - 1)));
    ctx.textAlign = j === 0 ? "left" : j === ticks - 1 ? "right" : "center";
    ctx.fillText(dates[i].slice(5), j === 0 ? left : j === ticks-1 ? w-right : xAt(i), bottom+15);
  }
}
function chartPoint(event) {
  if (!chartLayout) return null;
  const {left,rightEdge,top,bottom,first,count,step,visible,cellH,m,trend} = chartLayout;
  const rect = byId("heat").getBoundingClientRect(), x = event.clientX - rect.left, y = event.clientY - rect.top;
  if (x < left || x > rightEdge || y < top || y > bottom || !visible.length) return null;
  const offset = (x-left)/step;
  const i = first + Math.min(count-1, trend ? Math.round(offset) : Math.floor(offset));
  const bands = trend ? visible : [visible[Math.min(visible.length-1, Math.floor((y-top)/cellH))]];
  const labels = bands.map(b => bandName(m.bands[b]) + "%  " + (m.rows[i][b] === null ? "未提供" : percent(m.rows[i][b]) + "%"));
  return {x, y, i, text: [historyData.dates[i], ...labels].join("\n")};
}
byId("heat").onpointermove = event => {
  const point = chartPoint(event), tip = byId("tip"); tip.hidden = !point;
  if (!point) return;
  tip.textContent = point.text;
  tip.style.left = Math.max(0,Math.min(point.x + 9,tip.parentElement.clientWidth - tip.offsetWidth)) + "px";
  tip.style.top = Math.max(0,point.y - tip.offsetHeight - 5) + "px";
};
byId("heat").onpointerleave = () => { byId("tip").hidden = true; };
byId("heat").onclick = event => { const point = chartPoint(event); if (point) { selected = point.i; renderHistory(); } };
byId("archive").onchange = loadHistory;
byId("meeting").onchange = byId("show-all").onchange = renderHistory;
byId("observation").onchange = () => { selected = Number(byId("observation").value); if (selected < windowStart()) period = "all"; renderHistory(); };
byId("window").onclick = e => { if (e.target.dataset.range) { period = e.target.dataset.range; if (selected < windowStart()) selected = historyData.dates.length - 1; renderHistory(); } };
byId("chart-mode").onclick = e => { if (e.target.dataset.chart) { chartType = e.target.dataset.chart; renderHistory(); } };
let lastWidth = 0;
new ResizeObserver(entries => {
  const width = entries[0].contentRect.width;
  if (width !== lastWidth && width && historyData && activeView === "history") renderHistory();
  lastWidth = width;
}).observe(byId("heat").parentElement);

function dbLabel(path) {
  if (path === "archive") return "采集快照 · " + report.snapshot.runs[0].day;
  if (!path.startsWith("cloud/")) return "本机采集库";
  const stamp = path.split("/")[1];
  const m = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})/.exec(stamp);
  return "云端备份 · " + (m ? m[1] + "-" + m[2] + "-" + m[3] + " " + m[4] + ":" + m[5] + ":" + m[6] : stamp);
}
function runParams() { return {file: byId("database").value, dataset: byId("dataset").value}; }
async function loadRuns(day, preferredRun, chooseAvailable = false) {
  const seq = ++daysSeq;
  ++snapshotSeq; ++logSeq;
  byId("snapshot-detail").hidden = byId("log-panel").hidden = byId("activity").hidden = true;
  byId("health-panel").hidden = byId("market-panel").hidden = true;
  byId("run").replaceChildren(); byId("run").disabled = true;
  const params = runParams();
  if (!day) options("run-day", []);
  if (!params.file) { byId("source-path").textContent = ""; notice("当前数据中没有采集快照。"); return; }
  byId("source-path").textContent = report ? "来源 · FedWatch 采集快照" : "data/" + params.file;
  if (day) params.day = day;
  try {
    const data = await api("runs", params);
    if (seq !== daysSeq || activeView !== "snapshot") return;
    notice();
    options("run-day", data.days.map(d => [d, d]), data.day);
    activity = data.activity;
    currentBands = data.currentBands || {};
    if (chooseAvailable && !data.runs.length && activity.length && datasets[activity[0].dataset]) {
      byId("dataset").value = activity[0].dataset;
      return loadRuns(data.day);
    }
    byId("activity").hidden = !activity.length;
    renderActivity();
    runs = data.runs;
    options("run", runs.map(r => [r.run_id, clock.format(new Date(r.at)) + " · #" + r.run_id + " · " + (statuses[r.status] || r.status)]), preferredRun);
    if (!runs.length) {
      snapshotCharts.health(activity, data.day, "");
      notice("所选日期没有这个数据集的采集记录。"); return;
    }
    loadSnapshot();
  } catch (e) { if (seq === daysSeq && activeView === "snapshot") notice(e.message); }
}
function renderActivity() {
  const failed = activity.filter(r => r.status === "failed");
  const successful = activity.filter(r => r.status === "success").length;
  byId("activity-count").textContent = "成功 " + successful + " · 失败 " + failed.length + " · 共 " + activity.length + " 次";
  const shown = byId("only-errors").checked ? failed : activity;
  byId("activity-rows").replaceChildren(...shown.map(r => {
    const tr = node("tr"), first = node("td"), b = node("button", "#" + r.run_id);
    b.onclick = () => selectRecord(r);
    first.append(b);
    tr.append(first, node("td", clock.format(new Date(r.at))), node("td", datasets[r.dataset] || r.dataset),
      node("td", statuses[r.status] || r.status), node("td", (r.error || "—").split("\n")[0]));
    return tr;
  }));
  if (!shown.length) {
    const tr = node("tr"), td = node("td", "所选日期没有失败记录"); td.colSpan = 5; tr.append(td); byId("activity-rows").append(tr);
  }
}
function selectRecord(run) {
  if (byId("dataset").value === run.dataset) {
    byId("run").value = run.run_id;
    loadSnapshot();
  } else {
    byId("dataset").value = run.dataset;
    loadRuns(byId("run-day").value, run.run_id);
  }
}
byId("only-errors").onchange = renderActivity;
async function loadSnapshot() {
  const seq = ++snapshotSeq;
  const run = runs.find(r => r.run_id === Number(byId("run").value));
  if (!run) return;
  const params = runParams();
  snapshotCharts.health(activity, byId("run-day").value, run.run_id);
  snapshotCharts.pending(run);
  byId("snapshot-detail").hidden = false;
  byId("snap-body").hidden = true;
  byId("run-heading").textContent = datasets[params.dataset] + " · #" + run.run_id;
  const provenance = "北京时间 " + byId("run-day").value + " " + clock.format(new Date(run.at));
  byId("run-meta").textContent = [provenance, run.source_as_of ? "来源时间 " + run.source_as_of : "", run.error || ""].filter(Boolean).join(" · ");
  const status = byId("run-status"); status.textContent = statuses[run.status] || run.status;
  status.dataset.status = run.status;
  byId("log-record").replaceChildren(...[["开始", run.started_at_utc], ["读到数据", run.captured_at_utc], ["结束", run.finished_at_utc]]
    .map(([label, value]) => node("span", label + " " + (value ? clock.format(new Date(value)) : "—"))));
  loadLog();
  if (run.status !== "success") return;
  try {
    const result = await api("snapshot", {...params, run: run.run_id});
    if (seq !== snapshotSeq || activeView !== "snapshot") return;
    tables = result.tables; tableIndex = 0; pageIndex = 0;
    const img = byId("dot-image");
    if (result.image) img.src = result.image; else img.removeAttribute("src");
    img.hidden = !result.image;
    byId("tables").replaceChildren(...tables.map((t, i) => {
      const button = node("button", (tableNames[t.name] || t.name) + " · " + t.rows.length);
      button.type = "button"; button.dataset.index = String(i);
      button.onclick = () => { tableIndex = i; pageIndex = 0; renderTable(); };
      return button;
    }));
    byId("snap-body").hidden = false;
    renderTable();
    snapshotCharts.show(result.tables, run);
  } catch(e) {
    if (seq === snapshotSeq && activeView === "snapshot") {
      snapshotCharts.pending(run, "无法读取本次快照");
      notice(e.message);
    }
  }
}
const pageSize = 30;
function renderTable() {
  pressed("tables", "index", String(tableIndex));
  const t = tables[tableIndex];
  const head = byId("snap-head"), body = byId("snap-rows");
  head.replaceChildren(); body.replaceChildren();
  const size = t ? t.rows.length : 0;
  if (t) {
    const tr = node("tr");
    tr.append(...t.columns.map(c => {
      const th = node("th", fields[c] || c);
      th.title = c; th.scope = "col"; return th;
    }));
    head.append(tr);
    for (const row of t.rows.slice(pageIndex * pageSize, (pageIndex + 1) * pageSize)) {
      const r = node("tr"); r.append(...row.map(v => node("td", v ?? "—"))); body.append(r);
    }
  }
  byId("page-label").textContent = size ? "第 " + (pageIndex * pageSize + 1) + "–" + Math.min(size, (pageIndex + 1) * pageSize) + " 条 / 共 " + size + " 条" : "本次采集的这张表没有记录";
  byId("prev-page").disabled = pageIndex === 0;
  byId("next-page").disabled = (pageIndex + 1) * pageSize >= size;
}
function archiveLog(id) {
  const fmt = stamp => clock.format(new Date(stamp));
  const run = activity.find(r => r.run_id === Number(id));
  const lengthInfo = r => {
    const detail = report.snapshot.details[r.run_id];
    if (!detail) return r.error || "";
    const counts = detail.tables.map(i => {
      const block = report.snapshot.blocks[i];
      return (tableNames[block.name] || block.name) + " " + block.rows.length + " 条";
    });
    if (detail.image !== null) counts.push("点阵图 1 张");
    return counts.join(" · ");
  };
  if (logScope === "tail") {
    return [...activity].reverse().map(r => [fmt(r.at), "#" + r.run_id, datasets[r.dataset],
      statuses[r.status] || r.status, lengthInfo(r)].filter(Boolean).join("  ")).join("\n");
  }
  if (!run) return "";
  const lines = [];
  if (run.started_at_utc) lines.push(fmt(run.started_at_utc) + "  开始采集  #" + id + "  " + datasets[run.dataset]);
  if (run.captured_at_utc) lines.push(fmt(run.captured_at_utc) + "  已读取市场数据");
  if (run.finished_at_utc) lines.push(fmt(run.finished_at_utc) + "  " + (statuses[run.status] || run.status));
  if (!lines.length) lines.push("#" + id + "  " + (statuses[run.status] || run.status));
  const detail = lengthInfo(run);
  if (detail) lines.push(detail);
  return lines.join("\n");
}
async function loadLog(quiet = false) {
  const seq = ++logSeq, params = runParams(), id = byId("run").value;
  if (!id) return;
  byId("log-panel").hidden = false;
  pressed("log-scope", "scope", logScope);
  if (report) {
    byId("log-meta").textContent = "来自快照数据库的运行记录 · 北京时间";
    byId("log-text").textContent = archiveLog(id);
    byId("log-text").scrollTop = 0;
    return;
  }
  const filePath = params.file.startsWith("cloud/") ? "data/" + params.file.replace(/[^/]+$/, "fedwatch_open.log") : "本机 logs/fedwatch_open.log";
  byId("log-meta").textContent = filePath + " · 原文保留日志时区" + (logScope === "tail" ? " · 每 5 秒读取本地文件" : "");
  const out = byId("log-text");
  const follow = !quiet || out.scrollHeight - out.clientHeight - out.scrollTop < 6;
  if (!quiet) out.textContent = "读取中…";
  try {
    const result = await api("log", {...params, run: id, scope: logScope});
    if (seq !== logSeq || activeView !== "snapshot") return;
    if (!result.present) {
      out.textContent = "这份数据库旁还没有采集日志。将 fedwatch_open.log 放入对应日志目录后，点击“刷新日志”。";
      return;
    }
    if (result.truncated) byId("log-meta").textContent += " · 显示最后 200 行";
    const message = result.text || (logScope === "run" ? "日志中没有这项采集的起始记录。可切换到“文件末尾”查看。" : "日志文件为空。");
    if (out.textContent !== message) out.textContent = message;
    if (logScope === "tail" && follow) out.scrollTop = out.scrollHeight;
    if (logScope === "run") out.scrollTop = 0;
  } catch (e) { if (seq === logSeq) out.textContent = e.message; }
}
byId("database").onchange = () => loadRuns(undefined, undefined, true);
byId("dataset").onchange = () => loadRuns(byId("run-day").value || undefined);
byId("run-day").onchange = () => loadRuns(byId("run-day").value);
byId("run").onchange = loadSnapshot;
byId("market-view").onchange = snapshotCharts.view;
byId("market-slice").onchange = snapshotCharts.slice;
byId("market-meeting").onchange = snapshotCharts.meeting;
byId("prev-page").onclick = () => { pageIndex--; renderTable(); };
byId("next-page").onclick = () => { pageIndex++; renderTable(); };
byId("log-scope").onclick = e => { if (e.target.dataset.scope) { logScope = e.target.dataset.scope; loadLog(); } };
byId("refresh-log").onclick = () => loadLog();
if (!report) setInterval(() => {
  if (activeView === "snapshot" && logScope === "tail" && !document.hidden && !byId("log-panel").hidden) loadLog(true);
}, 5000);
async function loadCatalog() {
  catalog = await api("catalog");
  byId("mode-label").textContent = report ? "数据归档" : "本机查看";
  byId("refresh-log").hidden = Boolean(report);
  if (report) {
    byId("tail-label").textContent = "当日记录";
    byId("log-heading").textContent = "采集事件";
    const latest = report.snapshot?.runs[0];
    if (latest) byId("snapshot-intro").textContent = "快照截至 " + latest.day + " " + clock.format(new Date(latest.at)) + " · 北京时间";
  }
  options("archive", catalog.raw.map(p => [p, p.split("/").at(-1).replace("FedWatch_AllMeetings_", "").replace(".csv", "")]));
  options("database", catalog.databases.map(p => [p, dbLabel(p)]));
  byId("db-field").hidden = Boolean(report) && catalog.databases.length <= 1;
  options("dataset", Object.entries(datasets));
}
async function navigate() {
  const hash = location.hash;
  const view = {"#guide": "guide", "#history": "history"}[hash] || "snapshot";
  showView(view);
  if (view === "guide") return;
  try {
    catalogRequest ??= loadCatalog();
    await catalogRequest;
  } catch (e) {
    catalogRequest = null;
    if (location.hash === hash) notice("无法读取页面数据。 " + e.message);
    return;
  }
  if (location.hash !== hash) return;
  if (!hash && !catalog.databases.length && catalog.raw.length) showView("history");
  if (activeView === "snapshot") loadRuns(byId("run-day").value || undefined, byId("run").value || undefined, true);
  else if (historyData) renderHistory();
  else loadHistory();
}
window.addEventListener("hashchange", navigate);
navigate();
