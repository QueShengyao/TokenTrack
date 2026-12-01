"use strict";

const DATA_URL = "data/dashboard.json";
const darkQuery = matchMedia("(prefers-color-scheme: dark)");
const charts = {};
const modes = { hourly: "total", daily: "total", weekly: "openclosed" };
let DATA = null;

// ---------- formatting ----------
const nf = new Intl.NumberFormat("zh-CN");
const dtf = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});
const tzName = Intl.DateTimeFormat().resolvedOptions().timeZone;

function fmtTokens(v, digits = 2) {
  if (v == null || Number.isNaN(v)) return "—";
  const abs = Math.abs(v);
  for (const [n, s] of [[1e12, "T"], [1e9, "B"], [1e6, "M"], [1e3, "K"]]) {
    if (abs >= n) return (v / n).toFixed(digits) + s;
  }
  return String(v);
}
function fmtPct(p) {
  if (p == null) return { text: "—", cls: "" };
  const sign = p > 0 ? "+" : "";
  return { text: `${sign}${p.toFixed(1)}%`, cls: p > 0 ? "up" : p < 0 ? "down" : "" };
}
const label = (slug) => DATA.labels[slug] ?? slug;
const ts = (iso) => Date.parse(iso);

// ---------- charts ----------
// Custom properties built with light-dark() come back unresolved from getPropertyValue,
// so resolve them through a probe element's computed `color` (always rgb()).
const colorProbe = document.createElement("span");
colorProbe.hidden = true;
document.documentElement.append(colorProbe);
function cssVar(name) {
  colorProbe.style.color = `var(${name})`;
  return getComputedStyle(colorProbe).color;
}

function baseOption() {
  const muted = cssVar("--muted");
  const border = cssVar("--border");
  return {
    backgroundColor: "transparent",
    textStyle: { fontFamily: "inherit" },
    grid: { left: 8, right: 16, top: 40, bottom: 56, containLabel: true },
    legend: { type: "scroll", top: 0, textStyle: { color: muted } },
    tooltip: {
      trigger: "axis",
      valueFormatter: (v) => fmtTokens(v),
    },
    yAxis: {
      type: "value",
      axisLabel: { color: muted, formatter: (v) => fmtTokens(v, 0) },
      splitLine: { lineStyle: { color: border } },
    },
  };
}

function getChart(id) {
  if (!charts[id]) {
    charts[id] = echarts.init(document.getElementById(id), darkQuery.matches ? "dark" : null);
  }
  return charts[id];
}

function renderHourly() {
  const c = getChart("chart-hourly");
  const opt = baseOption();
  const zoom = [{ type: "inside" }, { type: "slider", height: 18, bottom: 8 }];
  const xAxis = { type: "time", axisLabel: { color: cssVar("--muted"), hideOverlap: true } };
  opt.tooltip.axisPointer = { type: "line" };

  if (modes.hourly === "models" && DATA.hourly_models) {
    const hm = DATA.hourly_models;
    const series = Object.entries(hm.series).map(([slug, vals]) => ({
      name: label(slug), type: "line", stack: "m", areaStyle: {}, symbol: "none",
      emphasis: { focus: "series" }, connectNulls: false,
      data: vals.map((v, i) => [ts(hm.t[i]), v]),
    }));
    c.setOption({ ...opt, xAxis, dataZoom: zoom, series }, true);
  } else {
    const h = DATA.hourly;
    const color = cssVar("--accent");
    const series = [{
      name: "滚动 24h Token", type: "line", symbol: h.length < 48 ? "circle" : "none", symbolSize: 6,
      connectNulls: false, lineStyle: { width: 2, color }, itemStyle: { color },
      areaStyle: { opacity: 0.12, color },
      data: h.map((p) => [ts(p.t), p.total]),
    }];
    // Overlay the same hour one week earlier for a week-over-week comparison.
    if (h.length > 24 * 7) {
      series.push({
        name: "7 天前同时段", type: "line", symbol: "none", connectNulls: false,
        lineStyle: { width: 1, type: "dashed", opacity: 0.7 },
        data: h.slice(0, -24 * 7).map((p) => [ts(p.t) + 7 * 864e5, p.total]),
      });
    }
    c.setOption({ ...opt, xAxis, dataZoom: zoom, series }, true);
  }
}

function renderDaily() {
  const c = getChart("chart-daily");
  const opt = baseOption();
  const muted = cssVar("--muted");
  const accent = cssVar("--accent");
  const zoom = [{ type: "inside" }, { type: "slider", height: 18, bottom: 8 }];

  if (modes.daily === "providers" && DATA.daily_providers) {
    const dp = DATA.daily_providers;
    const plabel = (p) => (DATA.provider_labels && DATA.provider_labels[p]) ?? p;
    const series = Object.entries(dp.series).map(([prov, vals]) => ({
      name: plabel(prov),
      type: "line",
      stack: "p",
      areaStyle: {},
      symbol: "none",
      emphasis: { focus: "series" },
      data: vals,
    }));
    c.setOption({
      ...opt,
      dataZoom: zoom,
      xAxis: { type: "category", data: dp.dates, axisLabel: { color: muted } },
      series,
    }, true);
    return;
  }

  opt.legend.show = false;
  opt.dataZoom = zoom;
  opt.tooltip.formatter = (ps) => {
    const d = DATA.daily[ps[0].dataIndex];
    const reqLine = d.requests != null ? `<br>请求：${nf.format(d.requests)}` : "";
    let note;
    if (d.source === "official") {
      note = "<br><em>数据来源：官方按日统计</em>";
    } else if (d.complete) {
      note = "";
    } else {
      note = `<br><em>不完整：截至 ${dtf.format(ts(d.window_end))} 的滚动 24h 值</em>`;
    }
    return `${d.date} (UTC)<br>Token：<b>${fmtTokens(d.total)}</b>${reqLine}${note}`;
  };
  c.setOption({
    ...opt,
    xAxis: { type: "category", data: DATA.daily.map((d) => d.date), axisLabel: { color: muted } },
    series: [{
      type: "bar", barMaxWidth: 28,
      data: DATA.daily.map((d) => ({
        value: d.total,
        itemStyle: { color: accent, opacity: d.complete ? 1 : 0.4 },
      })),
    }],
  }, true);
}

function renderWeekly() {
  const c = getChart("chart-weekly");
  const opt = baseOption();
  const muted = cssVar("--muted");
  opt.dataZoom = [{ type: "inside" }, { type: "slider", height: 18, bottom: 8 }];
  let weeks, series;
  if (modes.weekly === "models" && DATA.weekly_models) {
    weeks = DATA.weekly_models.weeks;
    series = Object.entries(DATA.weekly_models.series).map(([slug, vals]) => ({
      name: label(slug), type: "bar", stack: "w", emphasis: { focus: "series" }, data: vals,
    }));
  } else {
    weeks = DATA.weekly.map((w) => w.week);
    const mk = (key, name) => ({
      name, type: "bar", stack: "w", emphasis: { focus: "series" },
      data: DATA.weekly.map((w) => ({ value: w[key], itemStyle: w.partial ? { opacity: 0.45 } : undefined })),
    });
    series = [mk("closed", "闭源模型"), mk("open", "开源模型")];
  }
  c.setOption({
    ...opt,
    xAxis: { type: "category", data: weeks, axisLabel: { color: muted } },
    series,
  }, true);
}

function renderAllCharts() {
  if (!DATA) return;
  renderHourly();
  renderDaily();
  renderWeekly();
}

// ---------- KPIs & table ----------
function setDelta(el, label, pct) {
  const { text, cls } = fmtPct(pct);
  const span = document.createElement("span");
  span.className = cls;
  span.textContent = text;
  el.append(`${label} `, span, "  ");
}

function renderKpis() {
  const L = DATA.latest;
  if (!L) return;
  document.getElementById("kpi-total").textContent = fmtTokens(L.total);
  const d = document.getElementById("kpi-total-delta");
  d.replaceChildren();
  setDelta(d, "1h", L.change_1h_pct);
  setDelta(d, "24h", L.change_24h_pct);
  setDelta(d, "7d", L.change_7d_pct);

  document.getElementById("kpi-requests").textContent = fmtTokens(L.requests, 2);
  document.getElementById("kpi-requests-sub").textContent =
    `平均每请求 ${nf.format(Math.round(L.total / Math.max(L.requests, 1)))} tokens`;

  document.getElementById("kpi-io").textContent = `${fmtTokens(L.prompt, 1)} / ${fmtTokens(L.completion, 1)}`;
  document.getElementById("kpi-io-sub").textContent =
    `输入占 ${(L.prompt / L.total * 100).toFixed(1)}%` + (L.reasoning ? ` · 推理 ${fmtTokens(L.reasoning, 1)}` : "");

  document.getElementById("kpi-models").textContent = nf.format(L.model_count);
  document.getElementById("kpi-models-sub").textContent = `已累计 ${nf.format(L.snapshot_count)} 个小时快照`;

  document.getElementById("meta").textContent =
    `数据窗口截至 ${dtf.format(ts(L.window_end) + 3600e3)}（${tzName}）· 采集于 ${dtf.format(ts(L.fetched_at))}`;
}

function renderTable() {
  const tbody = document.querySelector("#models-table tbody");
  const rows = DATA.top_models.map((m, i) => {
    const tr = document.createElement("tr");
    const th = document.createElement("th");
    th.scope = "row";
    th.textContent = m.model === "__others__" ? "…" : String(i + 1);
    tr.append(th);
    const cells = [
      [label(m.model), "model"],
      [fmtTokens(m.total), "num"],
      [m.share_pct == null ? "—" : `${m.share_pct.toFixed(1)}%`, "num"],
      [fmtTokens(m.prompt), "num"],
      [fmtTokens(m.completion), "num"],
      [nf.format(m.requests), "num"],
    ];
    for (const [text, cls] of cells) {
      const td = document.createElement("td");
      td.className = cls;
      td.textContent = text;
      if (cls === "model" && m.model !== "__others__") td.title = m.model;
      tr.append(td);
    }
    const { text, cls } = fmtPct(m.change_24h_pct);
    const td = document.createElement("td");
    td.className = `num ${cls}`;
    td.textContent = text;
    tr.append(td);
    return tr;
  });
  tbody.replaceChildren(...rows);
}

// ---------- wiring ----------
document.addEventListener("click", (e) => {
  const btn = e.target.closest(".seg button");
  if (!btn) return;
  const { chart, mode } = btn.dataset;
  modes[chart] = mode;
  for (const b of btn.parentElement.querySelectorAll("button")) {
    b.setAttribute("aria-pressed", String(b === btn));
  }
  if (chart === "hourly") renderHourly();
  else if (chart === "daily") renderDaily();
  else renderWeekly();
});

darkQuery.addEventListener("change", () => {
  for (const id of Object.keys(charts)) {
    charts[id].dispose();
    delete charts[id];
  }
  renderAllCharts();
});

new ResizeObserver(() => Object.values(charts).forEach((c) => c.resize())).observe(document.querySelector("main"));

async function load() {
  try {
    const res = await fetch(DATA_URL, { cache: "no-cache" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    DATA = await res.json();
  } catch (err) {
    document.getElementById("meta").textContent = `数据加载失败：${err.message}。请先运行 collector。`;
    return;
  }
  renderKpis();
  renderTable();
  renderAllCharts();
}

load();
// The collector runs hourly; refresh the page data every 10 minutes while it's open.
setInterval(load, 10 * 60 * 1000);
