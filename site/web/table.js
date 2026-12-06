"use strict";
// Shared game table and price formatting for the board and drawer.
const MOVE_EPS = 0.05;

// Only the resolved stadium zone is venue evidence. GameCard.tz can default to
// Eastern, and kickoff_local can carry the schedule provider's zone instead.
function tableKickoffHtml(g) {
  const status = String(g.status || "").toLowerCase();
  if (status === "tbd" || /^tbd$/i.test(g.kickoff_utc || ""))
    return '<span class="sub kickoff-eastern">Kickoff TBD</span>';
  const utc = g.kickoff_utc;
  const date = typeof utc === "string" && /^\d{4}-\d\d-\d\d[T ]\d\d:\d\d/.test(utc) ? parseTs(utc) : null;
  if (!date || status === "unknown") return '<span class="sub kickoff-eastern">Kickoff unknown</span>';

  const eastern = kickoffClock(date, "America/New_York");
  let html = `<span class="sub kickoff-eastern">${esc(eastern.date + ", " + eastern.time)}</span>`;
  const zone = typeof g.stadium?.timezone === "string" ? g.stadium.timezone.trim() : "";
  // Reject ambiguous fixed abbreviations such as EST; require an IANA location.
  if (!zone.includes("/") && zone !== "UTC")
    return html + '<span class="sub kickoff-local">Local time zone unknown</span>';
  try {
    const local = kickoffClock(date, zone);
    if (local.offset !== eastern.offset) {
      const label = (local.dateKey === eastern.dateKey ? "" : local.date + ", ") + local.time;
      html += `<span class="sub kickoff-local">Local: ${esc(label)}</span>`;
    }
  } catch (_) {
    html += '<span class="sub kickoff-local">Local time zone unknown</span>';
  }
  return html;
}
function kickoffClock(date, zone) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: zone, weekday: "short", year: "numeric", month: "numeric", day: "numeric",
    hour: "numeric", minute: "2-digit", hour12: true, timeZoneName: "short",
  }).formatToParts(date);
  const value = key => parts.find(part => part.type === key)?.value;
  const offset = new Intl.DateTimeFormat("en-US", {timeZone: zone, timeZoneName: "shortOffset"})
    .formatToParts(date).find(part => part.type === "timeZoneName").value;
  // en-US ICU often labels London summer as GMT+1. Use its local BST/GMT names.
  const label = zone === "Europe/London" ? (offset === "GMT+1" ? "BST" : "GMT") : value("timeZoneName");
  return {
    date: `${value("weekday")}, ${value("month")}/${value("day")}`,
    dateKey: `${value("year")}-${value("month")}-${value("day")}`,
    time: `${value("hour")}:${value("minute")} ${value("dayPeriod")} ${label}`, offset,
  };
}

function moveTag(open, now, invert = false) {
  if (!isNum(open) || !isNum(now)) return "";
  const d = Number(now) - Number(open);
  if (Math.abs(d) < MOVE_EPS) return "";
  const up = invert ? d < 0 : d > 0;
  return `<span class="mv ${up ? "up" : "dn"}" title="changed ${d > 0 ? "+" : ""}${d.toFixed(1)} from baseline">${d > 0 ? "▲" : "▼"}${Math.abs(d).toFixed(1)}</span>`;
}
function openNow(open, now, fmt) {
  if (!isNum(open) && !isNum(now)) return `<span class="muted">—</span>`;
  const o = isNum(open) ? fmt(open) : "—";
  const n = isNum(now) ? fmt(now) : "—";
  return (isNum(open) && isNum(now) && Math.abs(open - now) < MOVE_EPS) ? n : `<span class="muted">${o}</span> → ${n}`;
}
function tierChip(e) {
  if (!e || !isNum(e.edge_pts)) return "";
  const tier = e.tier || "none";
  const txt = (e.edge_pts >= 0 ? "+" : "") + Number(e.edge_pts).toFixed(1);
  const tip = `${e.side || ""} ${fmtLine(e.line)} @ ${fmtOdds(e.odds)} · fair ${fmtTotal(e.fair_line)} · ${tier}`
    + (isNum(e.confidence) ? ` · conf ${Number(e.confidence).toFixed(2)}` : "");
  return `<span class="tierchip ${esc(tier)}" title="${esc(tip)}">${txt}</span>`;
}
function retainedForecastText(wx, now = Date.now()) {
  if (!wx.retained) return "";
  const stamp = wx.retained_from || wx.fetched_at;
  const minutes = Math.floor((now - Date.parse(stamp)) / 60000);
  const age = Number.isFinite(minutes) ? ` · ${minutes} min ago` : "";
  return `Forecast from ${fmtShortET(stamp)}${age} (${reasonText(wx.retained_reason)})`;
}
function weatherCoverageHtml(g) {
  const wx = g.weather || {}, issues = [];
  if (wx.retained) return `<span class="coverage-note pricing-stale muted">${esc(retainedForecastText(wx))}</span>`;
  if (missingForecastFields(g).length) issues.push("Forecast incomplete");
  if (wx.point_aged) issues.push("Point forecast aged");
  if (wx.ensemble_status === "retained_members_degraded" || (wx.ensemble_unverified_sources || []).length) issues.push("Ensemble unverified");
  else if (wx.ensemble_status === "partial_members_degraded") issues.push("Partial ensemble");
  else if (wx.ensemble_status === "unavailable_degraded") issues.push("Ensemble unavailable");
  else if (wx.ensemble_status === "aged_members") issues.push("Older ensemble");
  return issues.length ? `<span class="coverage-note">${esc(issues.join(" · "))}</span>` : "";
}
function spreadSrcLabel(src) {
  if (!src) return "?";
  return src === "fallback" ? "fallback (weighted median)" : `avg of ${src}`;
}
function marketCoverage(g, market) {
  const c = g.consensus || {}, saved = c[`${market}_n_books`];
  if (isNum(saved)) return Number(saved);
  // Older payloads collapsed spread and total counts. Count their live market
  // quotes independently until a refreshed payload supplies explicit counts.
  return Object.values(g.odds || {}).filter((markets) => {
    const q = markets[market];
    return q && isNum(market === "spread" ? q.home_line : q.line);
  }).length;
}
function totalBaselineLabel(g, quote, consensus = false) {
  const kind = quote[consensus ? "total_open_kind" : "open_kind"];
  if (kind === "true_open") return "true opener";
  if (kind === "first_seen") return "first seen";
  if (g.sport !== "cfb") return "first seen";
  const prefix = consensus ? "total_open" : "open";
  const seen = parseTs(quote[`${prefix}_ts`]), target = parseTs(quote[`${prefix}_target_ts`]);
  if (seen && target) return seen > target ? "first seen (after T−6d)" : "T−6d";
  return "baseline (T−6d / first seen)";
}
const PRICING_STALE_MS = 150 * 60000;
function pricingAge(g, now = Date.now()) {
  return pricingAgeAt(g.fair?.priced_at, now);
}
function pricingAgeAt(stamp, now) {
  const age = now - Date.parse(stamp);
  return Number.isFinite(age) && age > PRICING_STALE_MS ? `priced ${Math.floor(age / 60000)} min ago` : "";
}
function paintBetOnlineAges() {
  const now = Date.now();
  for (const el of document.querySelectorAll("[data-priced-at]")) {
    const age = pricingAgeAt(el.dataset.pricedAt, now);
    if (el.textContent === age) continue;
    el.textContent = age;
    el.parentElement.classList.toggle("pricing-stale", !!age);
    el.parentElement.title = age;
  }
}
function pricingStatusLines(g) {
  const age = pricingAge(g);
  return age ? [["pricing status", age]] : [];
}
function pricingStatusAttrs(g, label = "") {
  const age = pricingAge(g);
  const title = [label, age].filter(Boolean).join(" · ");
  return (age ? 'class="pricing-stale" ' : '') + (title ? `title="${esc(title)}"` : '');
}
function quoteAgeText(ts, now = Date.now()) {
  const age = now - Date.parse(ts);
  if (!Number.isFinite(age) || age < 0) return "";
  return `observed ${Math.floor(age / 60000)} min ago`;
}
function totalPriceQuotes(g, side = null) {
  if (!(Date.parse(g.kickoff_utc) > Date.now())) return [];
  return ((g.total_prices || {}).quotes || []).filter(q => EXCHANGE_BOOKS.has(q.book)
    && (!side || q.side === side))
    .sort((a, b) => (Date.parse(quoteClock(b)) || 0) - (Date.parse(quoteClock(a)) || 0));
}
function pricePercent(value) { return isNum(value) ? `${(Number(value) * 100).toFixed(1)}%` : "—"; }
function roiLabel(value) { return `${value > 0 ? "+" : ""}${(value * 100).toFixed(1)}%`; }
function totalPriceLabel(quote) {
  return `${quote.side === "under" ? "U" : "O"} ${fmtTotal(quote.line)} · ${fmtOdds(quote.odds)}`;
}
function boardWeatherHtml(g) {
  const wind = decisionNumber(g, "wind_mph"), dir = decisionNumber(g, "wind_dir_deg");
  const rain = decisionNumber(g, "rain_mm"), temp = decisionNumber(g, "temp_f");
  const bearing = dir === null ? "" : " " + ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][Math.round(dir / 45) % 8];
  const record = publishedDecision(g);
  const reasons = (record?.discovery_reasons || []).map(code =>
    reasonText(code, record.thresholds).replace(/^Watch · /, "")).join(" · ");
  return `<div class="weather-values${forecastCurrent(g) ? "" : " muted"}" title="${esc(staleForecastText(g))}">
    <span>${fmtNum(wind)} mph${bearing}</span><span>${fmtNum(rain)} mm</span><span>${fmtNum(temp, 0)} °F</span>
  </div>${reasons ? `<span class="sub">${esc(reasons)}</span>` : ""}`;
}

function betOnlineHtml(g) {
  const total = g.odds?.betonline?.total || {}, spread = g.odds?.betonline?.spread;
  if (!isNum(total.open_line) && !isNum(total.line) && !isNum(spread?.home_line)) return '<span class="sub">Unavailable</span>';
  const delta = isNum(total.line) && isNum(total.open_line) ? ` · ${fmtLine(total.line - total.open_line)} pts` : "";
  const baseline = isNum(total.open_line) ? totalBaselineLabel(g, total).replace("true opener", "open") : "Opener unavailable";
  return `<div ${pricingStatusAttrs(g)}><div>${fmtTotal(total.open_line)} → <b>${fmtTotal(total.line)}</b>${delta}</div>
    <span class="sub">${esc(baseline)}${isNum(spread?.home_line) ? ` · home ${fmtLine(spread.home_line)}` : ""}</span>
    ${g.fair?.priced_at ? `<span class="sub" data-priced-at="${esc(g.fair.priced_at)}">${esc(pricingAge(g))}</span>` : ""}</div>`;
}

function exchangeTotalsHtml(g) {
  const best = ["under", "over"].map(side => g.total_prices?.[`best_${side}`]).filter(q => q && EXCHANGE_BOOKS.has(q.book));
  return best.map(q => {
    const age = Date.now() - Date.parse(q.depth_fetched_at);
    const size = q.available_cash_stake ?? q.liquidity_dollars;
    const verified = q.liquidity_status === "verified" && q.settlement_verified === true && q.fee_status === "current_fee_verified"
      && finiteValue(size) && age >= 0 && age <= 30000
      && (!q.expires_at || Date.parse(q.expires_at) > Date.now());
    const depth = !verified ? "Depth unverified" : size < 500 ? "Thin depth" : "";
    return `<div class="exchange-quote"><span><b>${totalPriceLabel(q)}</b> · ${esc(bookLabel(q.book))}</span>${depth ? `<span class="sub">${depth}</span>` : ""}</div>`;
  }).join("") || '<span class="sub">No ranked exchange total</span>';
}

// ── sorting (pure; unit-tested in site/worker/test/table-sort.test.mjs) ──────
// Missing = null/undefined/NaN/+-Infinity/"" (sort keys use -Infinity for "no value"). Missing always
// sorts last in either direction; ties break on kickoff then game_id so the order is deterministic.
function sortMissing(v) {
  return v == null || v === "" || v === -Infinity || v === Infinity || (typeof v === "number" && Number.isNaN(v));
}
function compareSortValues(x, y, dir) {
  const mx = sortMissing(x), my = sortMissing(y);
  if (mx || my) return mx && my ? 0 : mx ? 1 : -1;
  let c;
  if (typeof x === "string" || typeof y === "string") c = String(x).localeCompare(String(y));
  else c = x === y ? 0 : x < y ? -1 : 1;
  return c * (dir < 0 ? -1 : 1);
}
function sortGames(rows, key, dir) {
  const kick = (g) => { const t = Date.parse(g.kickoff_utc); return Number.isNaN(t) ? Infinity : t; };
  return rows.sort((a, b) => compareSortValues(key(a), key(b), dir)
    || (kick(a) === kick(b) ? 0 : kick(a) < kick(b) ? -1 : 1)
    || String(a.game_id).localeCompare(String(b.game_id)));
}
const WATCH_GROUPS = [
  ["signal", "Flag"], ["near", "Watch"], ["other", "Other games"],
];
const TABLE_COLUMNS = [
  ["Matchup", "game", g => Date.parse(g.kickoff_utc)],
  ["Weather", "weather", g => decisionNumber(g, "wind_mph")],
  ["BetOnline total", "betonline", g => g.odds?.betonline?.total?.line],
  ["Best exchange totals", "exchange", g => g.total_prices?.best_under?.line],
  ["Stadium tools", "tools"],
];

// Signals presets can supply their own order within each group.
function renderTable(rows, {keepOrder = false} = {}) {
  const head = document.querySelector("#table thead"), body = document.querySelector("#table tbody");
  head.innerHTML = "<tr>" + TABLE_COLUMNS.map(([label, id, key]) => {
    const active = STATE.sort === id;
    const direction = STATE.dir < 0 ? "descending" : "ascending";
    return key ? `<th scope="col" aria-sort="${active ? direction : "none"}"><button type="button" class="column-sort" data-col="${id}">${label}${active ? (STATE.dir < 0 ? " ↓" : " ↑") : ""}</button></th>`
      : `<th scope="col">${label}</th>`;
  }).join("") + "</tr>";
  head.querySelectorAll(".column-sort").forEach(button => button.addEventListener("click", () => {
    const id = button.dataset.col;
    STATE.dir = STATE.sort === id ? -STATE.dir : id === "game" ? 1 : -1;
    STATE.sort = id;
    render();
    head.querySelector(`[data-col="${id}"]`)?.focus();
  }));

  rows = rows.filter(g => upcomingGame(g) && (showAllBoardGames(STATE) || publishedDecision(g)?.discovery_state !== "ineligible"));
  const sort = TABLE_COLUMNS.find(([, id]) => id === STATE.sort)?.[2];
  if (sort) sortGames(rows, sort, STATE.dir);
  else if (!keepOrder) sortGames(rows, TABLE_COLUMNS[0][2], 1);
  if (!rows.length) {
    const unavailable = typeof LOAD_ERRORS !== "undefined" && (LOAD_ERRORS.meta || LOAD_ERRORS[STATE.sport]);
    const message = unavailable ? "Game data unavailable. Reload to retry." : "No upcoming games match these filters.";
    body.innerHTML = document.getElementById("watch-summary")?.hidden === false ? ""
      : `<tr><td class="empty" colspan="${TABLE_COLUMNS.length}">${message}</td></tr>`;
    return;
  }

  const groups = {signal: [], near: [], other: []};
  for (const g of rows) {
    const kind = publishedDecision(g)?.discovery_state;
    (kind === "signal" || kind === "near" ? groups[kind] : groups.other).push(g);
  }
  body.innerHTML = WATCH_GROUPS.map(([kind, label]) => groups[kind].length ? `
    <tr class="watch-group ${kind}"><th colspan="${TABLE_COLUMNS.length}">${label} <span>${groups[kind].length}</span></th></tr>
    ${groups[kind].map(g => `<tr class="watch-game" data-game="${esc(g.game_id)}">
      <td class="matchup"><div class="matchup-heading"><strong>${esc(gameLabel(g))}${g.neutral ? " (N)" : ""}</strong>${watchBadge(g)}</div>
        ${tableKickoffHtml(g)}<span class="sub stadium-name">${esc(g.stadium?.name || "Stadium unavailable")}</span></td>
      <td class="weather-cell">${boardWeatherHtml(g)}</td>
      <td class="betonline-cell"><span class="price-heading">BetOnline total</span>${betOnlineHtml(g)}</td>
      <td class="exchange-cell"><span class="price-heading">Best exchange totals</span>${exchangeTotalsHtml(g)}</td>
      <td class="game-tools">${coordinateControl(g, "table")}<button type="button" class="game-detail controlbtn" data-game="${esc(g.game_id)}" aria-label="${esc("Details for " + gameLabel(g))}">Details</button></td>
    </tr>`).join("")}` : "").join("");
  body.querySelectorAll(".game-detail").forEach(button => button.addEventListener("click", () => openDrawer(button.dataset.game)));
}
