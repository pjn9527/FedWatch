"use strict";

const snapshotCharts = (() => {
  const palette = ["#77e0c7", "#ffc186", "#a9c4ff", "#e9abdc", "#c4e493"];
  const color = i => palette[i] || bandColor(i);
  const valid = Number.isFinite;
  const num = n => valid(n) ? n.toLocaleString("en-US", {maximumFractionDigits: 4}) : "—";
  const format = (n, unit) => valid(n) ? num(n) + (unit === "%" ? "%" : "") : "—";
  const records = t => t.rows.map(row => Object.fromEntries(t.columns.map((name, i) => [name, row[i]])));
  const shortNames = {current:"Current", conditional:"Conditional", aggregated:"Aggregated", sofr_watch:"SOFR Watch",
    cvol:"CVOL", dot_plot:"点阵图", estr_watch:"€STR Watch", sofr_daily:"每日 SOFR"};
  const views = {
    current:[["distribution","区间分布"],["intraday","当日采集走势"]],
    conditional:[["meeting_probabilities","会议概率矩阵"],["fed_funds_quotes","联邦基金期货"]],
    aggregated:[["meeting_probabilities","会议概率矩阵"],["fed_funds_quotes","联邦基金期货"]],
    sofr_watch:[["watch_meetings","会议利率假设"],["watch_futures","期货报价"],["watch_fixings","定盘利率"],["watch_term_curve","期限曲线"]],
    cvol:[["cvol","波动率水平"],["cvol_change","波动率变动"]],
    dot_plot:[["dot_points","官员利率预测"],["dot_market_implied","市场隐含利率"]],
    sofr_daily:[["rates","SOFR 与分位利率"],["volume","成交额"]]
  };
  views.estr_watch = views.sofr_watch;
  let run, data, resize, previousDataset;
  let facet = "", meeting = "";

  function health(items, day, selectedId) {
    byId("health-panel").hidden = !items.length;
    byId("health-day").textContent = day || "";
    const totals = byId("health-counts"), rows = byId("health-rows");
    totals.replaceChildren(); rows.replaceChildren();
    for (const status of ["success", "failed", "running"]) {
      const count = items.filter(r => r.status === status).length;
      if (!count && status === "running") continue;
      const item = node("span", undefined, "health-count " + status);
      item.append(node("b", String(count)), node("span", statuses[status])); totals.append(item);
    }
    const ascending = [...items].reverse();
    for (const [key, name] of Object.entries(shortNames)) {
      const group = ascending.filter(r => r.dataset === key);
      const row = node("div", undefined, "health-row"), marks = node("div", undefined, "health-marks");
      row.append(node("span", name), marks);
      for (const r of group) {
        const time = clock.format(new Date(r.at));
        const sec = (Date.parse(r.finished_at_utc) - Date.parse(r.started_at_utc)) / 1000;
        const detail = [name, "#" + r.run_id, time, statuses[r.status] || r.status,
          valid(sec) && sec >= 0 ? "耗时 " + num(Math.round(sec * 10) / 10) + " 秒" : "",
          (r.error || "").split("\n")[0]].filter(Boolean).join(" · ");
        const b = node("button", r.status === "failed" ? "×" : r.status === "running" ? "·" : "", "run-mark " + r.status);
        b.type = "button"; b.dataset.run = r.run_id; b.title = detail; b.setAttribute("aria-label", detail);
        b.setAttribute("aria-pressed", String(String(selectedId) === String(r.run_id)));
        b.onclick = () => selectRecord(r); marks.append(b);
      }
      if (!group.length) marks.append(node("span", "无记录", "no-marks"));
      rows.append(row);
    }
  }
  function clearPlot() {
    if (resize) { resize.disconnect(); resize = null; }
    byId("market-plot").replaceChildren(); byId("market-key").replaceChildren();
    byId("market-kpi").hidden = true; byId("market-note").textContent = "";
    byId("slice-field").hidden = byId("market-meeting-field").hidden = true;
  }
  function caption(title, note) {
    byId("market-title").textContent = title;
    byId("market-note").textContent = note || "";
  }
  function empty(message = "这次快照没有可绘制的数值。") {
    byId("market-plot").append(node("p", message, "market-empty"));
  }
  function pending(record, message) {
    clearPlot(); run = record; data = null;
    byId("market-panel").hidden = false; byId("view-field").hidden = true;
    byId("market-meta").textContent = datasets[run.dataset] + " · #" + run.run_id + " · " + clock.format(new Date(run.at)) + " 北京时间";
    caption(run.status === "failed" ? "本次采集失败" : run.status === "running" ? "本次采集进行中" : "市场行情");
    empty(message || (run.status === "success" ? "正在读取行情…" : (run.error || "尚无已保存的行情快照。").split("\n")[0]));
  }
  function show(tables, record) {
    run = record;
    data = Object.fromEntries(tables.map(t => [t.name, records(t)]));
    const same = previousDataset === run.dataset;
    const preferred = same ? byId("market-view").value : undefined;
    if (!same) { facet = ""; meeting = ""; }
    previousDataset = run.dataset;
    options("market-view", views[run.dataset] || [], preferred);
    byId("view-field").hidden = false;
    drawView();
  }
  function slice(label, pairs, defaultValue) {
    byId("slice-field").hidden = !pairs.length;
    byId("slice-label").textContent = label;
    options("market-slice", pairs, pairs.some(([v]) => v === facet) ? facet : defaultValue);
    facet = byId("market-slice").value;
    return facet;
  }
  function legend(series) {
    for (const [i, label] of series.entries()) {
      const item = node("span", undefined, "market-series"), swatch = node("i");
      swatch.style.backgroundColor = color(i); item.append(swatch, label); byId("market-key").append(item);
    }
  }
  function bars(groups, series, unit, bounds) {
    if (!groups.length || !groups.some(g => g.values.some(valid))) { empty(); return; }
    legend(series);
    const numbers = groups.flatMap(g => g.values).filter(valid);
    const lo = bounds ? bounds[0] : numbers.reduce((a,b) => Math.min(a,b), 0);
    const hi = bounds ? bounds[1] : numbers.reduce((a,b) => Math.max(a,b), 0);
    const span = hi-lo || 1, base = -lo/span * 100;
    const wrap = node("div", undefined, "market-bars");
    for (const g of groups) {
      const row = node("div", undefined, "market-bar"), header = node("div", undefined, "mbar-head");
      header.append(node("strong", g.label));
      const amounts = node("span", undefined, "mbar-values");
      g.values.forEach((v, j) => {
        const label = node("span", format(v,unit)); label.style.color = color(j);
        label.title = series[j] + " · " + format(v,unit); amounts.append(label);
      });
      header.append(amounts); row.append(header);
      g.values.forEach((v, j) => {
        const track = node("div", undefined, "mbar-track");
        if (lo < 0) { const zero = node("i", undefined, "mbar-zero"); zero.style.left = base + "%"; track.append(zero); }
        if (valid(v)) {
          const fill = node("i", undefined, "mbar-fill");
          fill.style.left = Math.min(base, (v-lo)/span*100) + "%"; fill.style.width = Math.abs(v)/span*100 + "%";
          fill.style.backgroundColor = color(j); track.append(fill);
        }
        row.append(track);
      });
      wrap.append(row);
    }
    byId("market-plot").append(wrap);
  }
  function lines(points, series, unit, config = {}) {
    const numbers = points.flatMap(p => p.values).filter(valid);
    if (!numbers.length || !series.length) { empty(); return; }
    legend(series);
    const plot = byId("market-plot"), canvas = node("canvas", undefined, "market-line");
    canvas.tabIndex = 0; canvas.setAttribute("role","img");
    canvas.setAttribute("aria-label", byId("market-title").textContent + "，方向键可逐点读取");
    const readout = node("output", undefined, "market-readout");
    plot.append(canvas,readout);
    let active = points.length-1, positions = [], lastWidth = 0;
    const min = numbers.reduce((a,b) => Math.min(a,b)), max = numbers.reduce((a,b) => Math.max(a,b));
    const pad = (max-min)*.12 || Math.abs(max)*.01 || .1;
    const [low, high] = config.bounds || [min-pad, max+pad];
    function draw() {
      const w = plot.clientWidth, height = 218, left = 48, right = w-10, top = 12, bottom = height-28;
      if (w < 90) return;
      lastWidth = w;
      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.round(w*dpr); canvas.height = Math.round(height*dpr);
      const ctx = canvas.getContext("2d"); ctx.scale(dpr,dpr); ctx.font = '12px "Segoe UI",sans-serif';
      ctx.textBaseline = "middle"; ctx.textAlign = "right";
      const y = v => bottom-(v-low)/(high-low)*(bottom-top);
      const first = points[0].x, last = points.at(-1).x;
      const x = v => first === last ? (right+left)/2 : left+(v-first)/(last-first)*(right-left);
      positions = points.map(p => x(p.x));
      for (let i=0; i<5; i++) {
        const tick = low + (high-low)*i/4, pos = y(tick);
        ctx.fillStyle = "#bfd1da"; ctx.fillText(num(Math.round(tick*1000)/1000) + (unit === "%" ? "%" : ""), left-6,pos);
        ctx.beginPath(); ctx.strokeStyle = "#a6c0cd44"; ctx.setLineDash([3,4]);
        ctx.moveTo(left,pos); ctx.lineTo(right,pos); ctx.stroke();
      }
      ctx.setLineDash([]); ctx.lineJoin = "round";
      for (let j=0; j<series.length; j++) {
        ctx.strokeStyle = ctx.fillStyle = color(j); ctx.lineWidth = j ? 2 : 2.5;
        ctx.beginPath(); let connected = false;
        points.forEach((p,i) => {
          const v = p.values[j];
          if (!valid(v)) { connected=false; return; }
          if (connected) ctx.lineTo(positions[i],y(v)); else ctx.moveTo(positions[i],y(v));
          connected = true;
        });
        ctx.stroke();
        points.forEach((p,i) => {
          const v=p.values[j];
          if (!valid(v) || (points.length>35 && i!==active && (valid(points[i-1]?.values[j]) || valid(points[i+1]?.values[j])))) return;
          ctx.beginPath(); ctx.arc(positions[i],y(v),i === active ? 4.3 : 2.5,0,2*Math.PI); ctx.fill();
        });
      }
      ctx.strokeStyle="#d2e8dd70"; ctx.lineWidth=1; ctx.setLineDash([2,4]);
      ctx.beginPath(); ctx.moveTo(positions[active],top); ctx.lineTo(positions[active],bottom); ctx.stroke();
      ctx.setLineDash([]); ctx.fillStyle="#bfd1da";
      const ticks=first === last ? 1 : Math.min(points.length,w<430?3:5);
      for (let j=0; j<ticks; j++) {
        const fraction=ticks===1?0:j/(ticks-1), index=Math.round(fraction*(points.length-1));
        const value=config.time ? first+fraction*(last-first) : points[index].x;
        let label=points[index].axis || points[index].label;
        if (config.time === "clock") label=clock.format(new Date(value)).slice(0,last-first<120000?8:5);
        if (config.time === "date") label=new Date(value).toISOString().slice(5,10);
        ctx.textAlign=j===0?"left":j===ticks-1?"right":"center";
        ctx.fillText(label,x(value),bottom+15);
      }
      const p=points[active];
      readout.replaceChildren(node("strong",p.label),...series.map((name,j)=>node("span",name+" "+format(p.values[j],unit))));
    }
    function pick(event) {
      if (!positions.length) return;
      const px=event.clientX-canvas.getBoundingClientRect().left;
      const i=positions.reduce((best,v,k) => Math.abs(v-px)<Math.abs(positions[best]-px)?k:best,0);
      if(i!==active){active=i;draw();}
    }
    canvas.onpointermove=canvas.onpointerdown=pick;
    canvas.onkeydown=e=>{
      if (!["ArrowLeft","ArrowRight","Home","End"].includes(e.key)) return;
      e.preventDefault();
      if (e.key==="Home") active=0; else if(e.key==="End") active=points.length-1;
      else active=Math.max(0,Math.min(points.length-1,active+(e.key==="ArrowRight"?1:-1)));
      draw();
    };
    draw(); resize=new ResizeObserver(()=>{if(plot.clientWidth!==lastWidth) draw();}); resize.observe(plot);
  }
  function matrix(axis, rowLabels, columns, cell) {
    if (!rowLabels.length || !columns.length) { empty(); return; }
    const wrap=node("div",undefined,"market-matrix"), table=node("table"), head=node("thead"), top=node("tr");
    top.append(node("th",axis));
    for (const col of columns) top.append(node("th",col.label));
    head.append(top); table.append(head);
    const body=node("tbody");
    for (const label of rowLabels) {
      const tr=node("tr"), th=node("th",label.label); th.scope="row"; tr.append(th);
      for (const col of columns) tr.append(cell(label.key,col.key));
      body.append(tr);
    }
    table.append(body); wrap.append(table); byId("market-plot").append(wrap);
  }
  function current(mode) {
    const rows=data.rate_snapshots || [], meetings=[...new Set(rows.map(r=>r.meeting_date).filter(Boolean))].sort();
    if (!meetings.length) { caption("目标利率区间概率"); empty(); return; }
    options("market-meeting",meetings.map(d=>[d,d]),meeting); meeting=byId("market-meeting").value;
    byId("market-meeting-field").hidden=meetings.length<2;
    const selected=rows.filter(r=>r.meeting_date===meeting).sort((a,b)=>a.lower_bps-b.lower_bps);
    if (mode === "intraday") {
      const attempts=runs.slice(runs.findIndex(r=>r.run_id===run.run_id)).reverse();
      const perRun=attempts.map(r=>(currentBands[r.run_id]||[]).filter(row=>row[0]===meeting && valid(row[1]) && valid(row[2])));
      const bands=new Map();
      for (const row of perRun.flat()) if(row[3]>0) bands.set(row[1]+"/"+row[2],[row[1],row[2]]);
      const sorted=[...bands.entries()].sort((a,b)=>a[1][0]-b[1][0] || a[1][1]-b[1][1]);
      const points=attempts.map((r,i)=>{
        const vals=new Map(perRun[i].map(row=>[row[1]+"/"+row[2],row[3]]));
        return {x:Date.parse(r.at),label:clock.format(new Date(r.at))+" · #"+r.run_id+" · "+statuses[r.status],
          values:sorted.map(([key])=>vals.get(key)??null)};
      });
      const observed=perRun.filter(rr=>rr.some(row=>valid(row[3]))).length;
      caption("区间概率的日内采集走势",meeting+" 会议 · 截至本次有 "+observed+" 个行情快照 · 横轴为北京时间，失败或缺测处断开");
      lines(points,sorted.map(([,band])=>bandName(band)+"%"),"%",{time:"clock",bounds:[0,100]});
      return;
    }
    const earlier = runs.slice(runs.findIndex(r => r.run_id === run.run_id) + 1);
    const prior = earlier.find(r => r.status === "success" && (currentBands[r.run_id] || [])
      .some(([date, low, high, p]) => date === meeting && valid(low) && valid(high) && valid(p)));
    const periods = [["none", "仅本次"]];
    if (prior) periods.push(["prior", "当日上次采集"]);
    for (const [key, name] of [["one_day", "前一日"], ["one_week", "前一周"], ["one_month", "前一月"]]) {
      if (selected.some(r => valid(r[key + "_pct"]))) periods.push([key, "CME " + name]);
    }
    const compare = slice("对照", periods, prior ? "prior" : "none");
    const series = ["本次快照"], byBand = new Map();
    function valuesFor(low, high) {
      const key = low + "/" + high;
      if (!byBand.has(key)) byBand.set(key, {low, high, label: bandName([low, high]) + "%", values: [null, null]});
      return byBand.get(key).values;
    }
    for (const row of selected) {
      if (!valid(row.lower_bps) || !valid(row.upper_bps)) continue;
      const values = valuesFor(row.lower_bps, row.upper_bps);
      values[0] = row.probability_pct;
      if (compare === "none") values.length = 1;
      else if (compare !== "prior") values[1] = row[compare + "_pct"];
    }
    if (compare === "prior") {
      series.push("上次采集 · #" + prior.run_id + " · " + clock.format(new Date(prior.at)));
      for (const [date, low, high, probability] of currentBands[prior.run_id]) {
        if (date === meeting && valid(low) && valid(high)) valuesFor(low, high)[1] = probability;
      }
    } else if (compare !== "none") {
      const date = selected.find(r => r[compare + "_date"])?.[compare + "_date"];
      series.push(periods.find(([key]) => key === compare)[1] + (date ? " · " + date : ""));
    }
    const allBands = [...byBand.values()].sort((a, b) => a.low - b.low || a.high - b.high);
    const groups = allBands.filter(g => g.values.some(v => valid(v) && v > 0));
    let note = meeting + " 会议 · 显示本次" + (compare === "none" ? "" : "或对照") + "概率非零的全部区间";
    if (compare === "prior" && groups.length && allBands.every(g => g.values[0] === g.values[1])) {
      note += " · 与上次采集相同";
    }
    caption("目标利率区间概率", note);
    if (!groups.length) {
      empty(allBands.some(g => g.values.some(valid)) ? "所选范围内已报告的区间概率均为 0%。" : "所选范围内未提供区间概率。");
      return;
    }
    const highest=Math.max(0,...groups.map(g=>g.values[0]||0));
    if(highest>0) {
      const kpi=byId("market-kpi"); kpi.hidden=false;
      const leaders=groups.filter(g=>g.values[0]===highest).map(g=>g.label);
      kpi.replaceChildren(node("b",num(highest)),node("span","%"),node("small",leaders.join("、")+" · 本次最高概率"));
    }
    bars(groups,series,"%",[0,100]);
  }
  function probabilities() {
    const rows=(data.meeting_probabilities||[]).filter(r=>r.meeting_date && valid(r.lower_bps) && valid(r.upper_bps));
    const bands=new Map(), probabilities=new Map(), meetings=[...new Set(rows.map(r=>r.meeting_date))].sort();
    for(const r of rows){
      const key=r.lower_bps+"/"+r.upper_bps;
      if(r.probability_pct>0) bands.set(key,[r.lower_bps,r.upper_bps]);
      probabilities.set(r.meeting_date+"|"+key,r.probability_pct);
    }
    const cols=[...bands].sort((a,b)=>a[1][0]-b[1][0] || a[1][1]-b[1][1]).map(([key,band])=>({key,label:bandName(band)+"%"}));
    caption("各次会议的目标区间概率",meetings.length+" 场会议 · 显示至少一场会议概率非零的区间 · 每格为来源概率");
    if (!cols.length && rows.some(r => valid(r.probability_pct))) {
      empty("这次快照已报告的区间概率均为 0%。"); return;
    }
    matrix("会议日期",meetings.map(key=>({key,label:key})),cols,(day,key)=>{
      const p=probabilities.get(day+"|"+key), td=node("td",format(p,"%"));
      if(valid(p)){td.style.backgroundColor="hsl(168 36% "+(18+.51*p)+"%)"; td.style.color=p>=43?"#092e2c":"#e2f4ee";}
      return td;
    });
  }
  function rowLines(rows, labelField, valueFields, series, unit, config = {}) {
    const dated = config.time === "date";
    const points = [];
    for (const row of rows) {
      const label = row[labelField];
      const x = dated ? Date.parse(label) : points.length;
      if (label == null || !valid(x)) continue;
      points.push({x, label: String(label), values: valueFields.map(field => row[field] ?? null)});
    }
    if (dated) points.sort((a, b) => a.x - b.x);
    lines(points, series, unit, config);
  }

  function watch(view) {
    const rows = data[view] || [];
    if (view === "watch_meetings") {
      const adjustment = slice("指标", [["target", "目标利率"], ["change", "利率调整"]], "target") === "change";
      if (adjustment) {
        caption("会议利率调整假设", "横轴为会议日期 · 调整幅度单位为基点");
        rowLines(rows, "meeting_date", ["change_bps"], ["调整（bp）"], "bp", {time: "date"});
      } else {
        caption("各次会议的目标利率假设", "横轴为会议日期 · 利率单位为 %");
        const labels = {target_lower_bps: "目标下限", target_upper_bps: "目标上限", target_rate_bps: "目标利率"};
        const columns = Object.keys(labels).filter(field => rows.some(row => valid(row[field])));
        const scaled = rows.map(row => {
          const point = {meeting_date: row.meeting_date};
          for (const field of columns) point[field] = valid(row[field]) ? row[field] / 100 : null;
          return point;
        });
        rowLines(scaled, "meeting_date", columns, columns.map(field => labels[field]), "%", {time: "date"});
      }
      return;
    }
    if (view === "watch_futures") {
      const diff = slice("指标", [["prices", "报价"], ["diff", "来源差值"]], "prices") === "diff";
      caption(diff ? "期货合约的报价差值" : "期货当前价与预测结算价", "横轴按快照内的合约顺序排列");
      if (diff) rowLines(rows, "contract", ["difference"], ["来源差值"], "");
      else rowLines(rows, "contract", ["current_price", "implied_settlement_price"], ["当前价", "预测结算价"], "");
      return;
    }

    const term = view === "watch_term_curve";
    const names = [...new Set(rows.map(row => row.series).filter(Boolean))];
    const isDifference = name => /difference|diff\b|差值/i.test(name);
    let series = names;
    if (term && names.some(isDifference) && names.some(name => !isDifference(name))) {
      const diff = slice("指标", [["prices", "报价"], ["diff", "来源差值"]], "prices") === "diff";
      series = names.filter(name => isDifference(name) === diff);
    }
    const byX = new Map();
    for (const row of rows) {
      if (!series.includes(row.series) || row.x == null) continue;
      if (!byX.has(row.x)) byX.set(row.x, new Map());
      byX.get(row.x).set(row.series, row.value);
    }
    const dated = !term && [...byX.keys()].every(x => /^\d{4}-\d{2}-\d{2}/.test(x) && valid(Date.parse(x)));
    const points = [...byX].map(([x, values], i) => ({
      x: dated ? Date.parse(x) : i,
      label: String(x).replace(/T00:00:00(?:\.000)?Z$/, ""),
      values: series.map(name => values.get(name) ?? null)
    }));
    if (dated) points.sort((a, b) => a.x - b.x);
    caption(term ? "合约期限结构" : "快照中的定盘利率",
      term ? "横轴按来源合约排列" : "横轴为序列日期 · " + points.length + " 个观测位置");
    lines(points, series, term ? "" : "%", {time: dated ? "date" : undefined});
  }

  function volatility(view) {
    const rows = data.cvol_quotes || [];
    const categories = [...new Set(rows.map(row => row.category).filter(Boolean))];
    const category = slice("品类", [["", "全部品类"], ...categories.map(name => [name, name])], "");
    const available = rows.filter(row => !category || row.category === category);
    const ranked = available.filter(row => valid(row[view])).sort((a, b) => b[view] - a[view]);
    caption(view === "cvol" ? "CVOL 波动率水平" : "CVOL 较前值变动",
      (category || "全部品类") + " · " + ranked.length + " / " + available.length + " 个品种有来源数值");
    const groups = ranked.map(row => ({label: [row.product, row.symbol].filter(Boolean).join(" · "), values: [row[view]]}));
    bars(groups, [view === "cvol" ? "CVOL 指数" : "CVOL 变动"], "");
  }

  function dots(view) {
    let rows = data[view] || [];
    const vintages = [...new Set(rows.map(row => row.vintage_date || ""))].sort().reverse();
    if (vintages.length > 1) {
      const version = slice("预测版本", vintages.map(date => [date, date || "日期未提供"]), vintages[0]);
      rows = rows.filter(row => (row.vintage_date || "") === version);
    }
    if (view === "dot_market_implied") {
      caption("市场隐含利率", "横轴为预测期间");
      if (rows.some(row => valid(row.rate_pct))) {
        rowLines(rows, "projection_period", ["rate_pct"], ["市场隐含利率"], "%");
      } else {
        empty("这次快照没有市场隐含利率数值。");
      }
      return;
    }
    const periods = [...new Set(rows.map(row => row.projection_period).filter(Boolean))]
      .sort((a, b) => String(a).localeCompare(String(b), "en", {numeric: true}));
    const rates = [...new Set(rows.map(row => row.rate_pct).filter(valid))].sort((a, b) => b - a);
    const counts = new Map(rows.map(row => [row.rate_pct + "|" + row.projection_period, row.participant_count]));
    caption("官员对利率的预测分布", "横轴为预测期间，纵轴为预测利率 · 圆内为官员人数");
    const rowLabels = rates.map(key => ({key, label: num(key) + "%"}));
    const columns = periods.map(key => ({key, label: key === "Longer run" ? "长期" : key}));
    matrix("利率", rowLabels, columns, (rate, period) => {
      const count = counts.get(rate + "|" + period);
      const td = node("td", "—");
      if (valid(count)) {
        const dot = node("span", String(count), "dot-count");
        dot.style.setProperty("--dot-size", (15 + Math.sqrt(count) * 4) + "px");
        dot.title = period + " · " + rate + "% · " + count + " 人";
        td.replaceChildren(dot);
      }
      return td;
    });
  }

  function drawView() {
    if (!data) return;
    clearPlot();
    const view = byId("market-view").value;
    if (run.dataset === "current") current(view);
    else if (view === "meeting_probabilities") probabilities();
    else if (view === "fed_funds_quotes") {
      caption("联邦基金期货报价", "横轴为合约，纵轴为快照报价");
      rowLines(data[view] || [], "contract", ["price"], ["期货报价"], "");
    } else if (view.startsWith("watch_")) watch(view);
    else if (run.dataset === "cvol") volatility(view);
    else if (run.dataset === "dot_plot") dots(view);
    else if (run.dataset === "sofr_daily") {
      if (view === "volume") {
        caption("SOFR 成交额", "纽约联储 · 横轴为生效日期 · 单位为十亿美元");
        rowLines(data.sofr_daily || [], "effective_date", ["volume_billions_usd"], ["成交额（十亿美元）"], "", {time: "date"});
      } else {
        caption("隔夜融资利率与分位利率", "纽约联储 · 横轴为生效日期 · 利率单位为 %");
        const fields = ["rate_pct", "percentile_1_pct", "percentile_25_pct", "percentile_75_pct", "percentile_99_pct"];
        rowLines(data.sofr_daily || [], "effective_date", fields, ["SOFR", "P1", "P25", "P75", "P99"], "%", {time: "date"});
      }
    } else {
      caption("市场行情");
      empty();
    }
  }
  return {
    records, health, pending, show,
    view() { facet = ""; drawView(); },
    slice() { facet = byId("market-slice").value; drawView(); },
    meeting() { meeting = byId("market-meeting").value; drawView(); }
  };
})();
