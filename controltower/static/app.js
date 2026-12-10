"use strict";
const $ = (s) => document.querySelector(s);
const state = { region: "", period: "quarter", worst: "outlet", data: null, meta: null };

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pct = (v, d = 1) => (v == null ? "–" : `${Number(v).toFixed(d)}%`);
const num = (v, d = 0) => (v == null ? "–" : Number(v).toLocaleString("en-IN", { maximumFractionDigits: d }));
function inr(v) {
  if (v == null) return "–";
  const a = Math.abs(v);
  if (a >= 1e7) return `₹${(v / 1e7).toFixed(2)} cr`;
  if (a >= 1e5) return `₹${(v / 1e5).toFixed(1)} L`;
  return `₹${num(v, a < 1000 ? 2 : 0)}`;
}

async function getJSON(url, opts) {
  const r = await fetch(url, opts);
  if (r.status === 401 && !url.startsWith("/api/login")) { showLogin(); throw new Error("Sign in required"); }
  if (!r.ok) {
    let msg = await r.text();
    try { msg = JSON.parse(msg).detail || msg; } catch (_) { /* plain text */ }
    throw new Error(msg);
  }
  return r.json();
}

/* ---------- sign-in ---------- */
let loginShown = false;
async function showLogin() {
  if (loginShown) return;
  loginShown = true;
  document.body.classList.add("signed-out");
  $("#login").hidden = false;
  const users = await (await fetch("/api/users")).json();
  $("#luser").innerHTML = users.map((u) =>
    `<option value="${esc(u.id)}" data-pw="${u.needs_password ? 1 : 0}">${esc(u.name)} (${esc(u.role)})</option>`).join("");
  const sync = () => {
    const pw = $("#luser").selectedOptions[0]?.dataset.pw === "1";
    $("#lpassrow").hidden = !pw; $("#lpass").required = pw; if (!pw) $("#lpass").value = "";
  };
  $("#luser").addEventListener("change", sync); sync();
}

async function doLogin(e) {
  e.preventDefault();
  $("#lerr").hidden = true;
  try {
    await getJSON("/api/login", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user: $("#luser").value, password: $("#lpass").value || null }) });
    const u = new URL(location); u.searchParams.delete("region");
    location.replace(u);
  } catch (err) {
    $("#lerr").textContent = err.message; $("#lerr").hidden = false;
  }
}

/* ---------- generic table ---------- */
// cols: [key, label, fmt?, cls?]  cls(v,row) -> css class
function table(rows, cols) {
  if (!rows || !rows.length) return `<p class="muted">No data.</p>`;
  const head = cols.map(([, l, f]) => `<th class="${f && f !== "text" ? "n" : ""}">${esc(l)}</th>`).join("");
  const body = rows.map((r) => "<tr>" + cols.map(([k, , f, cls]) => {
    const v = r[k];
    const out = f === "pct" ? pct(v) : f === "pct2" ? pct(v, 2) : f === "inr" ? inr(v)
      : f === "num" ? num(v) : f === "num2" ? num(v, 2) : esc(v);
    const c = (f && f !== "text" ? "n " : "") + (cls ? cls(v, r) : "");
    return `<td class="${c}">${out}</td>`;
  }).join("") + "</tr>").join("");
  return `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

/* ---------- line chart (inline SVG) ---------- */
function lineChart(rows, xKey, series, { height = 190, fmtY = (v) => v.toFixed(0) } = {}) {
  if (!rows || !rows.length) return `<p class="muted">No data.</p>`;
  const W = 560, H = height, L = 38, R = 8, T = 8, B = 22;
  const vals = rows.flatMap((r) => series.map((s) => r[s.key])).filter((v) => v != null);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const pad = (hi - lo) * 0.1 || 1; lo -= pad; hi += pad;
  const x = (i) => L + (i * (W - L - R)) / Math.max(1, rows.length - 1);
  const y = (v) => T + (H - T - B) * (1 - (v - lo) / (hi - lo));
  let g = "";
  for (let k = 0; k <= 4; k++) {
    const v = lo + ((hi - lo) * k) / 4;
    g += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)"/>` +
      `<text x="${L - 4}" y="${y(v) + 4}" text-anchor="end">${fmtY(v)}</text>`;
  }
  const step = Math.ceil(rows.length / 6);
  rows.forEach((r, i) => {
    if (i % step === 0 || i === rows.length - 1)
      g += `<text x="${x(i)}" y="${H - 6}" text-anchor="middle">${esc(String(r[xKey]).slice(2))}</text>`;
  });
  const lines = series.map((s) => {
    const pts = rows.map((r, i) => (r[s.key] == null ? null : `${x(i)},${y(r[s.key])}`)).filter(Boolean);
    const last = rows[rows.length - 1][s.key];
    return `<polyline fill="none" stroke="${s.color}" stroke-width="2" points="${pts.join(" ")}"/>` +
      (last != null ? `<circle cx="${x(rows.length - 1)}" cy="${y(last)}" r="3" fill="${s.color}"/>` : "") +
      rows.map((r, i) => r[s.key] == null ? "" :
        `<circle cx="${x(i)}" cy="${y(r[s.key])}" r="7" fill="transparent"><title>${esc(r[xKey])} · ${esc(s.label)}: ${fmtY(r[s.key])}</title></circle>`).join("");
  }).join("");
  const legend = series.map((s) => `<span><i style="background:${s.color}"></i>${esc(s.label)}</span>`).join("");
  return `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img">${g}${lines}</svg><div class="legend">${legend}</div>`;
}

/* ---------- tiles ---------- */
function delta(cur, ly, { goodUp = true, unit = "pt", d = 1 } = {}) {
  if (cur == null || ly == null) return `<span class="flat">no comparison</span>`;
  const diff = cur - ly;
  const cls = Math.abs(diff) < 10 ** -d ? "flat" : (diff > 0) === goodUp ? "up" : "down";
  const sign = diff > 0 ? "+" : "";
  return `<span class="${cls}">${sign}${diff.toFixed(d)}${unit}</span> <span class="muted">vs same qtr LY</span>`;
}

// Region view only: the all-India value for the same tile and the region's gap to it.
function vsIndia(cur, nat, { goodUp = true, fmt = (v) => pct(v), unit = "pt", d = 1 } = {}) {
  if (cur == null || nat == null) return "";
  const diff = cur - nat;
  const cls = Math.abs(diff) < 10 ** -d ? "flat" : (diff > 0) === goodUp ? "up" : "down";
  const sign = diff > 0 ? "+" : "";
  return `<span class="muted">All India ${fmt(nat)}</span> <span class="${cls}">(${sign}${diff.toFixed(d)}${unit})</span>`;
}

function renderTiles(h) {
  const c = h.quarter, ly = h.ly_quarter, fr = h.freight_per_case, ne = h.near_expiry, pg = h.price_gap;
  const n = h.national;  // all-India values, present only in a region view
  $("#qtitle").textContent = `${h.periods.quarter_label}${state.region ? " · " + regionName(state.region) : " · All India"}`;
  const t = [
    ["Case fill rate", pct(c.fill_cases_pct), delta(c.fill_cases_pct, ly.fill_cases_pct),
      n && vsIndia(c.fill_cases_pct, n.fill_cases_pct)],
    ["Each fill rate", pct(c.fill_eaches_pct), delta(c.fill_eaches_pct, ly.fill_eaches_pct),
      n && vsIndia(c.fill_eaches_pct, n.fill_eaches_pct)],
    ["On time (≤60 min late)", pct(c.on_time_pct), delta(c.on_time_pct, ly.on_time_pct),
      n && vsIndia(c.on_time_pct, n.on_time_pct)],
    ["OTIF", pct(c.otif_pct), `<span class="muted">every order line ships short</span>`,
      n && vsIndia(c.otif_pct, n.otif_pct)],
    ["Excursions /100 chilled", num(c.excursions_per_100, 2),
      `<span class="muted">sensor &gt;8°C: ${num(c.sensor_over_8c_per_100, 1)}/100</span>`,
      n && vsIndia(c.excursions_per_100, n.excursions_per_100, { goodUp: false, fmt: (v) => num(v, 2), unit: "", d: 2 })],
    ["Returns % of dispatch", pct(c.returns_pct_of_dispatch, 3),
      `<span class="muted">${inr(c.credit_notes_inr)} credited</span>`,
      n && vsIndia(c.returns_pct_of_dispatch, n.returns_pct_of_dispatch, { goodUp: false, fmt: (v) => pct(v, 3), d: 3 })],
    [fr && fr.allocated ? "Freight ₹ / case (allocated)" : "Freight ₹ / case", fr && fr.current != null ? `₹${num(fr.current, 0)}` : "–",
      fr && fr.ly != null ? delta(fr.current, fr.ly, { goodUp: false, unit: "", d: 0 }) : `<span class="muted">partner API not loaded</span>`,
      n && vsIndia(fr && fr.current, n.freight_per_case, { goodUp: false, fmt: (v) => `₹${num(v, 0)}`, unit: "", d: 0 })],
    ["Near-expiry stock", inr(ne && ne.near_expiry_value_inr),
      `<span class="muted">${pct(ne && ne.near_expiry_pct_of_stock)} of stock · ${esc(ne && ne.snapshot_date)}</span>`,
      n && n.near_expiry && vsIndia(ne && ne.near_expiry_pct_of_stock, n.near_expiry.near_expiry_pct_of_stock,
        { goodUp: false, fmt: (v) => `${pct(v)} of stock` })],
    ["Shelf price vs MRP", pg && pg.avg_gap_vs_mrp_pct != null ? pct(pg.avg_gap_vs_mrp_pct) : "–",
      pg && pg.listings ? `<span class="muted">${pg.note ? "all-India (no cities in region) · " : ""}${num(pg.listings)} listings · ${num(pg.listings_above_mrp)} above MRP</span>`
        : `<span class="muted">${esc((pg && pg.note) || "BazaarPulse not loaded")}</span>`,
      // No comparison when the region has no BazaarPulse cities: it already shows all-India prices.
      n && n.price_gap && pg && !pg.note && vsIndia(pg.avg_gap_vs_mrp_pct, n.price_gap.avg_gap_vs_mrp_pct, { fmt: (v) => pct(v) })],
  ];
  $("#tiles").innerHTML = t.map(([k, v, d, nat]) =>
    `<div class="tile"><div class="k">${k}</div><div class="v">${v}</div><div class="d">${d}</div>` +
    (nat ? `<div class="d nat">${nat}</div>` : "") + `</div>`).join("");
  $("#tilenote").innerHTML = `Fill rate shown in cases (how Supply Chain commits) and eaches (how modern trade
    penalises); they differ because about a fifth of lines are booked in eaches with mixed case packs. ${state.region ? "Freight in a region view is allocated: invoices carry a warehouse, not a region, so each warehouse's bill is split by the cases it delivered to each region." : ""}
    Excludes test and soft-deleted outlets.`;
}

function regionName(code) {
  const r = (state.meta?.regions || []).find((x) => x.code === code);
  return r ? r.name : code;
}

/* ---------- sections ---------- */
function renderAlerts(alerts) {
  $("#alerts").innerHTML = alerts.length ? alerts.map((a) => `
    <div class="alert ${a.severity}">
      <div class="area">${esc(a.area)}</div>
      <div><div class="h">${esc(a.headline)}</div><div class="dt">${esc(a.detail)}</div></div>
      <button class="linkbtn" data-ask="${esc(a.ask)}">Ask why →</button>
    </div>`).join("") : `<p class="muted">Nothing above threshold.</p>`;
}

const fillCls = (v) => (v != null && v < 80 ? "bad" : "");
const SVC_COLS = [
  ["orders", "Orders", "num"], ["fill_cases_pct", "Case fill", "pct", fillCls],
  ["fill_eaches_pct", "Each fill", "pct", fillCls], ["on_time_pct", "On time", "pct"],
  ["otif_pct", "OTIF", "pct"],
];

function renderWorst() {
  const w = state.data.worst[state.worst];
  const lead = {
    outlet: [["outlet_code", "Outlet"], ["outlet_name", "Name"], ["city", "City"], ["channel", "Channel"]],
    route: [["route_code", "Route"], ["route_warehouse", "DC"]],
    warehouse: [["warehouse_code", "DC"]],
  }[state.worst];
  const minNote = { outlet: "min 5 orders (1 for week)", route: "min 20 orders (3 for month/week)", warehouse: "" }[state.worst];
  $("#worst").innerHTML = table(w, [...lead, ...SVC_COLS]) +
    `<p class="note">Sorted by case fill, worst first${minNote ? ", " + minNote : ""}.</p>`;
}

function renderService(d) {
  const p = d.headline.periods;
  $("#svcperiod").textContent = { quarter: p.quarter_label, month: p.month, week: `week of ${p.week_start}` }[state.period];
  $("#trend").innerHTML = lineChart(d.trend, "week_start", [
    { key: "fill_cases_pct", label: "Case fill %", color: "var(--accent)" },
    { key: "fill_eaches_pct", label: "Each fill %", color: "var(--series2)" },
    { key: "on_time_pct", label: "On time %", color: "var(--series3)" },
  ]);
  const regs = [...d.worst.region].map((r) => ({ ...r, name: regionName(r.region_code) }));
  $("#worst-region").innerHTML = table(regs, [["name", "Region"], ...SVC_COLS]);
  renderWorst();
}

function renderCold(c) {
  $("#cold").innerHTML = lineChart(c.monthly, "month", [
    { key: "sensor_over_8c_per_100", label: "Sensor >8°C per 100", color: "var(--bad)" },
    { key: "excursions_per_100", label: "Flagged excursions per 100", color: "var(--accent)" },
  ], { fmtY: (v) => v.toFixed(1) }) +
    `<p class="note">Chilled orders on non-reefer routes, latest month: ${pct(c.monthly.at(-1)?.on_non_reefer_pct)}.
     Cold-chain credit notes (RT06), latest month: ${inr(c.cold_chain_returns.at(-1)?.value_inr)}.</p>`;
  $("#expiry").innerHTML = table(c.near_expiry_by_warehouse, [
    ["warehouse_code", "DC"], ["near_expiry_value_inr", "≤30 days to expiry", "inr"],
    ["chilled_near_expiry_inr", "of which chilled", "inr"], ["batches", "Batches", "num"],
  ]) + `<p class="note">Valued at current list price. Source ageing_bucket is ignored (it disagrees with expiry dates).</p>`;
}

function renderMoney(m) {
  $("#freight").innerHTML = m.freight_by_warehouse ? table(m.freight_by_warehouse, [
    ["warehouse_code", "DC"], ["warehouse_name", "Name"], ["freight_per_case_inr", "₹/case", "num2"],
    ["per_case_ly_inr", "Same qtr LY", "num2"], ["freight_pct_of_dispatch", "% of dispatch", "pct"],
    ["billed_inr", "Billed", "inr"],
  ]) + `<p class="note">Billed = base + fuel surcharge + detention, from carrier invoices (not driver fuel entries).${m.freight_allocated
    ? " Region view: each warehouse's bill is allocated by its share of delivered cases to this region; ₹/case is the warehouse's rate." : ""}</p>`
    : `<p class="muted">Partner API data not loaded. Run the pipeline with the API up.</p>`;
  $("#returns").innerHTML = table(m.returns_by_category, [
    ["category", "Category"], ["credit_value_inr", "Credit notes", "inr"],
    ["pct_of_dispatch", "% of dispatch", "pct2"], ["leading_reason", "Leading reason"],
  ]) + `<p class="note">This quarter; approved + pending credit notes. Credit values look priced per unit on CASE returns (DQ20).</p>`;
  $("#carriers").innerHTML = m.carriers ? table(m.carriers, [
    ["carrier_name", "Carrier"], ["invoices", "Invoices", "num"], ["billed_inr", "Billed", "inr"],
    ["disputed_inr", "Disputed", "inr"], ["detention_inr", "Detention", "inr"],
    ["surcharge_over_index_inr", "Surcharge above index", "inr"],
    ["reefer_claims_non_reefer_carrier", "Reefer billed, no reefer", "num", (v) => (v > 0 ? "bad" : "")],
    ["invoices_outside_contracted_regions", "Outside contracted regions", "num"],
  ]) + (m.freight_allocated ? `<p class="note">Region's allocated share of each carrier's invoices (counts are allocated, so not whole invoices).</p>` : "")
    : `<p class="muted">Partner API data not loaded.</p>`;
}

function heat(v) {
  if (v == null) return "";
  return v > 0 ? "bad" : v < -15 ? "good" : "";
}

function renderPrice(p) {
  if (!p) { $("#price").innerHTML = `<p class="muted">BazaarPulse not scraped yet.</p>`; $("#abovemrp").innerHTML = ""; return; }
  const cities = [...new Set(p.grid.map((r) => r.city))];
  const cats = [...new Set(p.grid.map((r) => r.category))];
  const cell = (c, k) => p.grid.find((r) => r.city === c && r.category === k);
  const rows = cats.map((k) => "<tr><td>" + esc(k) + "</td>" + cities.map((c) => {
    const r = cell(c, k);
    return r ? `<td class="heat ${heat(r.avg_gap_pct)}" title="${r.listings} listings, deepest ${r.deepest_gap_pct}%, ${r.above_mrp} above MRP">${pct(r.avg_gap_pct)}</td>` : "<td>–</td>";
  }).join("") + "</tr>").join("");
  const mq = p.match_quality.map((m) => `${m.match_confidence}: ${m.listings}`).join(" · ");
  const label = p.note ? `<p class="banner">${esc(p.note)}</p>` : "";
  $("#price").innerHTML = label + (cities.length ? `<table><thead><tr><th>Category</th>${cities.map((c) => `<th class="n">${esc(c)}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table>
    <p class="note">Average (shelf price − MRP) / MRP per city and category, latest observation per listing
    (${esc(p.scrape?.run_at || "")}). Negative = retailers discounting below our MRP. SKU match: ${esc(mq)}.</p>`
    : `<p class="muted">No BazaarPulse listings.</p>`);
  $("#abovemrp").innerHTML = label + table(p.above_mrp, [
    ["city", "City"], ["retailer", "Retailer"], ["title", "Listing"], ["sku_code", "SKU"],
    ["shelf_price_inr", "Shelf ₹", "num2"], ["kestrel_mrp_inr", "MRP ₹", "num2"], ["gap_vs_mrp_pct", "Over MRP", "pct", () => "bad"],
  ]);
}

async function renderDQ() {
  const rows = await getJSON("/api/dq");
  $("#dqscope").hidden = !state.region;
  $("#dq").innerHTML = table(rows, [
    ["check_id", "ID"], ["area", "Area"], ["severity", "Severity", "text", (v) => "sev-" + v],
    ["description", "Finding"], ["affected_rows", "Rows", "num"], ["treatment", "How it is handled"],
  ]).replace(/<td class="([^"]*)">([^<]{60,})<\/td>/g, '<td class="$1" style="white-space:normal;min-width:240px">$2</td>');
}

/* ---------- ask ---------- */
function md(text) {
  const lines = esc(text).split("\n");
  let html = "", i = 0;
  const inline = (s) => s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/`([^`]+)`/g, "<code>$1</code>");
  while (i < lines.length) {
    if (/^\s*\|/.test(lines[i])) {
      const block = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) block.push(lines[i++]);
      const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
      const rows = block.filter((l) => !/^\s*\|?\s*:?-{2,}/.test(l));
      html += "<table><thead><tr>" + cells(rows[0]).map((c) => `<th>${c}</th>`).join("") + "</tr></thead><tbody>" +
        rows.slice(1).map((r) => "<tr>" + cells(r).map((c) => `<td>${c}</td>`).join("") + "</tr>").join("") + "</tbody></table>";
      continue;
    }
    if (/^\s*[-*] /.test(lines[i])) {
      html += "<ul>";
      while (i < lines.length && /^\s*[-*] /.test(lines[i])) html += `<li>${inline(lines[i++].replace(/^\s*[-*] /, ""))}</li>`;
      html += "</ul>";
      continue;
    }
    if (lines[i].trim()) html += `<p>${inline(lines[i].replace(/^#+\s*/, ""))}</p>`;
    i++;
  }
  return html;
}

function trailHTML(trail) {
  return trail.map((t, i) => {
    const res = t.error ? `<p class="sev-high">Error: ${esc(t.error)}</p>`
      : table(t.rows.map((r) => Object.fromEntries(t.columns.map((c, j) => [c, r[j]]))), t.columns.map((c) => [c, c]))
        + (t.truncated ? `<p class="note">Truncated to ${t.row_count} rows.</p>` : "");
    return `<details${trail.length === 1 ? " open" : ""}><summary>Query ${i + 1}: ${esc(t.purpose || "")}</summary><pre>${esc(t.sql)}</pre>${res}</details>`;
  }).join("");
}

async function doAsk(question) {
  const box = $("#answer");
  box.hidden = false;
  box.innerHTML = `<p class="spin">Working on it… (the model may run several queries)</p>`;
  try {
    const r = await getJSON("/api/ask", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, region: state.region || null }) });
    const badge = r.mode === "llm" ? `<span class="badge">${esc(r.model || "LLM")} · ${r.trail.length} queries · ${r.seconds ?? "?"}s</span>`
      : r.mode === "offline" ? `<span class="badge">offline: vetted query</span>` : `<span class="badge">error</span>`;
    box.innerHTML = `<div class="text">${md(r.answer)}</div>${badge}
      ${r.suggestions ? `<div class="chips">${r.suggestions.map((s) => `<button class="chip" data-ask="${esc(s)}">${esc(s)}</button>`).join("")}</div>` : ""}
      ${r.trail.length ? `<details><summary>Show the numbers behind this (SQL and results)</summary>${trailHTML(r.trail)}</details>` : ""}`;
    if (r.mode === "offline" && r.trail.length) box.querySelector("details").open = true;
  } catch (e) {
    box.innerHTML = `<p class="sev-high">${esc(e.message)}</p>`;
  }
}

/* ---------- wiring ---------- */
async function load() {
  document.body.style.cursor = "progress";
  try {
    const q = new URLSearchParams({ period: state.period });
    if (state.region) q.set("region", state.region);
    const d = await getJSON("/api/overview?" + q);
    state.data = d;
    renderTiles(d.headline);
    renderAlerts(d.alerts);
    renderService(d);
    renderCold(d.cold_chain);
    renderMoney(d.money);
    renderPrice(d.price);
  } catch (e) {
    $("#alerts").innerHTML = `<p class="sev-high">Could not load: ${esc(e.message)}</p>`;
  } finally {
    document.body.style.cursor = "";
  }
}

async function init() {
  $("#loginform").addEventListener("submit", doLogin);
  $("#logout").addEventListener("click", async () => {
    await fetch("/api/logout", { method: "POST" }); location.replace("/");
  });
  const m = await getJSON("/api/meta");
  state.meta = m;
  $("#whoami").textContent = `${m.user.name} · ${m.user.role}`;
  $("#asof").textContent = `data as of ${m.periods.as_of} · built ${m.build.built_at || "?"}`;
  const sel = $("#region");
  m.regions.forEach((r) => sel.insertAdjacentHTML("beforeend",
    `<option value="${esc(r.code)}">${esc(r.name)} (${esc(r.manager)})</option>`));
  const s = m.sources;
  const dot = (ok) => `<span class="dot" style="background:${ok ? "var(--good)" : "var(--bad)"}"></span>`;
  $("#sources").innerHTML =
    `<span title="Operational DB">${dot(true)}ERP</span>` +
    `<span title="${s.bazaarpulse.run_at || "not scraped"}">${dot(s.bazaarpulse.ok)}BazaarPulse ${s.bazaarpulse.listings || ""}</span>` +
    `<span title="through ${s.partner_api.through || "-"}">${dot(s.partner_api.ok)}Carrier API ${s.partner_api.invoices ? num(s.partner_api.invoices) : ""}</span>` +
    `<span>${dot(m.llm_available)}Ask: ${m.llm_available ? "LLM" : "offline"}</span>`;
  const sugg = await getJSON("/api/ask/suggestions");
  $("#suggest").innerHTML = sugg.slice(0, 5).map((q) => `<button class="chip" data-ask="${esc(q)}">${esc(q)}</button>`).join("");

  const params = new URLSearchParams(location.search);
  if (m.user.region) {
    // Regional manager: locked to their region (the server enforces this too).
    sel.querySelector('option[value=""]').remove();
    state.region = m.user.region; sel.value = state.region; sel.disabled = true;
  } else if (params.get("region")) { state.region = params.get("region").toUpperCase(); sel.value = state.region; }

  sel.addEventListener("change", () => {
    state.region = sel.value;
    const u = new URL(location); state.region ? u.searchParams.set("region", state.region) : u.searchParams.delete("region");
    history.replaceState(null, "", u);
    load();
  });
  $("#period").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.period = b.dataset.p;
    document.querySelectorAll("#period button").forEach((x) => x.classList.toggle("on", x === b));
    load();
  });
  $("#worsttabs").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    state.worst = b.dataset.d;
    document.querySelectorAll("#worsttabs button").forEach((x) => x.classList.toggle("on", x === b));
    renderWorst();
  });
  $("#askform").addEventListener("submit", (e) => { e.preventDefault(); const q = $("#q").value.trim(); if (q) doAsk(q); });
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-ask]"); if (!b) return;
    $("#q").value = b.dataset.ask; doAsk(b.dataset.ask);
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  await load();
  renderDQ();
}
init().catch((e) => { if (!loginShown) $("#alerts").innerHTML = `<p class="sev-high">${esc(e.message)}</p>`; });
