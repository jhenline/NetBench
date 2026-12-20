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
const formatHours = (hours) => (hours === null || hours === undefined
  ? "n/a"
  : `${Math.round(hours)} h (${(hours / 8766).toFixed(1)} years)`);

function formatSize(bytes) {
  if (bytes === null || bytes === undefined) return "n/a";
  if (bytes >= 1e12) return `${(bytes / 1e12).toFixed(1)} TB`;
  if (bytes >= 1e9) {
    const value = bytes / 1e9;
    return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} GB`;
  }
  return `${(bytes / 1e6).toFixed(0)} MB`;
}

function driveSize(row) {
  return formatSize(row.size_bytes ?? row.drive_bytes ?? row.volume_bytes
    ?? row.volume?.drive_bytes ?? row.volume?.volume_bytes);
}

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

const state = { meta: null, settings: null, results: [], drives: [], volumes: [], compareKind: "lan", rerender: null };

async function refreshResults() {
  state.results = await api("results");
  return state.results;
}

async function refreshDrives() {
  state.drives = await api("drives");
  return state.drives;
}

async function refreshVolumes() {
  state.volumes = await api("volumes");
  return state.volumes;
}

function currentRoute() {
  const parts = location.hash.replace(/^#/, "").split("/").filter(Boolean);
  const tab = ["run", "drive", "results", "compare"].includes(parts[0]) ? parts[0] : "run";
  const arg = parts.slice(1).map(decodeURIComponent).join("/");
  return { tab, arg };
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
    if (tab === "drive") await showDrive();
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
  const driveRun = status.params && status.params.kind === "drive";
  $("#start").disabled = running;
  $("#check").disabled = running;
  $("#cancel").hidden = !running || driveRun;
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
    running: driveRun ? `A drive test is running ${label}` : `Testing ${label}`,
    done: `Finished ${label}`,
    failed: `${label} failed`,
    cancelled: `Cancelled ${label}`,
  };
  $("#progress-state").textContent = titles[status.state] || status.state;
  const pct = status.state === "done" ? 100
    : Math.min(99, status.estimate ? (status.elapsed / status.estimate) * 100 : 0);
  $("#progress-fill").style.width = `${pct}%`;
  $("#progress .bar").setAttribute("aria-valuenow", Math.round(pct));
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
    const href = driveRun ? `#results/drive/${encodeURIComponent(status.slug)}` : `#results/${encodeURIComponent(status.slug)}`;
    const compareHref = driveRun ? "#compare/drives" : "#compare";
    done.innerHTML = `<span class="ok">Saved.</span> <a href="${href}">View the result</a>`
      + ` or <a href="${compareHref}">compare it with others</a>.`;
    refreshResults().catch(() => {});
  } else if (status.state !== "running") {
    done.innerHTML = `<div class="${status.state === "cancelled" ? "note" : "error"}">${esc(status.error || "")}</div>`;
  }
  if (running) pollTimer = setTimeout(() => api("run").then(renderStatus).catch((e) => toast(e.message)), 1000);
}

// --------------------------------------------------------------------------- drive tab

let drivePollTimer = null;
let driveFormReady = false;

function driveEstimateSeconds(seconds) {
  return seconds * 2 + 6;
}

function volumeLabel(volume) {
  const media = volume.network ? "share" : volume.solid_state === true ? "SSD" : volume.solid_state === false ? "HDD" : "disk";
  const size = formatSize(volume.drive_bytes ?? volume.volume_bytes);
  const free = volume.free_bytes ? `${(volume.free_bytes / 1e9).toFixed(1)} GB free` : "";
  return `${volume.name} · ${media}${size !== "n/a" ? ` · ${size}` : ""}${free ? ` · ${free}` : ""}`;
}

function driveValues() {
  const form = $("#drive-form");
  return {
    label: form.label.value.trim(),
    notes: form.notes.value.trim(),
    enclosure: form.enclosure.value.trim(),
    volume: form.volume.value,
    seconds: Number(form.seconds.value),
  };
}

function suggestedEnclosure(volume) {
  if (!volume) return "";
  if (volume.suggested_enclosure) return volume.suggested_enclosure;
  if (volume.network || volume.id === "internal") return "";
  return state.settings.drive_enclosure || "";
}

function fillEnclosure(volume, force = false) {
  const form = $("#drive-form");
  if (!force && form.enclosure.dataset.touched === "1") return;
  form.enclosure.value = suggestedEnclosure(volume);
}

function smartSummary(smart) {
  if (!smart) return "";
  if (!smart.available) return smart.warning || "";
  const bits = [];
  if (smart.health) bits.push(`health ${smart.health}`);
  if (smart.power_on_hours !== null && smart.power_on_hours !== undefined) {
    bits.push(`power-on ${formatHours(smart.power_on_hours)}`);
  }
  if (smart.model) bits.push(smart.model);
  if (smart.percentage_used !== null && smart.percentage_used !== undefined) {
    bits.push(`${smart.percentage_used}% used`);
  }
  return bits.join(" · ");
}

function driveHintBase(volume) {
  if (!volume) return "";
  return volume.network
    ? `Share speed at ${volume.mount}: this includes the network path, not just the NAS disks.`
    : `Disk speed at ${volume.test_path}. A temporary file is written, then deleted.`;
}

function updateDriveHints() {
  const v = driveValues();
  const volume = state.volumes.find((item) => item.id === v.volume);
  const hint = $("#drive-hint");
  hint.hidden = !volume;
  if (volume) hint.textContent = driveHintBase(volume) + (hint.dataset.smart ? ` ${hint.dataset.smart}` : "");
  const ok = v.seconds >= state.meta.drive_min_seconds && v.seconds <= state.meta.drive_max_seconds;
  $("#drive-estimate").textContent = ok ? `About ${duration(driveEstimateSeconds(v.seconds))}.` : "";
}

let smartPreviewToken = 0;
async function refreshSmartPreview() {
  const volume = state.volumes.find((item) => item.id === $("#drive-form").volume.value);
  const hint = $("#drive-hint");
  const token = ++smartPreviewToken;
  hint.dataset.smart = "";
  updateDriveHints();
  if (!volume || volume.network) return;
  try {
    const preview = await api(`smart?volume=${encodeURIComponent(volume.id)}`);
    if (token !== smartPreviewToken) return;
    const summary = smartSummary(preview.smart).replace(/\.$/, "");
    const warnings = (preview.warnings || []).join(" ");
    hint.dataset.smart = [summary ? `SMART: ${summary}.` : "", warnings].filter(Boolean).join(" ");
  } catch (error) {
    if (token !== smartPreviewToken) return;
    hint.dataset.smart = `SMART preview unavailable (${error.message}).`;
  }
  updateDriveHints();
}

function fillVolumeSelect() {
  const select = $("#drive-form").volume;
  const current = select.value;
  select.innerHTML = state.volumes.map((volume) =>
    `<option value="${esc(volume.id)}">${esc(volumeLabel(volume))}</option>`).join("");
  if ([...select.options].some((option) => option.value === current)) select.value = current;
}

const DRIVE_COLUMN_KEY = "netbench-drive-columns";
const DRIVE_VIEW_KEY = "netbench-drive-view";
const LAN_VIEW_KEY = "netbench-lan-view";
const DEFAULT_DRIVE_VIEW = { query: "", kind: "", form: "", smart: "", sort: "write", dir: "desc" };
const DEFAULT_LAN_VIEW = { query: "", link: "", sort: "date", dir: "desc" };
const DRIVE_SORT_DESC = new Set(["write", "read", "size", "date", "power", "smart"]);
const LAN_SORT_DESC = new Set(["date", "seconds"]);

function driveKind(row) {
  if (row.media) return row.media;
  if (row.kind === "share") return "share";
  const solid = (row.volume || {}).solid_state;
  if (solid === true) return "SSD";
  if (solid === false) return "HDD";
  return "disk";
}

function driveVolumeName(row) {
  const volume = row.volume;
  if (volume && typeof volume === "object") return volume.name || "";
  return volume || "";
}

const FORM_OPTIONS = ['2.5"', '2.5" External', '3.5"', '3.5" External'];

function driveForm(row) {
  return row.form_factor || (row.smart || {}).form_factor || "";
}

function formOptionsHtml(selected, { includeBlank = false } = {}) {
  const blank = includeBlank
    ? `<option value="" ${selected ? "" : "selected"}>Choose…</option>`
    : "";
  return blank + FORM_OPTIONS.map((option) =>
    `<option value="${esc(option)}" ${selected === option ? "selected" : ""}>${esc(option)}</option>`
  ).join("");
}

function driveFlagCount(row) {
  return (row.warnings || []).length;
}

function loadView(key, defaults) {
  try {
    const saved = JSON.parse(localStorage.getItem(key) || "null");
    if (saved && typeof saved === "object") return { ...defaults, ...saved };
  } catch { /* Keep the default view if the saved value is unreadable. */ }
  return { ...defaults };
}

function saveView(key, view) {
  localStorage.setItem(key, JSON.stringify(view));
}

function loadDriveView() {
  const view = loadView(DRIVE_VIEW_KEY, DEFAULT_DRIVE_VIEW);
  if (!driveColumns().some((column) => column.id === view.sort)) view.sort = DEFAULT_DRIVE_VIEW.sort;
  if (view.dir !== "asc" && view.dir !== "desc") view.dir = DEFAULT_DRIVE_VIEW.dir;
  return view;
}

function saveDriveView(view) {
  saveView(DRIVE_VIEW_KEY, view);
}

function loadLanView() {
  const view = loadView(LAN_VIEW_KEY, DEFAULT_LAN_VIEW);
  if (!["label", "date", "link", "host", "seconds"].includes(view.sort)) view.sort = DEFAULT_LAN_VIEW.sort;
  if (view.dir !== "asc" && view.dir !== "desc") view.dir = DEFAULT_LAN_VIEW.dir;
  return view;
}

function saveLanView(view) {
  saveView(LAN_VIEW_KEY, view);
}

function textMatch(query, values) {
  if (!query) return true;
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  return values.some((value) => String(value || "").toLowerCase().includes(needle));
}

function compareValues(left, right, dir) {
  const emptyLeft = left === null || left === undefined || left === "";
  const emptyRight = right === null || right === undefined || right === "";
  if (emptyLeft && emptyRight) return 0;
  if (emptyLeft) return 1;
  if (emptyRight) return -1;
  let result = 0;
  if (typeof left === "number" && typeof right === "number") result = left - right;
  else result = String(left).localeCompare(String(right), undefined, { numeric: true, sensitivity: "base" });
  return dir === "desc" ? -result : result;
}

function driveSortValue(row, column) {
  if (column === "label") return row.label || "";
  if (column === "kind") return driveKind(row);
  if (column === "form") return driveForm(row);
  if (column === "write") return row.write_mbs;
  if (column === "read") return row.read_mbs;
  if (column === "size") return row.size_bytes ?? row.drive_bytes ?? row.volume_bytes ?? null;
  if (column === "date") return row.timestamp || "";
  if (column === "enclosure") return row.enclosure || "";
  if (column === "power") return row.power_on_hours ?? (row.smart || {}).power_on_hours ?? null;
  if (column === "smart") return driveFlagCount(row);
  if (column === "volume") return driveVolumeName(row);
  if (column === "model") return row.model || (row.smart || {}).model || "";
  return "";
}

function visibleDrives(rows) {
  const view = loadDriveView();
  const filtered = rows.filter((row) => {
    if (view.kind && driveKind(row) !== view.kind) return false;
    if (view.form === "blank" && driveForm(row)) return false;
    if (view.form && view.form !== "blank" && driveForm(row) !== view.form) return false;
    if (view.smart === "flagged" && !driveFlagCount(row)) return false;
    if (view.smart === "clean" && driveFlagCount(row)) return false;
    return textMatch(view.query, [
      row.label, driveKind(row), driveForm(row), driveVolumeName(row), row.enclosure,
      row.model || (row.smart || {}).model, row.serial || (row.smart || {}).serial, row.notes,
    ]);
  });
  return filtered.sort((left, right) => {
    const result = compareValues(driveSortValue(left, view.sort), driveSortValue(right, view.sort), view.dir);
    return result || String(left.label || "").localeCompare(String(right.label || ""), undefined, { sensitivity: "base" });
  });
}

function visibleLan(rows) {
  const view = loadLanView();
  const filtered = rows.filter((row) => {
    const link = row.link || row.interface || "";
    if (view.link && link !== view.link) return false;
    return textMatch(view.query, [row.label, link, row.host, row.notes, row.interface]);
  });
  return filtered.sort((left, right) => {
    const value = (row) => {
      if (view.sort === "label") return row.label || "";
      if (view.sort === "date") return row.timestamp || "";
      if (view.sort === "link") return row.link || row.interface || "";
      if (view.sort === "host") return row.host || "";
      if (view.sort === "seconds") return row.seconds;
      return "";
    };
    const result = compareValues(value(left), value(right), view.dir);
    return result || String(left.label || "").localeCompare(String(right.label || ""), undefined, { sensitivity: "base" });
  });
}

function driveToolsHtml(shown, total) {
  const view = loadDriveView();
  const kinds = ["SSD", "HDD", "share", "disk"];
  return `<div class="table-tools">
    <label>Search
      <input type="search" data-drive-tool="query" value="${esc(view.query)}" placeholder="Label, model, serial, volume…">
    </label>
    <label>Kind
      <select data-drive-tool="kind">
        <option value="">All</option>
        ${kinds.map((kind) => `<option value="${kind}" ${view.kind === kind ? "selected" : ""}>${kind}</option>`).join("")}
      </select>
    </label>
    <label>Form
      <select data-drive-tool="form">
        <option value="">All</option>
        ${FORM_OPTIONS.map((option) =>
          `<option value="${esc(option)}" ${view.form === option ? "selected" : ""}>${esc(option)}</option>`
        ).join("")}
        <option value="blank" ${view.form === "blank" ? "selected" : ""}>Blank</option>
      </select>
    </label>
    <label>SMART
      <select data-drive-tool="smart">
        <option value="">All</option>
        <option value="flagged" ${view.smart === "flagged" ? "selected" : ""}>Flagged</option>
        <option value="clean" ${view.smart === "clean" ? "selected" : ""}>No flags</option>
      </select>
    </label>
    <button type="button" class="ghost small" data-clear-drive-view>Clear</button>
    <button type="button" class="ghost small" data-export-drives-csv>Export CSV</button>
    <p class="muted count">${shown} of ${total}</p>
  </div>`;
}

function lanToolsHtml(rows, shown) {
  const view = loadLanView();
  const links = [...new Set(rows.map((row) => row.link || row.interface || "").filter(Boolean))].sort();
  return `<div class="table-tools">
    <label>Search
      <input type="search" data-lan-tool="query" value="${esc(view.query)}" placeholder="Label, link, server…">
    </label>
    <label>Link
      <select data-lan-tool="link">
        <option value="">All</option>
        ${links.map((link) => `<option value="${esc(link)}" ${view.link === link ? "selected" : ""}>${esc(link)}</option>`).join("")}
      </select>
    </label>
    <button type="button" class="ghost small" data-clear-lan-view>Clear</button>
    <p class="muted count">${shown} of ${rows.length}</p>
  </div>`;
}

function restoreToolFocus(root, attr, key, start) {
  if (!key) return;
  const field = root.querySelector(`[${attr}="${key}"]`);
  if (!field) return;
  field.focus();
  if (start !== null && start !== undefined && field.setSelectionRange) field.setSelectionRange(start, start);
}

function bindDriveTools(root, rerender) {
  for (const field of root.querySelectorAll("[data-drive-tool]")) {
    const update = () => {
      const view = loadDriveView();
      view[field.dataset.driveTool] = field.value;
      saveDriveView(view);
      const start = field.selectionStart;
      rerender();
      restoreToolFocus(root, "data-drive-tool", field.dataset.driveTool, start);
    };
    field.addEventListener(field.tagName === "SELECT" ? "change" : "input", update);
  }
  const clear = root.querySelector("[data-clear-drive-view]");
  if (clear) clear.addEventListener("click", () => {
    const view = loadDriveView();
    saveDriveView({ ...DEFAULT_DRIVE_VIEW, sort: view.sort, dir: view.dir });
    rerender();
  });
  const exportCsv = root.querySelector("[data-export-drives-csv]");
  if (exportCsv) exportCsv.addEventListener("click", exportDrivesCsv);
}

function exportDrivesCsv() {
  const link = document.createElement("a");
  link.href = "/api/drives.csv";
  link.download = "netbench-drives.csv";
  link.click();
}

function bindLanTools(root, rerender) {
  for (const field of root.querySelectorAll("[data-lan-tool]")) {
    const update = () => {
      const view = loadLanView();
      view[field.dataset.lanTool] = field.value;
      saveLanView(view);
      const start = field.selectionStart;
      rerender();
      restoreToolFocus(root, "data-lan-tool", field.dataset.lanTool, start);
    };
    field.addEventListener(field.tagName === "SELECT" ? "change" : "input", update);
  }
  const clear = root.querySelector("[data-clear-lan-view]");
  if (clear) clear.addEventListener("click", () => {
    const view = loadLanView();
    saveLanView({ ...DEFAULT_LAN_VIEW, sort: view.sort, dir: view.dir });
    rerender();
  });
}

function toggleDriveSort(column) {
  const view = loadDriveView();
  if (view.sort === column) view.dir = view.dir === "asc" ? "desc" : "asc";
  else {
    view.sort = column;
    view.dir = DRIVE_SORT_DESC.has(column) ? "desc" : "asc";
  }
  saveDriveView(view);
}

function toggleLanSort(column) {
  const view = loadLanView();
  if (view.sort === column) view.dir = view.dir === "asc" ? "desc" : "asc";
  else {
    view.sort = column;
    view.dir = LAN_SORT_DESC.has(column) ? "desc" : "asc";
  }
  saveLanView(view);
}

function driveColumns(options = {}) {
  const speed = options.speed;
  return [
    { id: "label", label: "Label", text: true, cell: (row, index) => {
      const baseline = options.compare && index === 0 ? ' <span class="muted">(baseline)</span>' : "";
      const name = `${esc(row.label)}${baseline}`;
      return options.link
        ? `<a href="#results/drive/${encodeURIComponent(row.slug)}">${esc(row.label)}</a>`
        : name;
    } },
    { id: "kind", label: "Kind", text: true, cell: (row) => esc(driveKind(row)) },
    { id: "form", label: "Form", text: true, cell: (row) => esc(row.form_factor || (row.smart || {}).form_factor || "—") },
    { id: "write", label: "Write", cell: (row, index) => (
      speed ? speed(row.write_mbs, options.bestWrite, options.baseWrite, index) : fmt(row.write_mbs, 1)
    ) },
    { id: "read", label: "Read", cell: (row, index) => (
      speed ? speed(row.read_mbs, options.bestRead, options.baseRead, index) : fmt(row.read_mbs, 1)
    ) },
    { id: "size", label: "Drive Size", cell: (row) => esc(driveSize(row)) },
    { id: "date", label: "Date", cell: (row) => esc(when(row.timestamp)) },
    { id: "enclosure", label: "Enclosure", text: true, cell: (row) => esc(row.enclosure || "—") },
    { id: "power", label: "Power-on", text: true, help: "Total hours the drive has been powered. NetBench flags 5 years or more.", cell: (row) => esc(formatHours(
      row.power_on_hours ?? (row.smart || {}).power_on_hours
    )) },
    { id: "smart", label: "SMART", text: true, help: "Drive health from SMART. A flag count means one or more saved readings need a look, such as CRC errors or long power-on time.", cell: (row) => {
      const health = row.smart_health || (row.smart || {}).health;
      const warning = row.smart_warning || (row.smart || {}).warning;
      if (!health) return esc(warning || "n/a");
      const flags = (row.warnings || []).length;
      return esc(flags ? `${health} · ${flags} flag${flags === 1 ? "" : "s"}` : health);
    } },
    { id: "volume", label: "Volume", text: true, cell: (row) => esc(driveVolumeName(row)) },
    { id: "model", label: "Model", text: true, cell: (row) => esc(row.model || (row.smart || {}).model || "n/a") },
  ];
}

function loadDriveColumnOrder(known) {
  let saved = [];
  try {
    saved = JSON.parse(localStorage.getItem(DRIVE_COLUMN_KEY) || "[]");
  } catch { /* Keep the default order if the saved value is unreadable. */ }
  if (!Array.isArray(saved)) saved = [];
  const order = saved.filter((id) => known.includes(id));
  for (const id of known) if (!order.includes(id)) order.push(id);
  return order;
}

function saveDriveColumnOrder(order) {
  localStorage.setItem(DRIVE_COLUMN_KEY, JSON.stringify(order));
}

function moveDriveColumn(from, to) {
  const order = loadDriveColumnOrder(driveColumns().map((column) => column.id));
  const fromIndex = order.indexOf(from);
  const toIndex = order.indexOf(to);
  if (fromIndex < 0 || toIndex < 0 || fromIndex === toIndex) return;
  order.splice(fromIndex, 1);
  order.splice(toIndex, 0, from);
  saveDriveColumnOrder(order);
}

function resetDriveColumns() {
  localStorage.removeItem(DRIVE_COLUMN_KEY);
  route();
}

function orderedDriveColumns(options) {
  const columns = driveColumns(options);
  const byId = new Map(columns.map((column) => [column.id, column]));
  return loadDriveColumnOrder(columns.map((column) => column.id)).map((id) => byId.get(id));
}

function driveTable(rows, options = {}) {
  const columns = orderedDriveColumns(options);
  const view = options.sortable ? loadDriveView() : null;
  const head = columns.map((column) => {
    const sortHint = options.sortable ? "Click to sort. Drag to reorder." : "Drag to reorder";
    const help = column.help ? `${column.help} ${sortHint}` : sortHint;
    const helpClass = column.help ? " help" : "";
    const sorted = view && view.sort === column.id;
    const aria = options.sortable ? ` aria-sort="${sorted ? (view.dir === "asc" ? "ascending" : "descending") : "none"}"` : "";
    return `<th scope="col" draggable="true" data-col="${esc(column.id)}" class="${column.text ? "text" : ""}${helpClass}" title="${esc(help)}"${aria}>${esc(column.label)}</th>`;
  }).join("");
  const body = rows.length ? rows.map((row, index) => {
    const href = options.link ? ` data-href="#results/drive/${encodeURIComponent(row.slug)}"` : "";
    const selected = options.selected === row.slug ? " selected" : "";
    const cells = columns.map((column, cellIndex) => {
      const tag = cellIndex === 0 ? "th" : "td";
      const scope = cellIndex === 0 ? ' scope="row"' : "";
      return `<${tag}${scope} class="${column.text ? "text" : ""}">${column.cell(row, index)}</${tag}>`;
    }).join("");
    return `<tr data-slug="${esc(row.slug || "")}"${href} class="${selected.trim()}" tabindex="0">${cells}</tr>`;
  }).join("") : `<tr><td colspan="${columns.length}">No drives match this search or filter.</td></tr>`;
  return `<table class="list columns"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

function bindDriveRows(root) {
  for (const row of root.querySelectorAll("tbody tr[data-href]")) {
    const open = () => { location.hash = row.dataset.href; };
    row.addEventListener("click", (event) => { if (event.target.tagName !== "A") open(); });
    row.addEventListener("keydown", (event) => { if (event.key === "Enter") open(); });
  }
}

let suppressDriveSort = false;

function bindDriveColumnDrag(root) {
  for (const header of root.querySelectorAll("thead th[data-col]")) {
    header.addEventListener("dragstart", (event) => {
      suppressDriveSort = true;
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", header.dataset.col);
      header.classList.add("dragging");
    });
    header.addEventListener("dragend", () => {
      header.classList.remove("dragging");
      setTimeout(() => { suppressDriveSort = false; }, 0);
    });
    header.addEventListener("dragover", (event) => {
      event.preventDefault();
      header.classList.add("drop-target");
    });
    header.addEventListener("dragleave", () => header.classList.remove("drop-target"));
    header.addEventListener("drop", (event) => {
      event.preventDefault();
      header.classList.remove("drop-target");
      moveDriveColumn(event.dataTransfer.getData("text/plain"), header.dataset.col);
      route();
    });
  }
  const reset = root.querySelector("[data-reset-columns]");
  if (reset) reset.addEventListener("click", resetDriveColumns);
}

function bindDriveSort(root, rerender) {
  for (const header of root.querySelectorAll("table.columns thead th[data-col][aria-sort]")) {
    header.addEventListener("click", () => {
      if (suppressDriveSort) return;
      toggleDriveSort(header.dataset.col);
      rerender();
    });
  }
}

function renderDriveCatalog() {
  const box = $("#drive-catalog");
  if (!state.drives.length) {
    box.innerHTML = `<div class="card"><p>No saved drive results yet. Run a test to start the catalog.</p></div>`;
    return;
  }
  const rows = visibleDrives(state.drives);
  box.innerHTML = `<div class="card table-wrap">
    <h3>Drive catalog</h3>
    <p class="muted">Write and Read are MB/s. Click a column header to sort. Drag a header to reorder; the order is remembered.
      <button type="button" class="ghost small" data-reset-columns>Reset columns</button></p>
    ${driveToolsHtml(rows.length, state.drives.length)}
    ${driveTable(rows, { link: true, sortable: true })}
    <p class="muted"><a href="#compare/drives">Compare saved drives</a></p>
  </div>`;
  bindDriveRows(box);
  bindDriveColumnDrag(box);
  bindDriveSort(box, renderDriveCatalog);
  bindDriveTools(box, renderDriveCatalog);
}

async function showDrive() {
  const form = $("#drive-form");
  await Promise.all([refreshVolumes(), refreshDrives()]);
  fillVolumeSelect();
  if (!driveFormReady) {
    form.seconds.value = state.settings.drive_seconds || state.meta.drive_default_seconds;
    form.seconds.min = state.meta.drive_min_seconds;
    form.seconds.max = state.meta.drive_max_seconds;
    form.addEventListener("input", updateDriveHints);
    form.enclosure.addEventListener("input", () => { form.enclosure.dataset.touched = "1"; });
    form.volume.addEventListener("change", () => {
      const volume = state.volumes.find((item) => item.id === form.volume.value);
      if (volume && !form.label.value.trim()) form.label.value = volume.name;
      form.enclosure.dataset.touched = "";
      fillEnclosure(volume, true);
      refreshSmartPreview();
    });
    form.addEventListener("submit", startDriveRun);
    $("#drive-cancel").addEventListener("click", cancelDriveRun);
    driveFormReady = true;
  }
  if (!form.label.value.trim() && form.volume.value) {
    const volume = state.volumes.find((item) => item.id === form.volume.value);
    if (volume) form.label.value = volume.name;
  }
  fillEnclosure(state.volumes.find((item) => item.id === form.volume.value));
  refreshSmartPreview();
  renderDriveCatalog();
  renderDriveStatus(await api("run"));
}

async function startDriveRun(event) {
  event.preventDefault();
  const body = driveValues();
  try {
    let status;
    try {
      status = await api("drive-run", { method: "POST", body });
    } catch (error) {
      if (error.status !== 409 || !/already exists/.test(error.message)) throw error;
      if (!confirm(`${error.message}\nReplace it with this run?`)) return;
      status = await api("drive-run", { method: "POST", body: { ...body, replace: true } });
    }
    state.settings = { ...state.settings, drive_seconds: body.seconds,
      drive_enclosure: body.enclosure && body.enclosure !== "Internal" ? body.enclosure : state.settings.drive_enclosure };
    renderDriveStatus(status);
  } catch (error) {
    toast(error.message);
  }
}

async function cancelDriveRun() {
  try {
    renderDriveStatus(await api("run/cancel", { method: "POST", body: {} }));
  } catch (error) {
    toast(error.message);
  }
}

function renderDriveStatus(status) {
  clearTimeout(drivePollTimer);
  const running = status.state === "running";
  const driveRun = Boolean(status.params && status.params.kind === "drive");
  $("#drive-start").disabled = running;
  $("#drive-cancel").hidden = !running || !driveRun;
  $("#drive-cancel").disabled = status.cancelling;
  $("#drive-cancel").textContent = status.cancelling ? "Cancelling after this step…" : "Cancel";

  const box = $("#drive-progress");
  if (status.state === "idle" || (!driveRun && !running)) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  if (!driveRun) {
    $("#drive-progress-state").textContent = "A network test is running";
    $("#drive-progress-time").textContent = "";
    $("#drive-progress-fill").style.width = "0%";
    $("#drive-log").textContent = "Wait for the network test to finish, or cancel it from Run a test.";
    $("#drive-progress-done").hidden = true;
    drivePollTimer = setTimeout(() => api("run").then(renderDriveStatus).catch((e) => toast(e.message)), 1000);
    return;
  }

  const label = status.params ? `“${status.params.label}”` : "";
  const titles = {
    running: `Testing ${label}`,
    done: `Finished ${label}`,
    failed: `${label} failed`,
    cancelled: `Cancelled ${label}`,
  };
  $("#drive-progress-state").textContent = titles[status.state] || status.state;
  const pct = status.state === "done" ? 100
    : Math.min(99, status.estimate ? (status.elapsed / status.estimate) * 100 : 0);
  $("#drive-progress-fill").style.width = `${pct}%`;
  box.querySelector(".bar").setAttribute("aria-valuenow", Math.round(pct));
  $("#drive-progress-time").textContent = running && status.estimate
    ? `${duration(status.elapsed)} elapsed, about ${duration(Math.max(0, status.estimate - status.elapsed))} left`
    : `${duration(status.elapsed)}`;

  const log = $("#drive-log");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 4;
  log.textContent = status.log.join("\n");
  if (atBottom) log.scrollTop = log.scrollHeight;

  const done = $("#drive-progress-done");
  done.hidden = running;
  if (status.state === "done" && status.slug) {
    done.innerHTML = `<span class="ok">Saved.</span> <a href="#results/drive/${encodeURIComponent(status.slug)}">View the result</a>`
      + ` or <a href="#compare/drives">compare drives</a>.`;
    refreshDrives().then(renderDriveCatalog).catch(() => {});
  } else if (status.state !== "running") {
    done.innerHTML = `<div class="${status.state === "cancelled" ? "note" : "error"}">${esc(status.error || "")}</div>`;
  }
  if (running) drivePollTimer = setTimeout(() => api("run").then(renderDriveStatus).catch((e) => toast(e.message)), 1000);
}

// --------------------------------------------------------------------------- results tab

function lanSortHeader(id, label, extraClass = "") {
  const view = loadLanView();
  const sorted = view.sort === id;
  const aria = sorted ? (view.dir === "asc" ? "ascending" : "descending") : "none";
  return `<th scope="col" class="sortable ${extraClass}" data-lan-sort="${id}" aria-sort="${aria}" title="Click to sort">${label}</th>`;
}

function renderResultsList(slug) {
  const results = state.results;
  const drives = state.drives;
  const driveSlug = slug.startsWith("drive/") ? slug.slice(6) : "";
  const lanSlug = driveSlug ? "" : slug;
  const list = $("#results-list");
  if (!results.length && !drives.length) {
    list.innerHTML = `<div class="card"><p>No saved results yet. <a href="#run">Run a network test</a> or <a href="#drive">a drive test</a> to get started.</p></div>`;
    return;
  }
  const driveRows = visibleDrives(drives);
  const lanVisible = visibleLan(results);
  const lanRows = lanVisible.map((r) => `
    <tr data-href="#results/${encodeURIComponent(r.slug)}" class="${r.slug === lanSlug ? "selected" : ""}" tabindex="0">
      <th scope="row"><a href="#results/${encodeURIComponent(r.slug)}">${esc(r.label)}</a></th>
      <td>${esc(when(r.timestamp))}</td>
      <td class="text">${esc(r.link || r.interface || "")}</td>
      <td class="text">${esc(r.host || "")}</td>
      <td>${esc(r.seconds)} s</td>
    </tr>`);
  list.innerHTML = `
    ${drives.length ? `<div class="card table-wrap">
      <h3>Drive results</h3>
      <p class="muted">Write and Read are MB/s. Click a column header to sort. Drag a header to reorder; the order is remembered.
        <button type="button" class="ghost small" data-reset-columns>Reset columns</button></p>
      ${driveToolsHtml(driveRows.length, drives.length)}
      ${driveTable(driveRows, { link: true, selected: driveSlug, sortable: true })}
    </div>` : ""}
    ${results.length ? `<div class="card table-wrap">
      <h3>Network results</h3>
      ${lanToolsHtml(results, lanVisible.length)}
      <table class="list">
        <thead><tr>
          ${lanSortHeader("label", "Label")}
          ${lanSortHeader("date", "Date")}
          ${lanSortHeader("link", "Link", "text")}
          ${lanSortHeader("host", "Server", "text")}
          ${lanSortHeader("seconds", "Duration")}
        </tr></thead>
        <tbody>${lanRows.join("") || `<tr><td colspan="5">No network results match this search or filter.</td></tr>`}</tbody>
      </table>
    </div>` : ""}`;
  bindDriveRows(list);
  bindDriveColumnDrag(list);
  bindDriveSort(list, () => renderResultsList(slug));
  bindDriveTools(list, () => renderResultsList(slug));
  bindLanTools(list, () => renderResultsList(slug));
  for (const header of list.querySelectorAll("[data-lan-sort]")) {
    header.addEventListener("click", () => {
      toggleLanSort(header.dataset.lanSort);
      renderResultsList(slug);
    });
  }
  for (const row of list.querySelectorAll("tbody tr[data-href^='#results/']:not([data-href*='/drive/'])")) {
    const open = () => { location.hash = row.dataset.href; };
    row.addEventListener("click", (event) => { if (event.target.tagName !== "A") open(); });
    row.addEventListener("keydown", (event) => { if (event.key === "Enter") open(); });
  }
}

async function showResults(slug) {
  await Promise.all([refreshResults(), refreshDrives()]);
  const driveSlug = slug.startsWith("drive/") ? slug.slice(6) : "";
  renderResultsList(slug);
  if (!state.results.length && !state.drives.length) {
    $("#result-view").innerHTML = "";
    return;
  }

  const view = $("#result-view");
  if (!slug) {
    view.innerHTML = `<p class="muted">Pick a result to see its charts and numbers.</p>`;
    return;
  }
  if (driveSlug) {
    await showDriveResult(driveSlug);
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

async function showDriveResult(slug) {
  const view = $("#result-view");
  const detail = await api(`drives/${encodeURIComponent(slug)}`);
  const data = detail.result;
  const volume = data.volume || {};
  view.innerHTML = `
    <div class="card">
      <div class="report-head">
        <div>
          <h2>${esc(data.label)}</h2>
          <p class="muted">${esc(when(data.timestamp))} · ${esc(volume.name || "unknown volume")}
            · ${esc(volume.mount || "")} · ${esc(data.kind === "share" ? "share speed" : "disk speed")}
            · ${esc(data.seconds)} s per pass${data.enclosure ? ` · ${esc(data.enclosure)}` : ""}</p>
          ${smartSummary(data.smart) ? `<p>SMART: ${esc(smartSummary(data.smart))}</p>` : ""}
          ${data.notes ? `<p>Notes: ${esc(data.notes)}</p>` : ""}
        </div>
        <div class="actions">
          <a href="#compare/drives">Compare…</a>
          <button type="button" class="secondary small" data-action="rename">Rename</button>
          <button type="button" class="secondary small" data-action="form">Edit form</button>
          <button type="button" class="secondary small" data-action="enclosure">Edit enclosure</button>
          <button type="button" class="secondary small" data-action="notes">Edit notes</button>
          <button type="button" class="danger small" data-action="delete">Delete</button>
        </div>
      </div>
    </div>
    <div id="single-report"></div>`;
  view.querySelector("[data-action=rename]").addEventListener("click", () => editDrive(slug, "label", data.label));
  view.querySelector("[data-action=form]").addEventListener("click", () => editDriveForm(slug, driveForm(data)));
  view.querySelector("[data-action=enclosure]").addEventListener("click", () => editDrive(slug, "enclosure", data.enclosure || ""));
  view.querySelector("[data-action=notes]").addEventListener("click", () => editDrive(slug, "notes", data.notes || ""));
  view.querySelector("[data-action=delete]").addEventListener("click", () => deleteDrive(slug, data.label));
  const draw = () => {
    destroyCharts();
    renderDriveReport($("#single-report"), { results: [data], summary: detail.summary, warnings: detail.warnings || [] });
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

async function editDrive(slug, field, current) {
  const prompts = { label: "New label", notes: "Notes", enclosure: "Enclosure / dock" };
  const value = prompt(prompts[field] || field, current);
  if (value === null || (field === "label" && !value.trim())) return;
  try {
    const result = await api(`drives/${encodeURIComponent(slug)}`, { method: "PATCH", body: { [field]: value } });
    if (result.slug !== slug) location.hash = `#results/drive/${encodeURIComponent(result.slug)}`;
    else route();
  } catch (error) {
    toast(error.message);
  }
}

function editDriveForm(slug, current) {
  const card = $("#result-view .card");
  const existing = card.querySelector("[data-form-edit]");
  if (existing) {
    existing.remove();
    return;
  }
  const form = document.createElement("form");
  form.dataset.formEdit = "1";
  form.className = "form-edit";
  form.innerHTML = `
    <label>Form
      <select name="form_factor">${formOptionsHtml(current, { includeBlank: !FORM_OPTIONS.includes(current) })}</select>
    </label>
    <button type="submit" class="small">Save</button>
    <button type="button" class="secondary small" data-cancel>Cancel</button>`;
  card.append(form);
  form.querySelector("select").focus();
  form.querySelector("[data-cancel]").addEventListener("click", () => form.remove());
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const value = form.form_factor.value;
    if (!FORM_OPTIONS.includes(value)) {
      toast('Choose 2.5", 2.5" External, 3.5", or 3.5" External.');
      return;
    }
    try {
      await api(`drives/${encodeURIComponent(slug)}`, { method: "PATCH", body: { form_factor: value } });
      route();
    } catch (error) {
      toast(error.message);
    }
  });
}

async function deleteDrive(slug, label) {
  if (!confirm(`Delete “${label}”? This can't be undone.`)) return;
  try {
    await api(`drives/${encodeURIComponent(slug)}`, { method: "DELETE" });
    toast(`Deleted “${label}”.`);
    location.hash = "#results";
  } catch (error) {
    toast(error.message);
  }
}

// --------------------------------------------------------------------------- compare tab

let compareFormReady = false;
async function showCompare(arg) {
  const driveMode = arg === "drives" || arg.startsWith("drives/");
  state.compareKind = driveMode ? "drives" : "lan";
  $("#compare-lan").setAttribute("aria-pressed", driveMode ? "false" : "true");
  $("#compare-drives").setAttribute("aria-pressed", driveMode ? "true" : "false");
  $("#compare-help").textContent = driveMode
    ? "Tick two or more drive results. The baseline is the one the others are measured against."
    : "Tick two or more results. The baseline is the one the others are measured against.";
  $("#compare-extra").textContent = driveMode ? "Write / read" : "Link";

  const picked = driveMode
    ? (arg.startsWith("drives/") ? arg.slice(7).split(",").filter(Boolean) : [])
    : (arg ? arg.split(",") : []);
  const baseline = picked[0] || "";
  const rows = driveMode ? await refreshDrives() : await refreshResults();
  const paintPicker = (included = picked, base = baseline) => {
    const visible = driveMode ? visibleDrives(rows) : visibleLan(rows);
    const visibleSlugs = new Set(visible.map((row) => row.slug));
    const shown = [...visible, ...rows.filter((row) => included.includes(row.slug) && !visibleSlugs.has(row.slug))];
    $("#compare-tools").innerHTML = driveMode
      ? driveToolsHtml(visible.length, rows.length)
      : lanToolsHtml(rows, visible.length);
    $("#compare-picker").innerHTML = shown.length ? shown.map((r) => `
    <tr>
      <td><input type="checkbox" name="include" value="${esc(r.slug)}" aria-label="Include ${esc(r.label)}"
        ${included.includes(r.slug) ? "checked" : ""}></td>
      <td><input type="radio" name="baseline" value="${esc(r.slug)}" aria-label="Use ${esc(r.label)} as baseline"
        ${r.slug === base ? "checked" : ""}></td>
      <td>${esc(r.label)}</td>
      <td>${esc(when(r.timestamp))}</td>
      <td>${driveMode ? `${fmt(r.write_mbs, 1)} / ${fmt(r.read_mbs, 1)} MB/s` : esc(r.link || r.interface || "")}</td>
    </tr>`).join("") : `<tr><td colspan="5">${rows.length ? "No results match this search or filter." : "No saved results yet."}</td></tr>`;
    const tools = $("#compare-tools");
    const rerenderPicker = () => {
      const form = $("#compare-form");
      const nextIncluded = [...form.querySelectorAll("input[name=include]:checked")].map((input) => input.value);
      const nextBase = form.querySelector("input[name=baseline]:checked")?.value || nextIncluded[0] || "";
      paintPicker(nextIncluded, nextBase);
    };
    if (driveMode) bindDriveTools(tools, rerenderPicker);
    else bindLanTools(tools, rerenderPicker);
  };
  paintPicker();

  const form = $("#compare-form");
  if (!compareFormReady) {
    $("#compare-lan").addEventListener("click", () => { location.hash = "#compare"; });
    $("#compare-drives").addEventListener("click", () => { location.hash = "#compare/drives"; });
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
      const prefix = state.compareKind === "drives" ? "#compare/drives/" : "#compare/";
      location.hash = `${prefix}${ordered.map(encodeURIComponent).join(",")}`;
    });
    compareFormReady = true;
  }

  const view = $("#compare-view");
  if (picked.length < 2) {
    view.innerHTML = "";
    return;
  }
  if (driveMode) {
    const data = await api(`compare-drives?slugs=${picked.map(encodeURIComponent).join(",")}`);
    const draw = () => { destroyCharts(); renderDriveReport(view, data, { compare: true }); };
    state.rerender = draw;
    draw();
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

function driveSummaryTable(results, options = {}) {
  const writes = results.map((r) => r.write_mbs);
  const reads = results.map((r) => r.read_mbs);
  const bestWrite = Math.max(...writes.filter((v) => v !== null && v !== undefined));
  const bestRead = Math.max(...reads.filter((v) => v !== null && v !== undefined));
  const speed = (value, best, base, index) => {
    let html = `<span class="${results.length > 1 && value === best ? "best" : ""}">${fmt(value, 1)}</span>`;
    if (index && value !== null && base) {
      const change = Math.round(((value - base) / base) * 100);
      if (change) html += `<span class="delta">${change > 0 ? "+" : ""}${change}%</span>`;
    }
    return html;
  };
  return `<div class="card table-wrap">
    <h3>Summary</h3>
    <p class="muted">${results.length > 1
      ? `★ marks the best. Percentages are the change from the baseline (${esc(results[0].label)}).`
      : "Write and Read are MB/s."} Drag a column header to reorder.
      <button type="button" class="ghost small" data-reset-columns>Reset columns</button></p>
    ${driveTable(results, {
      compare: options.compare,
      speed,
      bestWrite,
      bestRead,
      baseWrite: results[0].write_mbs,
      baseRead: results[0].read_mbs,
    })}
  </div>`;
}

function renderDriveReport(root, data, options = {}) {
  const { results } = data;
  const multi = results.length > 1;
  const legend = multi ? `<div class="legend">${results.map((r, i) =>
    `<span><span class="swatch" style="background:${seriesColor(i)}"></span>${esc(r.label)}${
      i === 0 && options.compare ? ' <span class="muted">(baseline)</span>' : ""}</span>`).join("")}</div>` : "";
  const spec = {
    title: "Sequential speed",
    subtitle: "MB/s, higher is better. One timed write, then one timed read.",
    unit: "MB/s", decimals: 1,
    categories: ["Write", "Read"],
    value: (r, name) => name === "Write" ? r.write_mbs : r.read_mbs,
  };
  root.innerHTML = `
    ${(data.warnings || []).map((w) => `<div class="warning">${esc(w)}</div>`).join("")}
    ${driveSummaryTable(results, options)}
    ${legend}
    <div class="charts">
      <figure class="card chart-card">
        <header>
          <h3>${esc(spec.title)}</h3>
          <button type="button" class="ghost small" data-png="0" aria-label="Download ${esc(spec.title)} as PNG">PNG</button>
        </header>
        <p class="muted">${esc(spec.subtitle)}</p>
        <div class="chart-box"><canvas role="img" aria-label="${esc(spec.title)}. The numbers are in the table below."></canvas></div>
      </figure>
    </div>
    <details class="card table-view">
      <summary>All numbers</summary>
      <div class="table-wrap">${driveDetailTable(results)}</div>
      <p class="muted">Share results include the network path, not just the NAS disks.</p>
    </details>`;
  const canvas = root.querySelector("canvas");
  if (canvas) charts.push(drawChart(canvas, spec, results));
  root.querySelector("[data-png]").addEventListener("click", () => downloadPng(root.querySelector(".chart-card"), spec));
  bindDriveColumnDrag(root);
}

const SMART_HELP = {
  Health: "Overall SMART pass or fail from the drive. A fail means the drive considers itself unhealthy.",
  Model: "Drive model reported by SMART.",
  Serial: "Drive serial number, useful when two disks have the same model.",
  "Power-on time": "Total hours the drive has been powered. NetBench flags 5 years or more.",
  "Power cycles": "How many times the drive has been powered on.",
  "Reallocated / pending / uncorrectable": "Reallocated: sectors already remapped. Pending: sectors waiting to be remapped. Uncorrectable: reads that could not be recovered. Any value above 0 is flagged.",
  "CRC errors": "Interface CRC errors, usually from the USB cable, dock, or a loose SATA connection. Any value above 0 is flagged. Reseat the drive and retest if the count stays small.",
  "Load cycles": "How many times the heads parked. Many WD Red drives are rated for 300,000 to 600,000. NetBench flags 300,000 or more.",
  "SSD used / spare %": "NVMe wear used and remaining spare capacity. Flagged at 90% used or spare below 100%.",
  "SSD written (TB)": "Total terabytes written, from the NVMe data-units-written counter.",
};

function driveDetailTable(results) {
  const head = `<thead><tr><th scope="col"></th>${results.map((r) => `<th scope="col">${esc(r.label)}</th>`).join("")}</tr></thead>`;
  const section = (title) => `<tr class="section"><th colspan="${results.length + 1}">${esc(title)}</th></tr>`;
  const row = (label, cell, help) => {
    const hint = help || SMART_HELP[label];
    const labelHtml = hint
      ? `<span class="help" tabindex="0" title="${esc(hint)}">${esc(label)}</span>`
      : esc(label);
    return `<tr><th scope="row">${labelHtml}</th>${results.map((r, i) => `<td>${cell(r, i)}</td>`).join("")}</tr>`;
  };
  const volume = (r) => r.volume || {};
  return `<table>${head}<tbody>
    ${section("Volume")}
    ${row("Date", (r) => esc(when(r.timestamp)))}
    ${row("Name", (r) => esc(volume(r).name || "n/a"))}
    ${row("Mount", (r) => esc(volume(r).mount || "n/a"))}
    ${row("Kind", (r) => esc(r.kind === "share" ? "share" : volume(r).solid_state === true ? "SSD" : volume(r).solid_state === false ? "HDD" : "disk"))}
    ${row("Form", (r) => esc((r.smart || {}).form_factor || "—"))}
    ${row("Drive Size", (r) => esc(driveSize(r)))}
    ${row("Volume Size", (r) => esc(formatSize(volume(r).volume_bytes)))}
    ${row("Enclosure", (r) => esc(r.enclosure || "—"))}
    ${row("Filesystem", (r) => esc(volume(r).filesystem || "n/a"))}
    ${row("Seconds per pass", (r) => esc(r.seconds))}
    ${row("Cache bypass", (r) => r.cache_bypass ? "yes" : "no")}
    ${section("Sequential speed (MB/s)")}
    ${row("Write", (r) => fmt(r.write_mbs, 1))}
    ${row("Read", (r) => fmt(r.read_mbs, 1))}
    ${section("SMART")}
    ${row("Health", (r) => esc((r.smart || {}).health || "n/a"))}
    ${row("Model", (r) => esc((r.smart || {}).model || "n/a"))}
    ${row("Serial", (r) => esc((r.smart || {}).serial || "n/a"))}
    ${row("Power-on time", (r) => esc(formatHours((r.smart || {}).power_on_hours)))}
    ${row("Power cycles", (r) => fmt((r.smart || {}).power_cycle_count, 0))}
    ${row("Reallocated / pending / uncorrectable", (r) => ["reallocated_sectors", "pending_sectors", "uncorrectable_sectors"]
      .map((key) => fmt((r.smart || {})[key], 0)).join(" / "))}
    ${row("CRC errors", (r) => fmt((r.smart || {}).crc_errors, 0))}
    ${row("Load cycles", (r) => fmt((r.smart || {}).load_cycle_count, 0))}
    ${row("SSD used / spare %", (r) => `${fmt((r.smart || {}).percentage_used, 0)} / ${fmt((r.smart || {}).available_spare, 0)}`)}
    ${row("SSD written (TB)", (r) => fmt((r.smart || {}).data_written_tb, 1))}
  </tbody></table>`;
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
