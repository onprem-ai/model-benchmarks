"use strict";
// bench-app dashboard: the index (models x benchmarks), runs with their controls, endpoints and models.
// Everything comes from the app's API; the page computes nothing the API could.

const view = document.getElementById("view");
let timer = null;
// The run page refreshes every few seconds; a slider value not applied yet survives that (and a drag is not cut).
let pendingConc = null;   // { run, value }
let sliderHeld = false;
let throughputSocket = null;
let benchmarks = [];

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (v) => (v === null || v === undefined ? "–" : (100 * v).toFixed(1) + "%");
const ACTIVE = new Set(["queued", "running", "paused", "cancelling"]);
// A test run covers part of a benchmark (limit or tasks): "test done", never "finished" as if the benchmark were.
const runLabel = (r) => (r.partial ? (r.state === "finished" ? "test done" : `test ${r.state}`) : r.state);
// An ended run says how it went: red when every task failed (no result), amber with some errors.
const runBadge = (r) => {
  if (r.outcome === "failed") return `<span class="state error" title="every finished task ended in an error: no result">${r.partial ? "test failed" : "failed"}</span>`;
  const label = esc(runLabel(r)) + (r.outcome === "errors" ? ` · ${r.n_errors} err` : "");
  return `<span class="state ${esc(r.outcome === "errors" ? "paused" : r.state)}">${label}</span>`;
};
const scoreText = (r) => (r.outcome === "failed" ? "no result" : pct(r.score));
const TASK_CLASS = { solved: "finished", partial: "paused", unsolved: "muted-state", timeout: "muted-state", error: "error" };
const taskBadge = (t) => `<span class="state ${esc(TASK_CLASS[t.outcome] || t.state)}">${esc(t.outcome || t.state)}</span>`;
const ofTasks = (r) => `${r.n_finished}/${r.n_tasks}${r.partial ? ` <span class="muted">of ${r.n_benchmark_tasks}</span>` : ""}`;

function toast(message, bad = false) {
  const t = document.getElementById("toast");
  t.textContent = message;
  t.className = "show" + (bad ? " bad" : "");
  clearTimeout(t._h);
  t._h = setTimeout(() => (t.className = ""), bad ? 9000 : 3500);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  let payload = null;
  try { payload = await response.json(); } catch { payload = null; }
  if (!response.ok) {
    const detail = payload && payload.detail ? (typeof payload.detail === "string" ? payload.detail : JSON.stringify(payload.detail)) : response.statusText;
    throw new Error(`${response.status}: ${detail}`);
  }
  return payload;
}

function loading() { view.innerHTML = '<p><span class="spinner"></span></p>'; }
function failed(error) { view.innerHTML = `<div class="note err">${esc(error.message)}</div>`; }

function setNav(name) {
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === name));
}

// ------------------------------------------------------------------ index
async function showIndex() {
  setNav("index");
  const [rows, indexRuns] = await Promise.all([api("/api/index"), api("/api/index-runs")]);
  const suites = [["coding", "Coding"], ["office", "Office"], ["cyber", "Cyber"]]
    .map(([key, label]) => [benchmarks.filter((b) => b.suite === key), label]).filter(([list]) => list.length);
  const ordered = suites.flatMap(([list]) => list);
  // the first benchmark of each suite opens it: a visible rule between Coding, Office and Cyber
  const starts = new Set(suites.map(([list]) => list[0].key));
  const sc = (b) => (starts.has(b.key) ? " suite-start" : "");
  const head = (list, label) => `<th colspan="${list.length}" class="suite suite-start">${label}</th>`;
  let html = `<div class="ix-page"><div class="ix-head"><h1>Accuracy index</h1>
    <p class="sub">Every model against the ${benchmarks.length} index benchmarks. A cell shows the latest run: the share of all tasks solved (a task without a result counts as not solved).</p></div>`;
  if (!rows.length) {
    html += `<section class="ix-pad">No models yet. Add an endpoint and a model under <a href="#/setup">Endpoints and models</a>.</section></div>`;
    view.innerHTML = html;
    return;
  }
  html += `<section class="ix-table"><table class="index"><thead>
    <tr><th class="model"></th>${suites.map(([list, label]) => head(list, label)).join("")}<th class="suite-start"></th></tr>
    <tr><th class="model">Model</th>${ordered.map((b) => `<th class="bench${sc(b)}">${esc(b.title)}<small>${esc(b.agent)}</small></th>`).join("")}<th class="suite-start">Complete</th></tr>
    </thead><tbody>`;
  let anyActive = false;
  for (const row of rows) {
    html += `<tr><td class="model" title="served as ${esc(row.model.served_model_name)}"><b>${esc(row.model.name)}</b>
      <button class="small hover" data-index="${esc(row.model.model_id)}" data-name="${esc(row.model.name)}" title="every prepared benchmark, one after the other">Run index</button></td>`;
    for (const b of ordered) {
      const cell = row.cells.find((c) => c.benchmark_key === b.key);
      const run = cell && cell.run;
      if (!run) {
        const checks = (cell && cell.n_checks ? ` · <a href="#/runs">${cell.n_checks} check run${cell.n_checks > 1 ? "s" : ""}</a>` : "") +
          (cell && cell.latest_test ? ` · <a href="#/run/${esc(cell.latest_test.run_id)}" title="the latest: ${esc(runLabel(cell.latest_test))} ${cell.latest_test.n_finished}/${cell.latest_test.n_tasks} of ${cell.latest_test.n_benchmark_tasks} tasks">${cell.n_tests} test run${cell.n_tests > 1 ? "s" : ""}</a>` : "");
        html += `<td class="cell empty${sc(b)}"><div class="score">–</div>${checks ? `<div class="line">${checks.replace(/^ · /, "")}</div>` : ""}
          <button class="small hover" data-start="${esc(row.model.model_id)}" data-bench="${esc(b.key)}">Start</button></td>`;
        continue;
      }
      const active = ACTIVE.has(run.state);
      anyActive ||= active;
      const done = run.n_tasks ? (100 * run.n_finished) / run.n_tasks : 0;
      // one large number; below it only what is not plain: the state of a run not done, then timeouts and errors,
      // each on its own line
      const lines = [];
      if (run.state !== "finished" || run.n_finished < run.n_tasks || run.partial)
        lines.push(`<div class="line state-${esc(run.state)}">${esc(runLabel(run))} ${ofTasks(run)}</div>`);
      // whether the model thought: comparisons between models are only fair when they did alike; a model set to
      // reason that did not is a broken setup (warn colour)
      if (cell.reasoning_tokens != null)
        lines.push(cell.reasoning_tokens > 0
          ? `<div class="line" title="${cell.reasoning_tokens.toLocaleString()} reasoning tokens">thinking</div>`
          : `<div class="line${row.model.reasoning_effort ? " errs" : ""}" title="${row.model.reasoning_effort ? `set to reasoning_effort ${esc(row.model.reasoning_effort)}, but no call carried reasoning` : "no call carried reasoning"}">no thinking</div>`);
      if (cell.unexpected_calls)
        lines.push(`<div class="line errs" title="${cell.unexpected_calls} calls carried fields the relay does not know or other values than the model's settings: the run's page and llm_stats say which">unexpected params</div>`);
      if (run.n_timeouts) lines.push(`<div class="line">${run.n_timeouts} timeout${run.n_timeouts > 1 ? "s" : ""}</div>`);
      if (run.n_errors) lines.push(`<div class="line errs">${run.n_errors} error${run.n_errors > 1 ? "s" : ""}</div>`);
      html += `<td class="cell${sc(b)}"><a href="#/run/${esc(run.run_id)}" style="color:inherit">
        <div class="score${run.outcome === "failed" ? " bad" : ""}">${scoreText(run)}</div>${lines.join("")}
        ${active ? `<div class="bar"><span style="width:${done.toFixed(1)}%"></span></div>` : ""}</a>
        ${active ? "" : `<button class="small hover again" data-start="${esc(row.model.model_id)}" data-bench="${esc(b.key)}" title="run again">↻</button>`}
        </td>`;
    }
    html += `<td class="cell complete suite-start">${row.complete}/${benchmarks.length}</td></tr>`;
  }
  html += `</tbody></table></section>`;
  const shown = indexRuns.filter((x) => x.state === "running").concat(indexRuns.filter((x) => x.state !== "running").slice(0, 3));
  if (shown.length) {
    html += `<h2>Index runs</h2><section class="ix-table"><table class="ix-runs"><thead><tr><th>Model</th><th>State</th><th>Benchmarks</th><th></th></tr></thead><tbody>`;
    for (const x of shown) {
      anyActive ||= x.state === "running";
      const items = x.items.map((i) => {
        const label = `${esc(i.benchmark)} ${i.state === "skipped" ? "skipped" : i.score !== null && i.score !== undefined ? pct(i.score) : esc(i.state)}${x.test && i.n_tasks ? ` (${i.n_tasks} tasks)` : ""}`;
        const body = `<span class="state ${esc(i.state === "pending" ? "" : i.state === "skipped" ? "error" : i.state)}" title="${esc(i.note || i.title)}">${label}</span>`;
        return i.run_id ? `<a href="#/run/${esc(i.run_id)}">${body}</a>` : body;
      }).join(" ");
      html += `<tr><td>${esc(x.model)}${x.task_limit ? ` <span class="muted">(first ${x.task_limit} tasks each)</span>` : ""}</td>
        <td><span class="state ${esc(x.state)}">${esc(x.test ? (x.state === "finished" ? "test done" : `test ${x.state}`) : x.state)}</span> ${x.done}/${x.items.length} benchmarks</td><td>${items}</td>
        <td>${x.state === "running" ? `<button class="small danger" data-cancel-index="${esc(x.index_run_id)}">Cancel</button>` : ""}</td></tr>`;
    }
    html += `</tbody></table></section>`;
  }
  const notes = benchmarks.filter((b) => b.note);
  if (notes.length) html += `<section class="ix-notes">${notes.map((b) => `<p><b>${esc(b.title)}:</b> ${esc(b.note)}</p>`).join("")}</section>`;
  // the page redraws every few seconds while a run is active: the table keeps where it was scrolled to
  const scrolled = view.querySelector(".ix-table")?.scrollLeft || 0;
  view.innerHTML = html + `</div>`;
  const table = view.querySelector(".ix-table");
  if (table) table.scrollLeft = scrolled;
  view.querySelectorAll("[data-start]").forEach((button) => button.addEventListener("click", () => startRun(button.dataset.start, button.dataset.bench)));
  view.querySelectorAll("[data-index]").forEach((button) => button.addEventListener("click", () => startIndexRun(button.dataset.index, button.dataset.name)));
  view.querySelectorAll("[data-cancel-index]").forEach((button) => button.addEventListener("click", async () => {
    if (!confirm("Stop the index run? The benchmark running now is cancelled, the rest does not start.")) return;
    try { await api(`/api/index-runs/${button.dataset.cancelIndex}/cancel`, { method: "POST" }); toast("Index run stopped."); route(); }
    catch (error) { toast(error.message, true); }
  }));
  if (anyActive) timer = setTimeout(route, 4000);
}

async function startRun(modelId, benchKey) {
  const b = benchmarks.find((x) => x.key === benchKey);
  const answer = prompt(`Start ${b.title}. Tasks at once (you can change it while it runs):`, "12");
  if (answer === null) return;
  const concurrency = parseInt(answer, 10);
  if (!(concurrency >= 1)) { toast("Tasks at once must be 1 or more.", true); return; }
  try {
    const run = await api("/api/runs", { method: "POST", body: { model_id: modelId, benchmark_key: benchKey, concurrency } });
    location.hash = `#/run/${run.run_id}`;
  } catch (error) { toast(error.message, true); }
}

async function startIndexRun(modelId, name) {
  const ready = benchmarks.filter((b) => b.prepared).map((b) => b.key);
  const answer = prompt(`Run the whole index for ${name}: ${ready.join(", ")}, one after the other.\n` +
    "Tasks at once (each run). Add a second number to run only the first N tasks of each (a test), e.g. \"12 3\":", "12");
  if (answer === null) return;
  const [conc, lim] = answer.trim().split(/\s+/).map((v) => parseInt(v, 10));
  if (!(conc >= 1)) { toast("Tasks at once must be 1 or more.", true); return; }
  try {
    await api("/api/index-runs", { method: "POST", body: { model_id: modelId, concurrency: conc, limit: lim >= 1 ? lim : null } });
    toast("Index run started."); route();
  } catch (error) { toast(error.message, true); }
}

// ------------------------------------------------------------------ throughput
function showThroughput() {
  setNav("throughput");
  view.innerHTML = `<div class="tp-page">
    <div class="tp-stage"><canvas class="tp-chart" id="tp-chart"></canvas>
    <div class="tp-cross" id="tp-cross"></div><div class="tl-tip" id="tp-tip"></div>
    <div class="tp-hero"><div><div class="tp-big idle" id="tp-now">0</div><div class="tp-unit">generated tokens / second now</div></div>
      <div><div class="tp-big pf idle" id="tp-pf">0</div><div class="tp-unit">prefill tokens / second (10 s)</div></div>
      <div class="tp-side">
        <div><b id="tp-10s">0</b><span>tok/s, last 10 s</span></div>
        <div><b id="tp-peak">0</b><span>peak second, 10 min</span></div>
        <div><b id="tp-min">0</b><span>tokens, last minute</span></div>
        <div><b id="tp-flight">0</b><span id="tp-phases">calls in flight</span></div>
      </div></div></div>
    <h2>Per request: what one user would feel <button class="info-btn" id="pr-info-btn" title="How to read this">ⓘ</button></h2>
    <dialog id="pr-info" class="info-dialog"><h3>Per request: what one user would feel</h3>
      <p>Each dot: one model call that ended (bigger: more tokens); speed from its first token to its end, white line:
      running median.</p>
      <p>Ranges: average adult reading is 238 words a minute, about 5 tok/s
      (<a href="https://doi.org/10.1016/j.jml.2019.104047" target="_blank">Brysbaert 2019</a>); about 10 tok/s is a comfortable floor
      (twice reading speed), above about 20 more speed only shortens the wait for the whole answer
      (<a href="https://arxiv.org/abs/2404.16283" target="_blank">Andes</a>); 40 tok/s (25 ms a token) is a strict interactive target
      (<a href="https://arxiv.org/abs/2407.07000" target="_blank">Etalon</a>). An agent does not read: for it, faster is always better.</p>
      <p>TTFT: under 1 s the flow of thought holds, over 10 s attention is lost
      (<a href="https://www.nngroup.com/articles/response-times-3-important-limits/" target="_blank">Nielsen</a>); agents send long
      contexts, so prefill takes longer.</p>
      <form method="dialog"><button autofocus>Close</button></form></dialog>
    <div class="pr-wrap">
      <div class="pr-gauges">
        <div class="panel pr-gauge"><canvas id="pr-g-speed" height="112"></canvas>
          <div class="pr-big" id="pr-g-speed-big">–</div><div class="muted pr-what">tok/s per request (median, last minute)</div>
          <div class="pr-band" id="pr-g-speed-band"></div><div class="pr-figs" id="pr-g-speed-figs"></div></div>
        <div class="panel pr-gauge"><canvas id="pr-g-ttft" height="112"></canvas>
          <div class="pr-big" id="pr-g-ttft-big">–</div><div class="muted pr-what">s time to first token (median, last minute)</div>
          <div class="pr-band" id="pr-g-ttft-band"></div><div class="pr-figs" id="pr-g-ttft-figs"></div></div>
      </div>
      <div class="panel pr-charts"><canvas id="pr-speed" height="225"></canvas><canvas id="pr-ttft" height="185" style="margin-top:10px"></canvas></div>
    </div>
    <h2>Requests: where the tokens go</h2>
    <div class="panel tl-wrap"><canvas id="tp-tl" height="60"></canvas><div class="tl-tip" id="tp-tl-tip"></div></div>
    <div class="tl-legend"><span><i style="background:#f5b74e"></i>time to first token</span>
      <span><i style="background:#b38cff"></i>thinking</span><span><i style="background:#5aa9ff"></i>writing (answer, tool calls)</span>
      <span>brighter: more tokens in that second</span><span>blank: no request in that lane</span></div>
    <h2>Runs</h2><div class="panel" id="tp-runs"><p class="muted" style="padding:12px">No model calls right now.</p></div>
    <p class="muted" id="tp-state" style="font-size:12px"></p></div>`;
  const el = (id) => document.getElementById(id);
  const PREFILL_COLOR = "#f5b74e";  // as prefill in the agents' timeline
  const fmt = (n) => Math.round(n).toLocaleString("en-US").replace(/,/g, "\u2009");
  // the figures: groups of three set apart by a small margin (in a monospace font any space character is a full digit wide)
  const groups = (n) => Math.round(n).toLocaleString("en-US").split(",").map((g, i) => i ? `<i>${g}</i>` : g).join("");
  let prefill = [], chartLayout = null;
  let history = [], raf = null, timeline = [], tlLayout = null, calls = [];
  // Per request: decode speed bands (tok/s) and TTFT bands (s); sources in the note under the charts
  const SPEED_BANDS = [[0, 5, "#ff6b6b", "slower than reading"], [5, 10, "#ff9f43", "reading pace"],
    [10, 20, "#f5d04e", "comfortable to read"], [20, 40, "#9be37a", "faster than reading"], [40, Infinity, "#3ecf8e", "interactive target"]];
  const TTFT_BANDS = [[0, 1, "#3ecf8e", "flow holds"], [1, 10, "#f5b74e", "noticeable wait"], [10, Infinity, "#ff6b6b", "attention lost"]];
  const bandOf = (bands, v) => bands.find(([a, b]) => v >= a && v < b) || bands[bands.length - 1];
  const SP_LO = 1, TT_LO = 0.1;
  const logPos = (v, lo, hi) => Math.max(0, Math.min(1, Math.log(Math.max(v, lo) / lo) / Math.log(hi / lo)));
  const canvas2d = (id) => {
    const c = el(id);
    if (!c) return null;
    if (!c.dataset.h) c.dataset.h = c.getAttribute("height");  // the CSS height: c.height below becomes device pixels
    const dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = Number(c.dataset.h);
    c.style.height = `${h}px`; c.width = w * dpr; c.height = h * dpr;
    const g = c.getContext("2d");
    g.scale(dpr, dpr);
    g.font = "11px " + getComputedStyle(document.documentElement).getPropertyValue("--mono");
    return { g, w, h };
  };
  const spread = (vs) => {  // p10, p50, p90 of a list, or null
    if (!vs.length) return null;
    const v = [...vs].sort((x, y) => x - y), at = (q) => v[Math.min(v.length - 1, Math.floor(q * v.length))];
    return [at(0.1), at(0.5), at(0.9)];
  };
  // A half dial on a log scale, good on the right: reversed for TTFT (shorter is better)
  const drawGauge = (id, bands, lo, hi, ticks, stats, reversed, fmt, unit, empty) => {
    const cv = canvas2d(id);
    if (!cv) return;
    const { g, w, h } = cv, cx = w / 2, cy = h - 8, r = Math.min(w / 2 - 30, h - 26);
    const ang = (v) => Math.PI + Math.PI * (reversed ? 1 - logPos(v, lo, hi) : logPos(v, lo, hi));
    const arc = (a, b) => { const x = ang(a), y = ang(b); g.beginPath(); g.arc(cx, cy, r, Math.min(x, y), Math.max(x, y, Math.min(x, y) + 0.02)); };
    for (const [a, b, col] of bands) { arc(Math.max(a, lo), Math.min(b, hi)); g.strokeStyle = col; g.globalAlpha = 0.35; g.lineWidth = 14; g.stroke(); }
    g.globalAlpha = 1; g.fillStyle = "#8f8f8f"; g.textAlign = "center";
    for (const v of ticks) { const a = ang(v); g.fillText(String(v), cx + Math.cos(a) * (r + 16), cy + Math.sin(a) * (r + 16) + 4); }
    g.textAlign = "left";
    if (stats) {  // the spread of the last minute, then the median as the needle
      arc(stats[0], stats[2]); g.strokeStyle = bandOf(bands, stats[1])[2]; g.lineWidth = 14; g.stroke();
      const a = ang(stats[1]);
      g.beginPath(); g.moveTo(cx, cy); g.lineTo(cx + Math.cos(a) * (r + 6), cy + Math.sin(a) * (r + 6));
      g.strokeStyle = "#e6e6e6"; g.lineWidth = 3; g.lineCap = "round"; g.stroke();
      g.beginPath(); g.arc(cx, cy, 5, 0, 2 * Math.PI); g.fillStyle = "#e6e6e6"; g.fill();
    }
    const band = stats ? bandOf(bands, stats[1]) : null;
    el(`${id}-big`).textContent = stats ? fmt(stats[1]) : "–";
    el(`${id}-big`).style.color = band ? band[2] : "";
    el(`${id}-band`).textContent = band ? band[3] : empty;
    el(`${id}-band`).style.color = band ? band[2] : "";
    el(`${id}-figs`).textContent = stats ? `spread (p10 to p90): ${fmt(stats[0])} to ${fmt(stats[2])} ${unit}` : "";
  };
  // calls over the last 5 minutes on a log scale; flip: high values at the bottom (TTFT: long waits down, like slow speed)
  const scatter = (id, bands, lo, hiMin, value, unit, ticks, flip = false) => {
    const cv = canvas2d(id);
    if (!cv) return;
    const { g, w, h } = cv, L = 40, R = 150, T = 4, B = 16, n = 300;
    const hi = Math.max(hiMin, ...calls.map(value)) * 1.1;
    const y = (v) => T + (h - T - B) * (flip ? logPos(v, lo, hi) : 1 - logPos(v, lo, hi));
    const x = (ago) => L + (w - L - R) * (1 - ago / n);
    for (const [a, b, col, label] of bands) {  // the ranges behind the dots
      const ya = y(Math.max(a, lo)), yb = y(Math.min(b, hi)), top = Math.min(ya, yb), bot = Math.max(ya, yb);
      if (bot <= top) continue;
      g.globalAlpha = 0.09; g.fillStyle = col; g.fillRect(L, top, w - L - R, bot - top);
      g.globalAlpha = 0.9; g.fillRect(w - R + 6, top + 1, 3, bot - top - 2);
      g.fillStyle = col; if (bot - top > 11) g.fillText(label, w - R + 14, (top + bot) / 2 + 4);
    }
    g.globalAlpha = 1; g.fillStyle = "#8f8f8f";
    for (const v of ticks) if (v >= lo && v <= hi) g.fillText(`${v}${unit}`, 0, y(v) + 4);
    for (let m = 5; m >= 0; m--) g.fillText(m ? `-${m} min` : "now", Math.max(L, x(m * 60) - (m ? 18 : 24)), h - 3);
    for (const c of calls) {
      const v = value(c);
      g.beginPath(); g.arc(x(c[0]), y(v), Math.min(7, 1.5 + Math.sqrt(c[3]) / 6), 0, 2 * Math.PI);
      g.fillStyle = bandOf(bands, v)[2]; g.globalAlpha = 0.7; g.fill();
    }
    g.globalAlpha = 1;
    const pts = [];  // running median: the calls of the 30 s before each 5 s step
    for (let ago = n; ago >= 0; ago -= 5) {
      const vs = calls.filter((c) => c[0] >= ago && c[0] < ago + 30).map(value).sort((a, b) => a - b);
      if (vs.length >= 3) pts.push([x(ago), y(vs[Math.floor(vs.length / 2)])]);
    }
    if (pts.length > 1) {
      g.beginPath(); pts.forEach(([px, py], i) => (i ? g.lineTo(px, py) : g.moveTo(px, py)));
      g.strokeStyle = "rgba(230,230,230,.85)"; g.lineWidth = 2; g.stroke();
    }
    if (!calls.length) { g.fillStyle = "#8f8f8f"; g.fillText("No finished model calls in the last 5 minutes.", L + 8, T + 16); }
  };
  const drawPerRequest = () => {
    const recent = calls.filter((c) => c[0] < 60);  // the last minute, as the MCP per_request
    const none = "no finished calls in the last minute";
    drawGauge("pr-g-speed", SPEED_BANDS, SP_LO, 200, [1, 5, 10, 20, 40, 100, 200], spread(recent.map((c) => c[1])), false,
      (v) => String(Math.round(v)), "tok/s", none);
    drawGauge("pr-g-ttft", TTFT_BANDS, TT_LO, 60, [0.1, 1, 10, 60], spread(recent.map((c) => c[2])), true,
      (v) => (v < 10 ? v.toFixed(1) : String(Math.round(v))), "s", none);
    scatter("pr-speed", SPEED_BANDS, SP_LO, 100, (c) => c[1], " t/s", [1, 5, 10, 20, 40, 100, 200, 500]);
    scatter("pr-ttft", TTFT_BANDS, TT_LO, 30, (c) => c[2], " s", [0.1, 1, 10, 60], true);
  };
  el("pr-info-btn").addEventListener("click", () => el("pr-info").showModal());
  el("pr-info").addEventListener("click", (e) => { if (e.target.id === "pr-info") e.target.close(); });  // click outside
  const TL = { p: [245, 183, 78], t: [179, 140, 255], w: [90, 169, 255] }, ROW = 13, HEAD = 18, LEFT = 28, AXIS = 18;
  const drawTimeline = () => {  // one row per lane of calls (the relay packs them), one column per second; groups per run
    const c = el("tp-tl");
    if (!c) return;
    const groups = [];
    for (const r of timeline) {
      const g = groups[groups.length - 1];
      if (g && g.run_id === r.run_id) g.rows.push(r); else groups.push({ run_id: r.run_id, label: `${r.model ?? ""} · ${r.benchmark ?? ""}`, rows: [r] });
    }
    for (const grp of groups) grp.slots = grp.rows.map((r) => [r]);
    const n = timeline.length ? timeline[0].phases.length : 300;
    const h = Math.max(60, groups.length * HEAD + groups.reduce((sum, x) => sum + x.slots.length, 0) * ROW + AXIS + 4);
    const dpr = window.devicePixelRatio || 1, w = c.clientWidth;
    c.style.height = `${h}px`; c.width = w * dpr; c.height = h * dpr;
    const g = c.getContext("2d");
    g.scale(dpr, dpr);
    const css = getComputedStyle(document.documentElement);
    g.font = "11px " + css.getPropertyValue("--mono");
    if (!timeline.length) {
      g.fillStyle = css.getPropertyValue("--muted"); g.fillText("No model calls in the last 5 minutes.", 0, 24);
      tlLayout = null; return;
    }
    const cw = (w - LEFT) / n;
    const nonzero = timeline.flatMap((r) => r.tokens.filter((v) => v > 0)).sort((a, b) => a - b);
    const cap = Math.max(10, nonzero.length ? nonzero[Math.floor(nonzero.length * 0.95)] : 10);
    const slotsAt = [];
    let y = 0;
    for (const grp of groups) {
      g.fillStyle = css.getPropertyValue("--text"); g.fillText(grp.label, 0, y + 13);
      y += HEAD;
      for (const rows of grp.slots) {
        g.fillStyle = css.getPropertyValue("--panel2"); g.fillRect(LEFT, y + 1, w - LEFT, ROW - 2);
        for (const r of rows) {
          for (let i = 0; i < n; i++) {
            const ph = r.phases[i];
            if (ph === ".") continue;
            const [cr, cg, cb] = TL[ph];
            const a = ph === "p" ? 0.85 : 0.22 + 0.78 * Math.min(1, r.tokens[i] / cap);
            g.fillStyle = `rgba(${cr},${cg},${cb},${a})`;
            g.fillRect(LEFT + i * cw, y + 1, Math.ceil(cw), ROW - 2);
          }
        }
        slotsAt.push({ y, rows });
        y += ROW;
      }
    }
    g.fillStyle = css.getPropertyValue("--muted");
    for (let m = 5; m >= 0; m--) {
      const x = LEFT + (n - 1 - m * 60) * cw;
      g.fillRect(x, y + 2, 1, 4);
      g.fillText(m ? `-${m} min` : "now", Math.max(0, Math.min(x - 12, w - 26)), y + 16);
    }
    tlLayout = { slotsAt, cw, n, cap };
  };
  el("tp-tl").addEventListener("mousemove", (event) => {
    const tip = el("tp-tl-tip");
    if (!tlLayout) { tip.style.display = "none"; return; }
    const box = event.target.getBoundingClientRect(), x = event.clientX - box.left, y = event.clientY - box.top;
    const slot = tlLayout.slotsAt.find((o) => y >= o.y && y < o.y + ROW);
    const i = Math.floor((x - LEFT) / tlLayout.cw);
    if (!slot || i < 0 || i >= tlLayout.n) { tip.style.display = "none"; return; }
    const r = slot.rows.find((row) => row.phases[i] !== ".") || slot.rows[slot.rows.length - 1];
    const ph = { ".": "no model call", p: "time to first token", t: "thinking", w: "writing" }[r.phases[i]];
    const call = [...r.tasks].reverse().find((c) => c.at <= i);
    tip.textContent = `${(call && call.task) ?? "(task not known)"} · ${tlLayout.n - 1 - i} s ago · ${ph}` + (r.tokens[i] ? ` · ${r.tokens[i]} tok` : "");
    tip.style.display = "block";
    tip.style.left = `${Math.min(x + 16, box.width - tip.offsetWidth)}px`; tip.style.top = `${y + 18}px`;
  });
  el("tp-tl").addEventListener("mouseleave", () => (el("tp-tl-tip").style.display = "none"));
  // The big numbers behave like the peak marker of a level meter: a number rises to a new peak, rests there
  // for HOLD_SEC, sagging about 1.5% a second, then drops to the current level (to zero at once); changes within BAND are ignored, so it stands still between.
  const RISE_SEC = 0.1, FALL_SEC = 0.35, HOLD_SEC = 2, BAND = 0.05, SAG = 0.015;  // up fast, down slower
  const dials = { "tp-now": { shown: 0, target: 0, goal: 0, hold: 0 }, "tp-pf": { shown: 0, target: 0, goal: 0, hold: 0 } };
  let lastFrame = null;
  const ease = (ts) => {
    const dt = lastFrame == null ? 0.016 : Math.min(0.1, (ts - lastFrame) / 1000);
    lastFrame = ts;
    let moving = false;
    for (const [id, dial] of Object.entries(dials)) {
      const band = Math.max(2, BAND * dial.goal);
      if (dial.target === 0) { dial.goal = dial.shown = 0; dial.hold = 0; }  // nothing flows: zero at once
      if (dial.target > dial.goal + band) { dial.goal = dial.target; dial.hold = ts + HOLD_SEC * 1000; }  // a new peak
      else if (dial.target < dial.goal - band) {
        if (ts >= dial.hold) { dial.goal = dial.target; dial.hold = ts + HOLD_SEC * 1000; }  // rested: drop, rest again
        else { dial.goal = Math.max(dial.target, dial.goal - Math.max(2, SAG * dial.goal) * dt); moving = true; }  // resting on the peak, sagging a little
      }
      dial.shown += (dial.goal - dial.shown) * (1 - Math.exp(-dt / (dial.goal > dial.shown ? RISE_SEC : FALL_SEC)));
      if (Math.abs(dial.goal - dial.shown) < 0.5) dial.shown = dial.goal; else moving = true;
      const node = el(id);
      if (!node) { raf = null; return; }
      const digits = String(Math.round(dial.shown));  // large: no thousands separator
      if (digits !== dial.text) {  // five places: leading zeros, faint, fill the box
        dial.text = digits;
        node.innerHTML = `<span class="lead">${"0".repeat(Math.max(0, 5 - digits.length))}</span>${digits}`;
      }
      node.classList.toggle("idle", dial.goal === 0 && dial.shown < 0.5);
    }
    if (moving) raf = requestAnimationFrame(ease); else { raf = null; lastFrame = null; }
  };
  const draw = () => {
    const c = el("tp-chart");
    if (!c) return;
    const dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
    c.width = w * dpr; c.height = h * dpr;
    const g = c.getContext("2d");
    g.scale(dpr, dpr);
    const css = getComputedStyle(document.documentElement);
    const n = 600, max = Math.max(10, ...history) * 1.35, pad = 52;  // some headroom: the figures on top may cover half the line
    const pmax = Math.max(10, ...prefill) * 1.35;
    const x = (i) => pad + (i / (n - 1)) * (w - pad - 24), y = (v) => h - 18 - (v / max) * (h - 30);
    const py = (v) => h - 18 - (v / pmax) * (h - 30);
    g.strokeStyle = css.getPropertyValue("--line"); g.fillStyle = css.getPropertyValue("--muted");
    g.font = "11px " + css.getPropertyValue("--mono"); g.lineWidth = 1;
    for (const f of [0.25, 0.5, 0.75, 1]) {
      const v = (max / 1.15) * f;
      g.beginPath(); g.moveTo(pad, y(v)); g.lineTo(w - 24, y(v)); g.stroke();
      g.fillText(fmt(v), 24, y(v) - 3);
      g.textAlign = "right"; g.fillStyle = PREFILL_COLOR;
      g.fillText(fmt((pmax / max) * v), w - 28, y(v) - 3);
      g.textAlign = "left"; g.fillStyle = css.getPropertyValue("--muted");
    }
    for (const [label, i] of [["-10 min", 0], ["-5 min", 300], ["now", n - 1]])
      g.fillText(label, Math.min(x(i), w - 46), h - 4);
    // one dot per second, and a 30 s moving average at half opacity, for each series
    const avg = (vs) => vs.map((_, i) => { const w = vs.slice(Math.max(0, i - 29), i + 1); return w.reduce((t, v) => t + v, 0) / w.length; });
    const series = (vs, yf, color) => {
      const off = n - vs.length;
      g.fillStyle = color; g.globalAlpha = 0.75;
      vs.forEach((v, i) => { if (v < 0.5) return; g.beginPath(); g.arc(x(off + i), yf(v), 1.6, 0, 2 * Math.PI); g.fill(); });  // no dot for 0
      g.globalAlpha = 0.5; g.beginPath();
      avg(vs).forEach((v, i) => (i ? g.lineTo : g.moveTo).call(g, x(off + i), yf(v)));
      g.strokeStyle = color; g.lineWidth = 2.5; g.stroke(); g.globalAlpha = 1;
    };
    const pf = prefill.slice(-n);
    if (pf.some((v) => v > 0)) series(pf, py, PREFILL_COLOR);
    const pts = history.slice(-n);
    chartLayout = { x0: pad, x1: w - 24, n, gen: pts, genAvg: avg(pts), pf, pfAvg: avg(pf) };  // for the tooltip
    if (pts.length) series(pts, y, css.getPropertyValue("--text").trim());  // white, as the large number
  };
  el("tp-chart").addEventListener("mousemove", (event) => {  // the second under the mouse
    const tip = el("tp-tip"), cross = el("tp-cross"), L = chartLayout;
    const box = event.target.getBoundingClientRect(), mx = event.clientX - box.left;
    const i = L ? Math.round(((mx - L.x0) / (L.x1 - L.x0)) * (L.n - 1)) : -1;
    if (!L || i < 0 || i >= L.n) { tip.style.display = cross.style.display = "none"; return; }
    const at = (vs, j) => { const k = j - (L.n - vs.length); return k >= 0 && k < vs.length ? vs[k] : null; };
    const g = at(L.gen, i), ga = at(L.genAvg, i), p = at(L.pf, i), pa = at(L.pfAvg, i);
    if (g == null && p == null) { tip.style.display = cross.style.display = "none"; return; }
    const ago = L.n - 1 - i, when = ago >= 60 ? `${Math.floor(ago / 60)} min ${ago % 60} s ago` : `${ago} s ago`;
    tip.innerHTML = `<div class="muted">${when}</div>` +
      (g != null ? `<div style="color:var(--text)">generated ${fmt(g)} tok/s · 30 s avg ${fmt(ga)}</div>` : "") +
      (p != null ? `<div style="color:${PREFILL_COLOR}">prefill ${fmt(p)} tok/s · 30 s avg ${fmt(pa)}</div>` : "");
    const cx = L.x0 + (i / (L.n - 1)) * (L.x1 - L.x0);
    cross.style.display = "block"; cross.style.left = `${cx}px`;
    tip.style.display = "block";
    const left = cx + 14 + tip.offsetWidth > box.width ? cx - 14 - tip.offsetWidth : cx + 14;
    tip.style.left = `${left}px`; tip.style.top = `${Math.max(8, event.clientY - box.top - tip.offsetHeight - 10)}px`;
  });
  el("tp-chart").addEventListener("mouseleave", () => { el("tp-tip").style.display = el("tp-cross").style.display = "none"; });
  const runs = (list) => {
    if (!list.length) { el("tp-runs").innerHTML = '<p class="muted" style="padding:12px">No model calls right now.</p>'; return; }
    const top = Math.max(1, ...list.map((r) => r.tok_s));
    el("tp-runs").innerHTML = `<table><thead><tr><th>Run</th><th>Model</th><th>Benchmark</th><th>Calls in flight</th><th>tok/s (10 s)</th><th></th></tr></thead><tbody>` +
      list.map((r) => `<tr><td class="mono"><a href="#/run/${esc(r.run_id)}">${esc(r.run_id)}</a></td><td>${esc(r.model ?? "")}</td>
        <td>${esc(r.benchmark ?? "")}</td><td>${r.in_flight}</td><td class="mono">${fmt(r.tok_s)}</td>
        <td style="width:30%"><div class="tp-bar"><i style="width:${(100 * r.tok_s) / top}%"></i></div></td></tr>`).join("") +
      "</tbody></table>";
  };
  const connect = () => {
    const ws = (throughputSocket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/throughput/live`));
    ws.onopen = () => { el("tp-state").textContent = "live"; };
    ws.onmessage = (event) => {
      const m = JSON.parse(event.data);
      if (m.history) history = m.history;
      if (m.second !== undefined) { history.push(m.second); if (history.length > 600) history.shift(); }
      dials["tp-now"].target = m.tok_s;            // the last 3 s
      dials["tp-pf"].target = m.prefill_tok_s || 0;  // the last 10 s
      if (m.prefill_history) prefill = m.prefill_history;
      if (!raf) raf = requestAnimationFrame(ease);
      el("tp-10s").innerHTML = groups(m.tok_s_10s);
      el("tp-peak").innerHTML = groups(m.peak_tok_s);
      el("tp-min").innerHTML = groups(m.tokens_last_min);
      el("tp-flight").textContent = m.in_flight;
      el("tp-phases").textContent = `calls in flight: ${m.waiting} waiting, ${m.thinking} thinking, ${m.writing} writing`;
      if (m.history || m.second !== undefined) { draw(); runs(m.runs); }
      if (m.timeline) { timeline = m.timeline; drawTimeline(); }
      if (m.calls) { calls = m.calls; drawPerRequest(); }
    };
    ws.onclose = () => {  // the app restarted or the network dropped: try again
      if (throughputSocket !== ws) return;
      el("tp-state").textContent = "connection lost, reconnecting...";
      setTimeout(() => { if (throughputSocket === ws) connect(); }, 2000);
    };
  };
  connect();
  window.addEventListener("resize", () => { draw(); drawTimeline(); drawPerRequest(); });
}

// ------------------------------------------------------------------ runs
async function showRuns() {
  setNav("runs");
  const [runs, models] = await Promise.all([api("/api/runs"), api("/api/models")]);
  const name = Object.fromEntries(models.map((m) => [m.model_id, m.name]));
  let html = `<h1>Runs</h1><p class="sub">Every run, newest first.</p><div class="panel"><table><thead><tr>
    <th>Started</th><th>Model</th><th>Benchmark</th><th>Agent</th><th>State</th><th>Tasks</th><th>Score</th></tr></thead><tbody>`;
  for (const r of runs) {
    const b = benchmarks.find((x) => x.key === r.benchmark_key);
    html += `<tr><td class="mono"><a href="#/run/${esc(r.run_id)}">${esc(r.created_at)}</a></td><td>${esc(name[r.model_id])}</td>
      <td>${esc(b ? b.title : r.benchmark_key)}</td><td class="mono">${esc(r.agent)}</td>
      <td>${runBadge(r)}</td><td>${ofTasks(r)}</td><td class="mono">${scoreText(r)}</td></tr>`;
  }
  if (!runs.length) html += `<tr><td colspan="7" class="muted">No runs yet.</td></tr>`;
  view.innerHTML = html + "</tbody></table></div>";
}

async function showRun(runId) {
  setNav("runs");
  const [d, config, llm] = await Promise.all([api(`/api/runs/${encodeURIComponent(runId)}`), api("/api/config"),
    api(`/api/runs/${encodeURIComponent(runId)}/llm?by_task=true`).catch(() => null)]);
  const r = d.run;
  const active = ACTIVE.has(r.state);
  if (pendingConc && (pendingConc.run !== r.run_id || pendingConc.value === d.concurrency || !active)) pendingConc = null;
  const pending = pendingConc ? pendingConc.value : null;
  const c = d.counts || {};
  let html = `<div class="row" style="justify-content:space-between">
    <div><h1>${esc(d.benchmark.title)} <span class="muted">·</span> ${esc(d.model.name)}</h1>
    <p class="sub">${runBadge(r)} agent <span class="mono">${esc(r.agent)}</span> · run <span class="mono">${esc(r.run_id)}</span> · Harbor job <span class="mono">${esc(r.harbor_job_id)}</span></p></div>
    <div class="row"><a class="btn" href="/static/live.html?run=${encodeURIComponent(r.run_id)}" target="_blank">Live view</a>
    ${config.viewer_url ? `<a class="btn" href="${esc(config.viewer_url)}" target="_blank">Transcripts</a>` : ""}</div></div>`;
  if (d.harbor_error) html += `<div class="note err">Harbor could not be read: ${esc(d.harbor_error)}. The figures below are the last ones seen.</div>`;
  if (d.benchmark.note) html += `<div class="note">${esc(d.benchmark.note)}</div>`;
  if (r.partial) html += `<div class="note">Test run: ${r.n_tasks} of the benchmark's ${r.n_benchmark_tasks} tasks. Its score covers only these tasks and is not an index result.</div>`;
  html += `<div class="kpis">
    <div class="kpi${r.outcome === "failed" ? " bad" : ""}"><b>${scoreText(r)}</b><span>${r.outcome === "failed" ? "every task ended in an error" : r.partial ? `score of these ${r.n_tasks} tasks (test)` : `score (all ${r.n_tasks} tasks)`}</span></div>
    <div class="kpi"><b>${r.n_finished}/${r.n_tasks}</b><span>finished</span></div>
    <div class="kpi"><b>${c.n_running ?? "–"}</b><span>running now</span></div>
    <div class="kpi"><b>${(c.n_queued ?? 0) + (c.n_paused ?? 0)}</b><span>waiting</span></div>
    <div class="kpi"><b>${r.n_timeouts ?? 0}</b><span>timeouts (scored 0)</span></div>
    <div class="kpi${r.n_errors ? " bad" : ""}"><b>${r.n_errors}</b><span>errors</span></div></div>`;
  if (r.outcome === "failed") html += `<div class="note err">Every finished task ended in an error, so the score is no result. Usually the setup is the cause, not the model: open a task below for its exception, fix the cause, then Retry errors.</div>`;
  html += `<div class="panel row" style="justify-content:space-between">
    <div class="conc"><label for="conc" style="display:inline">Tasks at once</label>
      <input id="conc" type="range" min="1" max="64" value="${pending ?? d.concurrency ?? 1}" ${active && d.concurrency ? "" : "disabled"}>
      <output id="conc-out">${pending !== null ? `${pending} <span class="muted">(now ${d.concurrency}, click Apply)</span>` : d.concurrency ?? "–"}</output>
      <button id="conc-apply" ${active && d.concurrency ? "" : "disabled"} title="${active ? "" : "the run is not active"}">Apply</button></div>
    <div class="row">
      <button data-act="pause" ${r.state === "running" || r.state === "queued" ? "" : "disabled"}>Pause</button>
      <button data-act="resume" ${r.state === "paused" ? "" : "disabled"}>Resume</button>
      <button data-act="retry-errors" ${r.n_errors && !active ? "" : "disabled"} title="start the tasks that ended in an error again (not the timeouts: those are the model's result)">Retry errors</button>
      <button data-act="cancel" class="danger" ${active ? "" : "disabled"}>Cancel</button></div></div>`;
  if (llm && llm.relay) {
    const num = (v, unit = "") => (v === null || v === undefined ? "–" : `${v}${unit}`);
    const k = (n) => (n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n));
    html += `<h2>Model calls</h2><div class="kpis">
      <div class="kpi"><b>${llm.in_flight}</b><span>in flight (${llm.thinking_now} thinking)</span></div>
      <div class="kpi"><b>${llm.tok_s_now}</b><span>tok/s now (whole run)</span></div>
      <div class="kpi"><b>${num(llm.ttft_p50_sec, " s")}</b><span>TTFT p50 (p90 ${num(llm.ttft_p90_sec, " s")})</span></div>
      <div class="kpi"><b>${num(llm.tok_s_p50)}</b><span>tok/s per call, p50</span></div>
      <div class="kpi"><b>${num(llm.call_sec_p50, " s")}</b><span>call p50 (max ${num(llm.call_sec_max, " s")})</span></div>
      <div class="kpi"><b>${llm.calls}</b><span>calls (${llm.errors} failed, ${llm.length_stops} cut)</span></div>
      <div class="kpi"><b>${k(llm.completion_tokens)}</b><span>output tokens (${k(llm.reasoning_tokens)} reasoning)</span></div>
      <div class="kpi"><b>${k(llm.prompt_tokens)}</b><span>prompt tokens (${k(llm.cached_tokens)} cached)</span></div></div>`;
    const rows = (llm.tasks || []).filter((t) => t.calls || t.in_flight);
    if (rows.length) {
      html += `<div class="panel" style="margin-bottom:16px"><table><thead><tr><th>Task</th><th>Now</th><th>Calls</th><th>TTFT p50</th><th>tok/s p50</th><th>Call p50</th><th>Output tok</th><th>Failed</th></tr></thead><tbody>`;
      for (const t of rows) {
        const now_ = t.now && t.in_flight ? `<span class="state ${t.now.phase === "writing" ? "running" : t.now.phase === "thinking" ? "paused" : "queued"}">${esc(t.now.phase)} ${t.now.elapsed_sec}s</span> ${t.now.tokens} tok` : "";
        html += `<tr><td class="mono">${esc(t.task ?? "(not attributed)")}</td><td>${now_}</td><td>${t.calls}</td><td class="mono">${num(t.ttft_p50_sec, " s")}</td>
          <td class="mono">${num(t.tok_s_p50)}</td><td class="mono">${num(t.call_sec_p50, " s")}</td><td class="mono">${k(t.completion_tokens)}</td><td>${t.errors || ""}</td></tr>`;
      }
      html += "</tbody></table></div>";
    }
  }
  const errors = Object.entries(d.error_types || {});
  if (errors.length) html += `<h2>Errors by type</h2><div class="panel row">${errors.map(([k, n]) => `<span class="mono">${esc(k)}: ${n}</span>`).join(" · ")}</div>`;
  html += `<h2>Tasks</h2><div class="panel"><table><thead><tr><th>Task</th><th>State</th><th>Phase</th><th>Reward</th><th>Error</th><th>Attempts</th></tr></thead><tbody>`;
  for (const t of d.tasks) {
    const cls = t.reward === null ? "" : t.reward >= 1 ? "reward1" : t.reward <= 0 ? "reward0" : "";
    html += `<tr><td class="mono">${esc(t.task)}</td><td>${taskBadge(t)}</td>
      <td class="mono">${esc(t.phase ?? "")}</td><td class="mono ${cls}">${t.reward === null ? "–" : t.reward.toFixed(3)}</td>
      <td class="mono">${esc(t.error_type ?? "")}</td><td>${t.attempts}</td></tr>`;
  }
  view.innerHTML = html + "</tbody></table></div>";
  const slider = document.getElementById("conc");
  slider.addEventListener("input", () => {
    const changed = parseInt(slider.value, 10) !== d.concurrency;
    pendingConc = changed ? { run: r.run_id, value: parseInt(slider.value, 10) } : null;
    document.getElementById("conc-out").innerHTML = changed
      ? `${slider.value} <span class="muted">(now ${d.concurrency}, click Apply)</span>` : slider.value;
  });
  slider.addEventListener("pointerdown", () => (sliderHeld = true));
  window.addEventListener("pointerup", () => (sliderHeld = false), { once: true });
  document.getElementById("conc-apply").addEventListener("click", async () => {
    try {
      await api(`/api/runs/${r.run_id}/concurrency`, { method: "POST", body: { concurrency: parseInt(slider.value, 10) } });
      pendingConc = null;
      toast(`Tasks at once: ${slider.value}`); route();
    } catch (error) { toast(error.message, true); }
  });
  view.querySelectorAll("[data-act]").forEach((button) => button.addEventListener("click", async () => {
    const act = button.dataset.act;
    if (act === "cancel" && !confirm("Cancel the run? Running tasks are stopped.")) return;
    try {
      const out = await api(`/api/runs/${r.run_id}/${act}`, { method: "POST", body: act === "cancel" ? { force: true } : undefined });
      toast(act === "retry-errors" ? `Started again: ${out.retried.length} tasks` : `${act}: done`);
      route();
    } catch (error) { toast(error.message, true); }
  }));
  // refresh, but never under a finger on the slider
  const refresh = () => (sliderHeld ? (timer = setTimeout(refresh, 500)) : route());
  if (active) timer = setTimeout(refresh, 3000);
}

// ------------------------------------------------------------------ endpoints and models
async function showSetup() {
  setNav("setup");
  const [endpoints, models, runs] = await Promise.all([api("/api/endpoints"), api("/api/models"), api("/api/runs")]);
  const epName = Object.fromEntries(endpoints.map((e) => [e.endpoint_id, e.name]));
  const runCount = {};
  runs.forEach((r) => { runCount[r.model_id] = (runCount[r.model_id] || 0) + 1; });
  const editButton = (kind, id) => `<button class="small" data-edit="${kind}" data-id="${esc(id)}">Edit</button>`;
  view.innerHTML = `<h1>Endpoints and models</h1>
  <p class="sub">An endpoint is any OpenAI-compatible API; a model is one model it serves, with the sampling values its publisher recommends.</p>
  <div class="grid2">
   <div class="panel"><h2 style="margin-top:0">Endpoints</h2>
    <table><thead><tr><th>Name</th><th>Base URL</th><th></th></tr></thead><tbody>
    ${endpoints.map((e) => `<tr><td>${esc(e.name)}</td><td class="mono">${esc(e.base_url)}</td><td>${editButton("endpoint", e.endpoint_id)}</td></tr>`).join("") || '<tr><td colspan="3" class="muted">None yet.</td></tr>'}
    </tbody></table>
    <h2>Add an endpoint</h2>
    <form id="ep-form">
     <label>Name<input name="name" required placeholder="gateway node A"></label>
     <label>Base URL (ends in /v1)<input name="base_url" required placeholder="https://10.0.0.5:8443/v1"></label>
     <label>API key (stored in a file, never shown again)<input name="api_key" type="password" required autocomplete="off"></label>
     <div><button class="primary">Add endpoint</button></div></form></div>
   <div class="panel"><h2 style="margin-top:0">Models</h2>
    <table><thead><tr><th>Name</th><th>Endpoint</th><th>Model name</th><th>Sampling</th><th>Context</th><th></th></tr></thead><tbody>
    ${models.map((m) => `<tr><td>${esc(m.name)}</td><td>${esc(epName[m.endpoint_id])}</td><td class="mono">${esc(m.served_model_name)}</td>
      <td class="mono">t=${m.temperature ?? "–"} p=${m.top_p ?? "–"} ${esc(m.reasoning_effort ?? "")}</td><td class="mono">${m.context_tokens}</td>
      <td>${editButton("model", m.model_id)}</td></tr>`).join("") || '<tr><td colspan="6" class="muted">None yet.</td></tr>'}
    </tbody></table>
    <h2>Add a model</h2>
    <form id="m-form">
     <label>Endpoint<select name="endpoint_id" id="m-endpoint" required>${endpoints.map((e) => `<option value="${esc(e.endpoint_id)}">${esc(e.name)}</option>`).join("")}</select></label>
     <label>Model the endpoint offers <span id="m-offered-state"></span>
      <select id="m-offered"><option value="">(loading ...)</option></select></label>
     <label>Model name the endpoint expects<input name="served_model_name" id="m-served" required list="m-offered-list"><datalist id="m-offered-list"></datalist></label>
     <label>Name in the index<input name="name" id="m-name" required></label>
     <div class="row"><label>Temperature<input name="temperature" type="number" step="0.05" min="0" max="2" value="1.0"></label>
      <label>top_p<input name="top_p" type="number" step="0.01" min="0.01" max="1" value="0.95"></label>
      <label>reasoning_effort<input name="reasoning_effort" placeholder="high (empty: none)"></label></div>
     <div class="row"><label>Context tokens<input name="context_tokens" id="m-context" type="number" min="1" required value="131072"></label>
      <label>Card (deploy profile path, optional)<input name="card" placeholder="nvidia-rtx-pro-6000-blackwell/..."></label></div>
     <div><button class="primary" ${endpoints.length ? "" : "disabled title='add an endpoint first'"}>Add model</button></div></form></div>
  </div>
  <dialog id="edit"><form id="edit-form" method="dialog"></form></dialog>`;
  view.querySelectorAll("[data-edit]").forEach((b) => b.addEventListener("click", () => {
    if (b.dataset.edit === "endpoint") editEndpoint(endpoints.find((e) => e.endpoint_id === b.dataset.id));
    else editModel(models.find((m) => m.model_id === b.dataset.id), endpoints, runCount[b.dataset.id] || 0);
  }));
  const submit = (id, path, convert) => document.getElementById(id).addEventListener("submit", async (event) => {
    event.preventDefault();
    const body = convert(Object.fromEntries(new FormData(event.target)));
    try { await api(path, { method: "POST", body }); toast("Added."); route(); } catch (error) { toast(error.message, true); }
  });
  // The models the chosen endpoint offers (GET {base_url}/models): pick one, or type a name.
  const epSelect = document.getElementById("m-endpoint");
  const offered = document.getElementById("m-offered");
  const offeredState = document.getElementById("m-offered-state");
  let offeredModels = [];
  async function loadOffered() {
    offeredModels = [];
    offered.innerHTML = '<option value="">(loading ...)</option>';
    offeredState.innerHTML = '<span class="spinner"></span>';
    if (!epSelect.value) { offered.innerHTML = '<option value="">(add an endpoint first)</option>'; offeredState.textContent = ""; return; }
    try {
      offeredModels = await api(`/api/endpoints/${encodeURIComponent(epSelect.value)}/models`);
      offered.innerHTML = `<option value="">${offeredModels.length ? `choose (${offeredModels.length} offered)` : "(the endpoint lists no models)"}</option>` +
        offeredModels.map((m) => `<option value="${esc(m.id)}">${esc(m.id)}${m.context_tokens ? ` · ${m.context_tokens} ctx` : ""}</option>`).join("");
      document.getElementById("m-offered-list").innerHTML = offeredModels.map((m) => `<option value="${esc(m.id)}">`).join("");
      offeredState.textContent = "";
    } catch (error) {
      offered.innerHTML = '<option value="">(could not list: type the name below)</option>';
      offeredState.innerHTML = `<span class="state error" title="${esc(error.message)}">${esc(error.message.slice(0, 160))}</span>`;
    }
  }
  offered.addEventListener("change", () => {
    const m = offeredModels.find((x) => x.id === offered.value);
    if (!m) return;
    document.getElementById("m-served").value = m.id;
    const name = document.getElementById("m-name");
    if (!name.value || name.dataset.auto) { name.value = m.id.split("/").pop(); name.dataset.auto = "1"; }
    if (m.context_tokens) document.getElementById("m-context").value = m.context_tokens;
  });
  document.getElementById("m-name").addEventListener("input", (e) => delete e.target.dataset.auto);
  epSelect.addEventListener("change", loadOffered);
  loadOffered();
  submit("ep-form", "/api/endpoints", (b) => b);
  submit("m-form", "/api/models", (b) => ({
    ...b,
    temperature: b.temperature === "" ? null : parseFloat(b.temperature),
    top_p: b.top_p === "" ? null : parseFloat(b.top_p),
    reasoning_effort: b.reasoning_effort || null,
    context_tokens: parseInt(b.context_tokens, 10),
    card: b.card || null,
  }));
}

// One dialog for both edits: fill the form, send the change (PATCH) or remove (DELETE), then show the page again.
function openEdit(title, fields, { save, remove, removeHint }) {
  const dialog = document.getElementById("edit");
  const form = document.getElementById("edit-form");
  form.innerHTML = `<h2 style="margin-top:0">${esc(title)}</h2>${fields}
    <div class="row"><button class="primary" value="save">Save</button><button value="cancel" formnovalidate>Cancel</button>
     <button class="danger" value="remove" formnovalidate style="margin-left:auto" ${removeHint ? `disabled title="${esc(removeHint)}"` : ""}>Remove</button></div>`;
  form.onsubmit = async (event) => {
    const action = event.submitter?.value;
    if (action === "cancel") return;
    event.preventDefault();
    try {
      if (action === "remove") {
        if (!confirm(`Remove ${title.replace(/^Edit /, "")}?`)) return;
        toast((await remove()).message);
      } else {
        const result = await save(Object.fromEntries(new FormData(form)));
        toast(result?.models_error ? `Saved. ${result.models_error}` : "Saved.", !!result?.models_error);
      }
      dialog.close();
      route();
    } catch (error) { toast(error.message, true); }
  };
  dialog.showModal();
}

function editEndpoint(e) {
  const path = `/api/endpoints/${encodeURIComponent(e.endpoint_id)}`;
  openEdit(`Edit endpoint ${e.name}`, `
    <label>Name<input name="name" required value="${esc(e.name)}"></label>
    <label>Base URL<input name="base_url" required pattern="https?://.*" value="${esc(e.base_url)}"></label>
    <label>API key (empty keeps the stored one)<input name="api_key" type="password" autocomplete="off"></label>`, {
    save: (b) => api(path, { method: "PATCH", body: {
      name: b.name, base_url: b.base_url === e.base_url ? null : b.base_url, api_key: b.api_key || null } }),
    remove: () => api(path, { method: "DELETE" }),
  });
}

function editModel(m, endpoints, nRuns) {
  const path = `/api/models/${encodeURIComponent(m.model_id)}`;
  const fixed = nRuns ? `disabled title="fixed: the model has ${nRuns} runs"` : "";
  openEdit(`Edit model ${m.name}`, `
    ${nRuns ? `<div class="note">This model has ${nRuns} runs: name, endpoint and card can change; for other sampling values add a new model.</div>` : ""}
    <label>Name in the index<input name="name" required value="${esc(m.name)}"></label>
    <label>Endpoint<select name="endpoint_id">${endpoints.map((e) => `<option value="${esc(e.endpoint_id)}" ${e.endpoint_id === m.endpoint_id ? "selected" : ""}>${esc(e.name)}</option>`).join("")}</select></label>
    <label>Model name the endpoint expects<input name="served_model_name" required value="${esc(m.served_model_name)}" ${fixed}></label>
    <div class="row"><label>Temperature<input name="temperature" type="number" step="0.05" min="0" max="2" value="${m.temperature ?? ""}" ${fixed}></label>
     <label>top_p<input name="top_p" type="number" step="0.01" min="0.01" max="1" value="${m.top_p ?? ""}" ${fixed}></label>
     <label>reasoning_effort<input name="reasoning_effort" value="${esc(m.reasoning_effort ?? "")}" placeholder="empty: none" ${fixed}></label></div>
    <div class="row"><label>Context tokens<input name="context_tokens" type="number" min="1" required value="${m.context_tokens}" ${fixed}></label>
     <label>Card (deploy profile path)<input name="card" value="${esc(m.card ?? "")}"></label></div>`, {
    save: (b) => {
      const body = { name: b.name, endpoint_id: b.endpoint_id, card: b.card || null, clear: b.card ? [] : ["card"] };
      if (!nRuns) {  // disabled fields are not in the form
        Object.assign(body, { served_model_name: b.served_model_name, context_tokens: parseInt(b.context_tokens, 10),
          temperature: b.temperature === "" ? null : parseFloat(b.temperature),
          top_p: b.top_p === "" ? null : parseFloat(b.top_p), reasoning_effort: b.reasoning_effort || null });
        for (const f of ["temperature", "top_p", "reasoning_effort"]) if (body[f] === null) body.clear.push(f);
      }
      return api(path, { method: "PATCH", body });
    },
    remove: () => api(path, { method: "DELETE" }),
    removeHint: nRuns ? `the model has ${nRuns} runs; their results stay tied to it` : null,
  });
}

// ------------------------------------------------------------------ router
async function route() {
  clearTimeout(timer);
  if (throughputSocket) { throughputSocket.onclose = null; throughputSocket.close(); throughputSocket = null; }
  const hash = location.hash || "#/";
  const first = !view.dataset.loaded;
  if (first) loading();
  try {
    if (!benchmarks.length) benchmarks = await api("/api/benchmarks");
    if (hash.startsWith("#/run/")) await showRun(decodeURIComponent(hash.slice(6)));
    else if (hash === "#/runs") await showRuns();
    else if (hash === "#/throughput") showThroughput();
    else if (hash === "#/setup") await showSetup();
    else await showIndex();
    view.dataset.loaded = "1";
  } catch (error) { failed(error); }
}
window.addEventListener("hashchange", () => { delete view.dataset.loaded; route(); });
route();
