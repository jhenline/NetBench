"use strict";

// --------------------------------------------------------------------------- helpers

const $ = (selector, root = document) => root.querySelector(selector);
const MAX_SERIES = 8; // Categorical palette size; more results would need generated hues.

const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[c]);

const fmt = (value, decimals) => (value === null || value === undefined ? "n/a" : Number(value).toFixed(decimals));

function get(obj, ...path) {
  let value = obj;
  for (const key of path) {
    if (value === null || typeof value !== "object" || value[key] === undefined || value[key] === null) return null;
    value = value[key];
  }
  return value;
}

const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const seriesColor = (index) => cssVar(`--series-${(index % MAX_SERIES) + 1}`);
const when = (timestamp) => (timestamp ? timestamp.slice(0, 16).replace("T", " ") : "n/a");

function duration(seconds) {
  const s = Math.max(0, Math.round(seconds));
  return s >= 60 ? `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s` : `${s} s`;
}

async function api(path, options = {}) {
  const init = { method: options.method || "GET", headers: {} };
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch(`/api/${path}`, init);
  const data = await response.json().catch(() => ({ error: `The server answered ${response.status}.` }));
  if (!response.ok) {
    const error = new Error(data.error || `Request failed (${response.status}).`);
    error.status = response.status;
    throw error;
  }
  return data;
}

let toastTimer;
function toast(message) {
  const el = $("#toast");
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4000);
}

// --------------------------------------------------------------------------- state and routing

const state = { meta: null, settings: null, results: [], rerender: null };

async function refreshResults() {
  state.results = await api("results");
  return state.results;
}

function currentRoute() {
  const [tab, arg] = location.hash.replace(/^#/, "").split("/");
  return { tab: ["run", "results", "compare"].includes(tab) ? tab : "run", arg: arg ? decodeURIComponent(arg) : "" };
}

async function route() {
  const { tab, arg } = currentRoute();
  for (const section of document.querySelectorAll(".tab")) section.hidden = section.id !== `tab-${tab}`;
  for (const link of document.querySelectorAll("nav a")) {
    if (link.dataset.tab === tab) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  destroyCharts();
  state.rerender = null;
  try {
    if (tab === "run") await showRun();
    if (tab === "results") await showResults(arg);
    if (tab === "compare") await showCompare(arg);
  } catch (error) {
    toast(error.message);
  }
}

// --------------------------------------------------------------------------- run tab

let pollTimer = null;

function estimateSeconds(seconds, repeats, internetMbps) {
  const m = state.meta.timing;
  let perPass = m.idle + 5 * (seconds + m.warmup + 2) + 2 * (m.udp_seconds + 2);
  if (internetMbps > 0) perPass += m.real_tests * (seconds + m.warmup + 2) + m.stream_seconds + 2;
  return repeats * perPass;
}

function runValues() {
  const form = $("#run-form");
  return {
    label: form.label.value.trim(),
    notes: form.notes.value.trim(),
    server: form.server.value.trim(),
    seconds: Number(form.seconds.value),
    repeats: Number(form.repeats.value),
    internet_mbps: Number(form.internet_mbps.value),
  };
}

function updateRunHints() {
  const v = runValues();
  const compact = v.label.toLowerCase().replace(/[^a-z0-9]/g, "");
  const hint = Object.entries(state.meta.setup_hints).find(([key]) => compact.includes(key));
  $("#hint").hidden = !hint;
  if (hint) $("#hint").textContent = `Setup: ${hint[1]}`;
  const ok = v.seconds >= state.meta.min_seconds && v.repeats >= 1;
  $("#estimate").textContent = ok
    ? `About ${duration(estimateSeconds(v.seconds, v.repeats, v.internet_mbps))}.`
    : "";
}

let runFormReady = false;
async function showRun() {
  const form = $("#run-form");
  if (!runFormReady) {
    const s = state.settings;
    form.server.value = s.server || "";
    form.seconds.value = s.seconds;
    form.seconds.min = state.meta.min_seconds;
    form.internet_mbps.value = s.internet_mbps;
    form.addEventListener("input", updateRunHints);
    form.label.addEventListener("input", () => {
      const compact = form.label.value.toLowerCase().replace(/[^a-z0-9]/g, "");
      if (compact.includes("wifi") && form.repeats.value === "1") form.repeats.value = 3;
    });
    form.addEventListener("submit", startRun);
    $("#check").addEventListener("click", checkConnection);
    $("#cancel").addEventListener("click", cancelRun);
    runFormReady = true;
  }
  updateRunHints();
  renderStatus(await api("run"));
}

async function checkConnection() {
  const v = runValues();
  const box = $("#preflight");
  box.hidden = false;
  box.innerHTML = `<p class="muted">Checking ${esc(v.server || "the server")}…</p>`;
  $("#check").disabled = true;
  try {
    const result = await api("preflight", { method: "POST", body: { server: v.server, label: v.label } });
    const lines = result.log.filter((line) => !line.startsWith("Warning:"));
    box.innerHTML = `<h3>Connection check</h3>`
      + lines.map((line) => `<p>${esc(line)}</p>`).join("")
      + (result.warnings.length
        ? result.warnings.map((w) => `<div class="warning">${esc(w)}</div>`).join("")
        : `<p class="ok">The server answers ping and iperf3, and traffic uses the expected connection.</p>`);
  } catch (error) {
    box.innerHTML = `<h3>Connection check</h3><div class="error">${esc(error.message)}</div>`;
  } finally {
    $("#check").disabled = false;
  }
}

async function startRun(event) {
  event.preventDefault();
  const body = runValues();
  try {
    let status;
    try {
      status = await api("run", { method: "POST", body });
    } catch (error) {
      if (error.status !== 409 || !/already exists/.test(error.message)) throw error;
      if (!confirm(`${error.message}\nReplace it with this run?`)) return;
      status = await api("run", { method: "POST", body: { ...body, replace: true } });
    }
    state.settings = { ...state.settings, server: body.server, seconds: body.seconds, internet_mbps: body.internet_mbps };
    $("#preflight").hidden = true;
    renderStatus(status);
  } catch (error) {
    toast(error.message);
  }
}

async function cancelRun() {
  try {
    renderStatus(await api("run/cancel", { method: "POST", body: {} }));
  } catch (error) {
    toast(error.message);
  }
}

function renderStatus(status) {
  clearTimeout(pollTimer);
  const running = status.state === "running";
  $("#start").disabled = running;
  $("#check").disabled = running;
  $("#cancel").hidden = !running;
  $("#cancel").disabled = status.cancelling;
  $("#cancel").textContent = status.cancelling ? "Cancelling after this step…" : "Cancel";

  const box = $("#progress");
  if (status.state === "idle") {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const label = status.params ? `“${status.params.label}”` : "";
  const titles = {
    running: `Testing ${label}`,
    done: `Finished ${label}`,
    failed: `${label} failed`,
    cancelled: `Cancelled ${label}`,
  };
  $("#progress-state").textContent = titles[status.state] || status.state;
  const pct = status.state === "done" ? 100
    : Math.min(99, status.estimate ? (status.elapsed / status.estimate) * 100 : 0);
  $("#progress-fill").style.width = `${pct}%`;
  $(".bar").setAttribute("aria-valuenow", Math.round(pct));
  $("#progress-time").textContent = running && status.estimate
    ? `${duration(status.elapsed)} elapsed, about ${duration(Math.max(0, status.estimate - status.elapsed))} left`
    : `${duration(status.elapsed)}`;

  const log = $("#log");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
  log.textContent = status.log.join("\n");
  if (atBottom) log.scrollTop = log.scrollHeight;

  const done = $("#progress-done");
  done.hidden = running;
  if (status.state === "done" && status.slug) {
    done.innerHTML = `<span class="ok">Saved.</span> <a href="#results/${encodeURIComponent(status.slug)}">View the result</a>`
      + ` or <a href="#compare">compare it with others</a>.`;
    refreshResults().catch(() => {});
  } else if (status.state !== "running") {
    done.innerHTML = `<div class="${status.state === "cancelled" ? "note" : "error"}">${esc(status.error || "")}</div>`;
  }
  if (running) pollTimer = setTimeout(() => api("run").then(renderStatus).catch((e) => toast(e.message)), 1000);
}

// --------------------------------------------------------------------------- results tab

async function showResults(slug) {
  const results = await refreshResults();
  const list = $("#results-list");
  if (!results.length) {
    list.innerHTML = `<div class="card"><p>No saved results yet. <a href="#run">Run a test</a> to get started.</p></div>`;
    $("#result-view").innerHTML = "";
    return;
  }
  const rows = [...results].reverse().map((r) => `
    <tr data-slug="${esc(r.slug)}" class="${r.slug === slug ? "selected" : ""}" tabindex="0">
      <th scope="row"><a href="#results/${encodeURIComponent(r.slug)}">${esc(r.label)}</a></th>
      <td>${esc(when(r.timestamp))}</td>
      <td>${esc(r.link || r.interface || "")}</td>
      <td>${esc(r.host || "")}, ${esc(r.seconds)} s</td>
      <td>${esc(r.repeats)}</td>
      <td>${r.internet_mbps ? `${esc(r.internet_mbps)} Mbps` : "-"}</td>
    </tr>`).join("");
  list.innerHTML = `<div class="card table-wrap"><table class="list">
    <thead><tr><th scope="col">Label</th><th scope="col">Date</th><th scope="col">Link</th>
      <th scope="col">Server, duration</th><th scope="col">Passes</th><th scope="col">Real-life plan</th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
  for (const row of list.querySelectorAll("tbody tr")) {
    const open = () => { location.hash = `#results/${encodeURIComponent(row.dataset.slug)}`; };
    row.addEventListener("click", (event) => { if (event.target.tagName !== "A") open(); });
    row.addEventListener("keydown", (event) => { if (event.key === "Enter") open(); });
  }

  const view = $("#result-view");
  if (!slug) {
    view.innerHTML = `<p class="muted">Pick a result to see its charts and numbers.</p>`;
    return;
  }
  const detail = await api(`results/${encodeURIComponent(slug)}`);
  const data = detail.result;
  view.innerHTML = `
    <div class="card">
      <div class="report-head">
        <div>
          <h2>${esc(data.label)}</h2>
          <p class="muted">${esc(when(data.timestamp))} · ${esc(data.interface || "unknown interface")}
            ${data.link ? `· ${esc(data.link)}` : ""} · server ${esc(data.host)}, ${esc(data.seconds)} s,
            ${esc(data.repeats || 1)} pass(es)</p>
          ${data.notes ? `<p>Notes: ${esc(data.notes)}</p>` : ""}
        </div>
        <div class="actions">
          <a href="#compare">Compare…</a>
          <button type="button" class="secondary small" data-action="rename">Rename</button>
          <button type="button" class="secondary small" data-action="notes">Edit notes</button>
          <button type="button" class="danger small" data-action="delete">Delete</button>
        </div>
      </div>
    </div>
    <div id="single-report"></div>
    <div id="passes-report"></div>`;
  view.querySelector("[data-action=rename]").addEventListener("click", () => editResult(slug, "label", data.label));
  view.querySelector("[data-action=notes]").addEventListener("click", () => editResult(slug, "notes", data.notes || ""));
  view.querySelector("[data-action=delete]").addEventListener("click", () => deleteResult(slug, data.label));

  const draw = () => {
    destroyCharts();
    renderReport($("#single-report"), { results: [data], summary: detail.summary, notes: detail.notes, warnings: [] });
    if (data.runs && data.runs.length > 1) {
      const passes = data.runs.map((run, i) => ({ ...run, label: `pass ${i + 1}`, repeats: 1 }));
      renderReport($("#passes-report"), { results: passes, summary: null, notes: [], warnings: [] },
        { title: "Individual passes", subtitle: "The saved numbers above are the median of these passes." });
    }
  };
  state.rerender = draw;
  draw();
}

async function editResult(slug, field, current) {
  const value = prompt(field === "label" ? "New label" : "Notes", current);
  if (value === null || (field === "label" && !value.trim())) return;
  try {
    const result = await api(`results/${encodeURIComponent(slug)}`, { method: "PATCH", body: { [field]: value } });
    if (result.slug !== slug) location.hash = `#results/${encodeURIComponent(result.slug)}`;
    else route();
  } catch (error) {
    toast(error.message);
  }
}

async function deleteResult(slug, label) {
  if (!confirm(`Delete “${label}”? This can't be undone.`)) return;
  try {
    await api(`results/${encodeURIComponent(slug)}`, { method: "DELETE" });
    toast(`Deleted “${label}”.`);
    location.hash = "#results";
  } catch (error) {
    toast(error.message);
  }
}

// --------------------------------------------------------------------------- compare tab

let compareFormReady = false;
async function showCompare(arg) {
  const results = await refreshResults();
  const picked = arg ? arg.split(",") : [];
  const baseline = picked[0] || "";
  $("#compare-picker").innerHTML = results.length ? [...results].reverse().map((r) => `
    <tr>
      <td><input type="checkbox" name="include" value="${esc(r.slug)}" aria-label="Include ${esc(r.label)}"
        ${picked.includes(r.slug) ? "checked" : ""}></td>
      <td><input type="radio" name="baseline" value="${esc(r.slug)}" aria-label="Use ${esc(r.label)} as baseline"
        ${r.slug === baseline ? "checked" : ""}></td>
      <td>${esc(r.label)}</td>
      <td>${esc(when(r.timestamp))}</td>
      <td>${esc(r.link || r.interface || "")}</td>
    </tr>`).join("") : `<tr><td colspan="5">No saved results yet.</td></tr>`;

  const form = $("#compare-form");
  if (!compareFormReady) {
    form.addEventListener("change", (event) => {
      // Ticking a baseline includes it; the first included result becomes the baseline by default.
      if (event.target.name === "baseline") {
        form.querySelector(`input[name=include][value="${CSS.escape(event.target.value)}"]`).checked = true;
      }
      const included = [...form.querySelectorAll("input[name=include]:checked")].map((i) => i.value);
      const radio = form.querySelector("input[name=baseline]:checked");
      if ((!radio || !included.includes(radio.value)) && included.length) {
        form.querySelector(`input[name=baseline][value="${CSS.escape(included[0])}"]`).checked = true;
      }
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const included = [...form.querySelectorAll("input[name=include]:checked")].map((i) => i.value);
      const base = form.querySelector("input[name=baseline]:checked")?.value || included[0];
      if (included.length < 2) return toast("Tick at least two results.");
      if (included.length > MAX_SERIES) return toast(`Compare at most ${MAX_SERIES} results at a time.`);
      const ordered = [base, ...included.filter((s) => s !== base)];
      location.hash = `#compare/${ordered.map(encodeURIComponent).join(",")}`;
    });
    compareFormReady = true;
  }

  const view = $("#compare-view");
  if (picked.length < 2) {
    view.innerHTML = "";
    return;
  }
  const data = await api(`compare?slugs=${picked.map(encodeURIComponent).join(",")}`);
  const draw = () => { destroyCharts(); renderReport(view, data, { compare: true }); };
  state.rerender = draw;
  draw();
}

// --------------------------------------------------------------------------- report: summary, charts, tables

let charts = [];
function destroyCharts() {
  for (const chart of charts) chart.destroy();
  charts = [];
}

function renderReport(root, data, options = {}) {
  const { results } = data;
  const hasReal = results.some((r) => r.real);
  const multi = results.length > 1;
  const legend = multi ? `<div class="legend">${results.map((r, i) =>
    `<span><span class="swatch" style="background:${seriesColor(i)}"></span>${esc(r.label)}${
      i === 0 && options.compare ? ' <span class="muted">(baseline)</span>' : ""}</span>`).join("")}</div>` : "";

  const cards = chartSpecs(results, hasReal).map((spec, i) => `
    <figure class="card chart-card">
      <header>
        <h3>${esc(spec.title)}</h3>
        <button type="button" class="ghost small" data-png="${i}" aria-label="Download ${esc(spec.title)} as PNG">PNG</button>
      </header>
      <p class="muted">${esc(spec.subtitle)}</p>
      ${spec.message ? `<p class="ok">${esc(spec.message)}</p>`
        : `<div class="chart-box"><canvas role="img" aria-label="${esc(spec.title)}. The numbers are in the table below."></canvas></div>`}
    </figure>`);

  root.innerHTML = `
    ${options.title ? `<h2 style="margin-top:32px">${esc(options.title)}</h2><p class="muted">${esc(options.subtitle || "")}</p>` : ""}
    ${(data.warnings || []).map((w) => `<div class="warning">${esc(w)}</div>`).join("")}
    ${data.summary && multi ? summaryTable(results, data.summary) : ""}
    ${data.summary && !multi ? singleSummary(data.summary) : ""}
    ${legend}
    <div class="charts">${cards.join("")}</div>
    ${(data.notes || []).map((n) => `<div class="note">${esc(n)}</div>`).join("")}
    <details class="card table-view" ${options.compare ? "" : ""}>
      <summary>All numbers</summary>
      <div class="table-wrap">${detailTable(results, hasReal)}</div>
      <p class="muted">Up means Mac to server. Lower latency, jitter and loss are better.</p>
    </details>`;

  const specs = chartSpecs(results, hasReal);
  root.querySelectorAll(".chart-card").forEach((card, i) => {
    const canvas = card.querySelector("canvas");
    if (canvas) charts.push(drawChart(canvas, specs[i], results));
    card.querySelector("[data-png]").addEventListener("click", () => downloadPng(card, specs[i]));
  });
}

function summaryCell(row, i) {
  const value = row.values[i];
  let html = `<span class="${row.best[i] ? "best" : ""}">${fmt(value, row.decimals)}</span>`;
  if (row.deltas[i]) html += `<span class="delta">${row.deltas[i] > 0 ? "+" : ""}${row.deltas[i]}%</span>`;
  if (row.grades[i]) html += `<span class="badge ${row.grades[i]}">${row.grades[i]}</span>`;
  return html;
}

function summaryTable(results, summary) {
  return `<div class="card table-wrap">
    <h3>Summary</h3>
    <p class="muted">★ marks the best. Percentages are the change from the baseline (${esc(results[0].label)}).</p>
    <table>
      <thead><tr><th scope="col"></th>${results.map((r, i) => `<th scope="col"><span class="swatch" style="background:${seriesColor(i)}"></span>${esc(r.label)}</th>`).join("")}</tr></thead>
      <tbody>${summary.map((row) => `<tr><th scope="row">${esc(row.label)}</th>${
        results.map((_, i) => `<td>${summaryCell(row, i)}</td>`).join("")}</tr>`).join("")}</tbody>
    </table></div>`;
}

function singleSummary(summary) {
  return `<div class="card table-wrap"><h3>Summary</h3><table><tbody>${summary.map((row) =>
    `<tr><th scope="row">${esc(row.label)}</th><td>${summaryCell(row, 0)}</td></tr>`).join("")}</tbody></table></div>`;
}

function chartSpecs(results, hasReal) {
  const m = state.meta;
  const specs = [
    {
      title: "TCP throughput",
      subtitle: "Mbps, higher is better. Stress tests: as fast as the link allows.",
      unit: "Mbps", decimals: 1,
      categories: m.tcp_tests,
      value: (r, name) => get(r, "tcp", name, "mbps"),
      extra: (r, name) => {
        const retx = get(r, "tcp", name, "retransmits");
        return retx === null ? null : `${retx} retransmits`;
      },
    },
    {
      title: "Latency",
      subtitle: "Median ping in ms; the whisker reaches the 95th percentile. Lower is better.",
      unit: "ms", decimals: 1, whisker: true,
      categories: m.latency_phases.map(([, title]) => title),
      value: (r, _, i) => get(r, "latency", m.latency_phases[i][0], "median_ms"),
      high: (r, _, i) => get(r, "latency", m.latency_phases[i][0], "p95_ms"),
    },
  ];
  const udpCats = [["up", `UDP ${m.udp_rate} up`, (r) => r.udp], ["down", `UDP ${m.udp_rate} down`, (r) => r.udp]];
  if (hasReal) udpCats.push(["stream", `4K stream ${m.stream_rate}`, (r) => get(r, "real", "udp")]);
  specs.push({
    title: "UDP jitter",
    subtitle: "Variation in packet arrival, ms. Lower is better; under 2 ms is good.",
    unit: "ms", decimals: 2,
    categories: udpCats.map(([, title]) => title),
    value: (r, _, i) => get(udpCats[i][2](r), udpCats[i][0], "jitter_ms"),
  });
  const lossSpec = {
    title: "UDP packet loss",
    subtitle: "Share of steady-rate packets that never arrived, %. Under 0.1% is good.",
    unit: "%", decimals: 2,
    categories: udpCats.map(([, title]) => title),
    value: (r, _, i) => get(udpCats[i][2](r), udpCats[i][0], "loss_pct"),
  };
  const anyLoss = results.some((r) => lossSpec.categories.some((c, i) => (lossSpec.value(r, c, i) || 0) > 0));
  if (!anyLoss) lossSpec.message = "No packet loss in any UDP test.";
  specs.push(lossSpec);

  if (hasReal) {
    const plans = [...new Set(results.filter((r) => r.real).map((r) => r.internet_mbps))];
    specs.push({
      title: "Real-life throughput",
      subtitle: `Mbps, traffic capped at the internet plan speed (${plans.join(" / ")} Mbps). Reaching the plan speed is the goal.`,
      unit: "Mbps", decimals: 1,
      categories: m.real_tcp_tests,
      value: (r, name) => get(r, "real", "tcp", name, "mbps"),
      extra: (r, name) => {
        const retx = get(r, "real", "tcp", name, "retransmits");
        return retx === null ? null : `${retx} retransmits`;
      },
    });
    const phases = [["idle", "Idle", (r) => get(r, "latency", "idle")],
      ...m.real_latency_phases.map(([key, title]) => [key, title, (r) => get(r, "real", "latency", key)])];
    specs.push({
      title: "Real-life latency",
      subtitle: "Median ping in ms while traffic runs at the plan speed; whisker to the 95th percentile.",
      unit: "ms", decimals: 1, whisker: true,
      categories: phases.map(([, title]) => title),
      value: (r, _, i) => get(phases[i][2](r), "median_ms"),
      high: (r, _, i) => get(phases[i][2](r), "p95_ms"),
    });
  }
  return specs;
}

// Draws the 95th-percentile whisker above each latency bar.
const whiskerPlugin = {
  id: "whiskers",
  afterDatasetsDraw(chart) {
    const { ctx, scales: { y } } = chart;
    ctx.save();
    ctx.strokeStyle = cssVar("--text-secondary");
    ctx.lineWidth = 1.5;
    chart.data.datasets.forEach((dataset, d) => {
      if (!dataset.high || !chart.isDatasetVisible(d)) return;
      chart.getDatasetMeta(d).data.forEach((bar, i) => {
        const high = dataset.high[i];
        if (high === null || dataset.data[i] === null) return;
        const top = y.getPixelForValue(high);
        const cap = Math.min(8, bar.width * 0.6) / 2;
        ctx.beginPath();
        ctx.moveTo(bar.x, bar.y);
        ctx.lineTo(bar.x, top);
        ctx.moveTo(bar.x - cap, top);
        ctx.lineTo(bar.x + cap, top);
        ctx.stroke();
      });
    });
    ctx.restore();
  },
};

// Paints the card surface behind the chart so PNG exports aren't transparent.
const backgroundPlugin = {
  id: "background",
  beforeDraw(chart) {
    const { ctx, width, height } = chart;
    ctx.save();
    ctx.fillStyle = cssVar("--surface-1");
    ctx.fillRect(0, 0, width, height);
    ctx.restore();
  },
};

function drawChart(canvas, spec, results) {
  const surface = cssVar("--surface-1");
  const text = cssVar("--text-primary");
  const muted = cssVar("--text-secondary");
  const grid = cssVar("--grid");
  const datasets = results.map((r, d) => ({
    label: r.label,
    data: spec.categories.map((c, i) => spec.value(r, c, i)),
    high: spec.whisker ? spec.categories.map((c, i) => spec.high(r, c, i)) : null,
    extra: spec.extra ? spec.categories.map((c) => spec.extra(r, c)) : null,
    backgroundColor: seriesColor(d),
    hoverBackgroundColor: seriesColor(d),
    borderColor: surface,
    borderWidth: { left: 1, right: 1 }, // 2px surface gap between neighboring bars
    borderRadius: { topLeft: 4, topRight: 4 },
    borderSkipped: "start",
    maxBarThickness: 36,
  }));
  const maxHigh = spec.whisker
    ? Math.max(0, ...datasets.flatMap((d) => d.high.filter((v) => v !== null))) : 0;

  return new Chart(canvas, {
    type: "bar",
    data: { labels: spec.categories.map((c) => wrapLabel(c)), datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: { duration: 250 },
      interaction: { mode: "index", intersect: false },
      layout: { padding: { top: 6 } },
      plugins: {
        legend: { display: false }, // One shared HTML legend sits above the charts.
        tooltip: {
          backgroundColor: cssVar("--surface-1"),
          titleColor: text,
          bodyColor: text,
          borderColor: cssVar("--border"),
          borderWidth: 1,
          padding: 10,
          boxPadding: 4,
          usePointStyle: true,
          callbacks: {
            title: (items) => spec.categories[items[0].dataIndex],
            label: (item) => {
              const ds = item.dataset;
              let line = `${results.length > 1 ? `${ds.label}: ` : ""}${fmt(item.raw, spec.decimals)} ${spec.unit}`;
              if (ds.high && ds.high[item.dataIndex] !== null) line += `, 95th pct ${fmt(ds.high[item.dataIndex], spec.decimals)}`;
              if (ds.extra && ds.extra[item.dataIndex]) line += ` (${ds.extra[item.dataIndex]})`;
              return line;
            },
            labelPointStyle: () => ({ pointStyle: "rectRounded", rotation: 0 }),
          },
        },
      },
      scales: {
        x: {
          grid: { display: false },
          border: { color: grid },
          ticks: { color: muted, font: { size: 12 }, maxRotation: 0, autoSkip: false },
        },
        y: {
          beginAtZero: true,
          suggestedMax: maxHigh ? maxHigh * 1.05 : undefined,
          grid: { color: grid },
          border: { display: false },
          ticks: { color: muted, font: { size: 12 }, maxTicksLimit: 6 },
          title: { display: true, text: spec.unit, color: muted, font: { size: 12 } },
        },
      },
    },
    plugins: [backgroundPlugin, whiskerPlugin],
  });
}

function wrapLabel(text) {
  // Split long category names over two lines so they fit under grouped bars.
  if (text.length <= 10) return text;
  if (text.includes(", ")) return text.split(", ").map((part, i, all) => (i < all.length - 1 ? `${part},` : part));
  const words = text.split(" ");
  const half = Math.ceil(text.length / 2);
  let first = "";
  while (words.length && (first + words[0]).length <= half + 4) first += `${words.shift()} `;
  return words.length ? [first.trim(), words.join(" ")] : text;
}

function downloadPng(card, spec) {
  const canvas = card.querySelector("canvas");
  if (!canvas) return toast("This card has no chart to download.");
  const link = document.createElement("a");
  link.download = `netbench-${spec.title.toLowerCase().replace(/[^a-z0-9]+/g, "-")}.png`;
  link.href = canvas.toDataURL("image/png");
  link.click();
}

function detailTable(results, hasReal) {
  const m = state.meta;
  const head = `<thead><tr><th scope="col"></th>${results.map((r) => `<th scope="col">${esc(r.label)}</th>`).join("")}</tr></thead>`;
  const section = (title) => `<tr class="section"><th colspan="${results.length + 1}">${esc(title)}</th></tr>`;
  const row = (label, cell) => `<tr><th scope="row">${esc(label)}</th>${results.map((r, i) => `<td>${cell(r, i)}</td>`).join("")}</tr>`;
  const delta = (value, base, i) => {
    if (!i || value === null || !base) return "";
    const change = Math.round(((value - base) / base) * 100);
    return change ? `<span class="delta">${change > 0 ? "+" : ""}${change}%</span>` : "";
  };
  const tcp = (path, name) => (r, i) => {
    const mbps = get(r, ...path, name, "mbps");
    if (mbps === null) return "n/a";
    return `${fmt(mbps, 1)} / ${fmt(get(r, ...path, name, "retransmits"), 0)}${delta(mbps, get(results[0], ...path, name, "mbps"), i)}`;
  };
  const latency = (stats) => {
    if (!stats) return "n/a";
    if (stats.median_ms === undefined && stats.avg_ms !== undefined) {
      return `avg ${fmt(stats.avg_ms, 1)}, max ${fmt(stats.max_ms, 1)}, loss ${fmt(stats.loss_pct, 0)}`;
    }
    return [fmt(stats.median_ms, 1), fmt(stats.p95_ms, 1), fmt(stats.jitter_ms, 1), fmt(stats.loss_pct, 0)].join(" / ");
  };
  const udp = (stats) => (stats ? `${fmt(stats.loss_pct, 2)} / ${fmt(stats.jitter_ms, 2)}` : "n/a");

  let body = section("Connection")
    + row("Date", (r) => esc(when(r.timestamp)))
    + row("Interface", (r) => esc(r.interface || "n/a"))
    + row("Wired link", (r) => esc(r.link || "-"))
    + row("Wi-Fi signal / noise (dBm)", (r) => (r.wifi ? `${esc(r.wifi.signal_dbm)} / ${esc(r.wifi.noise_dbm)}` : "-"))
    + row("Wi-Fi channel", (r) => esc(get(r, "wifi", "channel") || "-"))
    + row("Wi-Fi link rate (Mbps)", (r) => (r.wifi ? fmt(r.wifi.tx_rate_mbps, 0) : "-"))
    + row("Passes (median shown)", (r) => esc(r.repeats || 1))
    + section("TCP throughput (Mbps / retransmits)")
    + m.tcp_tests.map((name) => row(name, tcp(["tcp"], name))).join("")
    + section("Latency (ms): median / 95th percentile / jitter / loss %")
    + m.latency_phases.map(([key, title]) => row(title, (r) => latency(get(r, "latency", key)))).join("")
    + section(`UDP at ${m.udp_rate}bps: loss % / jitter ms`)
    + row("Up", (r) => udp(get(r, "udp", "up")))
    + row("Down", (r) => udp(get(r, "udp", "down")));
  if (hasReal) {
    body += section("Real-life load: traffic capped at the internet plan speed")
      + row("Internet plan speed (Mbps)", (r) => (r.real ? fmt(r.internet_mbps, 0) : "-"))
      + section("Real-life TCP (Mbps / retransmits)")
      + m.real_tcp_tests.map((name) => row(name, tcp(["real", "tcp"], name))).join("")
      + section("Real-life latency (ms): median / 95th percentile / jitter / loss %")
      + m.real_latency_phases.map(([key, title]) => row(title, (r) => latency(get(r, "real", "latency", key)))).join("")
      + section(`4K stream, UDP ${m.stream_rate}bps down: loss % / jitter ms`)
      + row("4K stream", (r) => udp(get(r, "real", "udp", "stream")));
  }
  return `<table>${head}<tbody>${body}</tbody></table>`;
}

// --------------------------------------------------------------------------- theme and start-up

function applyTheme(theme) {
  if (theme) document.documentElement.dataset.theme = theme;
  else delete document.documentElement.dataset.theme;
  $("#theme").textContent = theme === "dark" ? "Dark" : theme === "light" ? "Light" : "Auto";
  if (state.rerender) state.rerender();
}

$("#theme").addEventListener("click", () => {
  const order = [undefined, "light", "dark"];
  const current = document.documentElement.dataset.theme;
  const next = order[(order.indexOf(current) + 1) % order.length];
  if (next) localStorage.setItem("netbench-theme", next);
  else localStorage.removeItem("netbench-theme");
  applyTheme(next);
});
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => state.rerender && state.rerender());

(async function start() {
  applyTheme(localStorage.getItem("netbench-theme") || undefined);
  try {
    [state.meta, state.settings] = await Promise.all([api("meta"), api("settings")]);
  } catch (error) {
    document.querySelector("main").innerHTML = `<div class="error">Could not reach the NetBench server: ${esc(error.message)}</div>`;
    return;
  }
  window.addEventListener("hashchange", route);
  route();
})();
