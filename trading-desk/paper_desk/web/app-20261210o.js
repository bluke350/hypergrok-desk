"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const COINS = ["BTC", "ETH", "SOL", "HYPE"];
const COIN_NAMES = { BTC: "Bitcoin", ETH: "Ethereum", SOL: "Solana", HYPE: "Hyperliquid" };
const INTERVALS = ["1m", "5m", "15m", "1h", "4h"];
const INTERVAL_HOURS = { "1m": 6, "5m": 24, "15m": 72, "1h": 168, "4h": 720 };
const FEE_RATE = 0.00045;
const AUTO_STRATEGY_NAMES = { ema: "EMA 9/21", breakout: "Breakout 20", auto: "Agent", flat: "Stand aside" };
const AUTO_UNIVERSE_NAMES = { EVERY: "All universes", NEW: "New listings", DEX: "DEX movers", ALL: "4 majors", BTC: "BTC", ETH: "ETH", SOL: "SOL", HYPE: "HYPE" };
const AUTO_SIZING_NAMES = { normal: "Normal risk", aggressive: "Aggressive risk" };

const S = {
  coin: "BTC",
  interval: "5m",
  side: "long",
  orderType: "market",
  limitAuto: true,
  leverage: 2,
  markets: {},
  market: null,
  account: null,
  positions: [],
  orders: [],
  fills: [],
  journal: [],
  curve: [],
  state: null,
  candles: [],
  auto: null,
  forward: null,
  scout: null,
  scoutCrossesPrimed: false,
  seenScoutCrosses: {},
  autoBusy: false,
  submitting: false,
  refreshing: false,
  lastError: "",
  resetRevision: null,
  resetBusy: false,
  lastStateAt: 0,
  lastStateError: "",
  notifyEnabled: false,
  heartbeatState: "",
  focusCandles: [],
  focusMinutes: 15,
  focusLoading: false,
  focusError: "",
};

let chart = null;
let focusChart = null;
let toastTimer = null;

// -- formatting ------------------------------------------------------------

const usd2 = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});
const usd0 = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  maximumFractionDigits: 0,
});

function fmtUsd(value, digits = 2) {
  if (!Number.isFinite(Number(value))) return "—";
  return (digits === 0 ? usd0 : usd2).format(Number(value));
}
function fmtPrice(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const digits = n >= 1000 ? 2 : n >= 1 ? 4 : 6;
  return n.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
function fmtQty(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const digits = Math.abs(n) >= 1000 ? 2 : Math.abs(n) >= 1 ? 4 : 6;
  return n.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
function fmtSigned(value, digits = 2) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const sign = n > 0 ? "+" : n < 0 ? "−" : "";
  return `${sign}$${Math.abs(n).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}
function fmtPct(value, digits = 2) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return `${n > 0 ? "+" : n < 0 ? "−" : ""}${Math.abs(n).toFixed(digits)}%`;
}
function fmtCompact(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  const abs = Math.abs(n);
  if (abs >= 1e9) return `$${(n / 1e9).toFixed(2)}B`;
  if (abs >= 1e6) return `$${(n / 1e6).toFixed(2)}M`;
  if (abs >= 1e3) return `$${(n / 1e3).toFixed(1)}K`;
  return `$${n.toFixed(2)}`;
}
function fmtClock(iso) {
  if (!iso) return "waiting for first tick…";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "waiting for first tick…";
  return `last tick ${date.toISOString().slice(11, 19)} UTC`;
}
function fmtFillTime(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toISOString().slice(11, 19);
}
function pnlClass(value) {
  const n = Number(value);
  return n > 0 ? "up" : n < 0 ? "down" : "flat";
}

// -- api -------------------------------------------------------------------

async function api(path, options = {}) {
  const response = await fetch(path, { cache: "no-store", ...options });
  const text = await response.text();
  let payload;
  try {
    payload = JSON.parse(text);
  } catch {
    throw new Error(text || `HTTP ${response.status}`);
  }
  if (!response.ok) {
    const failure = new Error(payload.error || `HTTP ${response.status}`);
    failure.payload = payload;
    throw failure;
  }
  return payload;
}

function setFeed(state, label) {
  const pill = $("#feedStatus");
  pill.dataset.state = state;
  $("#feedLabel").textContent = label;
}

function fmtAgo(seconds) {
  const n = Math.max(0, Math.round(Number(seconds) || 0));
  if (n < 60) return `${n}s ago`;
  if (n < 3600) return `${Math.round(n / 60)}m ago`;
  if (n < 86400) return `${(n / 3600).toFixed(1)}h ago`;
  return `${Math.round(n / 86400)}d ago`;
}

function shortAge(seconds) {
  const n = Math.max(0, Math.round(Number(seconds) || 0));
  if (n < 60) return `${n}s`;
  if (n < 3600) return `${Math.round(n / 60)}m`;
  return `${Math.round(n / 3600)}h`;
}

function renderFeed(data = S.state) {
  const banner = $("#feedBanner");
  if (!banner) return;
  const health = data?.feed_health || {};
  const stale = Boolean(data?.stale);
  const stalled = Boolean(health.stalled ?? stale);
  const error = health.last_error || data?.error || "";
  if (!stale && !stalled && !error) {
    banner.hidden = true;
    return;
  }
  banner.hidden = false;
  banner.classList.toggle("stalled", stalled);
  $("#feedBannerTitle").textContent = stalled ? "Market feed stalled" : "Market feed degraded";
  const parts = [];
  if (health.last_success_at) {
    const age = health.age_seconds;
    parts.push(`last successful read ${fmtAgo(age)} (${fmtClock(health.last_success_at)})`);
  } else {
    parts.push("no successful market read yet");
  }
  if (error) parts.push(String(error));
  parts.push("paper marks and stops are frozen until the feed recovers");
  $("#feedBannerText").textContent = parts.join(" · ");
  setFeed(stalled ? "offline" : "warning", stalled ? "FEED STALLED" : "FEED STALE");
}

function renderHeartbeat() {
  const pill = $("#deskHeartbeat");
  if (!pill) return;
  const label = $("#deskHeartbeatLabel");
  const now = Date.now();
  const age = S.lastStateAt ? (now - S.lastStateAt) / 1000 : null;
  let state = "connecting";
  let text = "DESK CONNECTING";
  if (!navigator.onLine) {
    state = "offline";
    text = "DESK OFFLINE";
  } else if (age !== null) {
    // Background tabs are timer-throttled by the browser (down to ~1/min),
    // so don't declare the desk stale/offline just for being unfocused.
    const liveFor = document.hidden ? 75 : 12;
    const staleFor = document.hidden ? 180 : 30;
    if (age <= liveFor) {
      state = "live";
      text = `DESK LIVE · ${Math.max(0, Math.round(age))}s`;
    } else if (age <= staleFor) {
      state = "warning";
      text = `DESK STALE · ${Math.round(age)}s`;
    } else {
      state = "offline";
      text = `DESK OFFLINE · ${Math.round(age)}s`;
    }
  }
  pill.dataset.state = state;
  label.textContent = text;
  const previous = S.heartbeatState;
  S.heartbeatState = state;
  if (previous && previous !== state && (state === "warning" || state === "offline")) {
    notifyDesk(state, age);
  }
  const ageText = age === null ? "" : ` ${shortAge(age)}`;
  const title =
    state === "live"
      ? `● ${shortAge(age)} · Paper Desk`
      : state === "warning"
        ? `⚠ stale ${shortAge(age)} · Paper Desk`
        : state === "offline"
          ? `⛔ offline${ageText} · Paper Desk`
          : "Paper Desk · connecting";
  if (document.title !== title) document.title = title;
  const auto = S.auto;
  const tick = $("#autoTick");
  if (tick) {
    if (!auto) {
      tick.textContent = "waiting";
      tick.className = "";
    } else if (!auto.enabled) {
      tick.textContent = "paused";
      tick.className = "";
    } else {
      const lastRun = Date.parse(auto.last_run || "");
      if (!Number.isFinite(lastRun)) {
        tick.textContent = "unknown";
        tick.className = "";
      } else {
        const seconds = Math.max(0, Math.round((now - lastRun) / 1000));
        tick.textContent = fmtAgo(seconds);
        tick.className = seconds > 120 ? "stale" : seconds > 60 ? "warn" : "";
      }
    }
  }
  const footer = $("#lastUpdated");
  if (footer) {
    footer.textContent =
      age === null
        ? "waiting for first tick…"
        : `desk updated ${fmtAgo(age)} · ${fmtClock(S.state?.as_of)}`;
  }
  pill.title =
    age === null
      ? "Waiting for the first desk update"
      : `Last successful desk update ${fmtAgo(age)}${S.lastStateError ? ` · ${S.lastStateError}` : ""}`;
}

function sendNotification(title, body) {
  if (!("Notification" in window) || Notification.permission !== "granted") return false;
  try {
    new Notification(title, {
      body,
      tag: "desk-heartbeat",
      renotify: true,
    });
    return true;
  } catch {
    return false;
  }
}

function notifyDesk(state, age) {
  if (!S.notifyEnabled) return false;
  const seconds = Math.max(0, Math.round(age || 0));
  const title = state === "offline" ? "Paper desk offline" : "Paper desk stale";
  const body = `Last desk update ${fmtAgo(seconds)}. ${
    state === "offline"
      ? "The page may be disconnected."
      : "The connection is slowing down."
  }`;
  if (sendNotification(title, body)) return true;
  S.notifyEnabled = false;
  localStorage.setItem("deskNotify", "0");
  renderNotifyButton();
  return false;
}

function renderNotifyButton() {
  const button = $("#notifyBtn");
  if (!button) return;
  if (!("Notification" in window)) {
    button.disabled = true;
    button.title = "Desktop notifications are not supported in this browser";
    button.setAttribute("aria-label", "Desktop notifications are not supported");
    return;
  }
  const on = S.notifyEnabled;
  button.dataset.on = on ? "true" : "false";
  button.setAttribute("aria-pressed", on ? "true" : "false");
  if (on) {
    button.title = "Desktop alerts on";
    button.setAttribute("aria-label", "Disable desktop alerts");
  } else if (Notification.permission === "denied") {
    button.title = "Desktop alerts blocked in browser settings";
    button.setAttribute("aria-label", "Desktop alerts blocked in browser settings");
  } else {
    button.title = "Enable desktop alerts";
    button.setAttribute("aria-label", "Enable desktop alerts");
  }
}

function initNotify() {
  const button = $("#notifyBtn");
  if (!button) return;
  if (!("Notification" in window)) {
    button.disabled = true;
    button.title = "Desktop notifications are not supported in this browser";
    button.setAttribute("aria-label", "Desktop notifications are not supported");
    return;
  }
  S.notifyEnabled =
    localStorage.getItem("deskNotify") === "1" &&
    Notification.permission === "granted";
  renderNotifyButton();
}

async function toggleNotify() {
  if (!("Notification" in window)) {
    showToast("This browser does not support desktop notifications.", "error");
    return;
  }
  if (S.notifyEnabled) {
    S.notifyEnabled = false;
    localStorage.setItem("deskNotify", "0");
    renderNotifyButton();
    showToast("Desktop alerts off.", "success");
    return;
  }
  if (Notification.permission === "denied") {
    showToast("Notifications are blocked for this site. Enable them in browser settings.", "error");
    return;
  }
  let permission = Notification.permission;
  if (permission === "default") {
    try {
      permission = await Notification.requestPermission();
    } catch {
      permission = "denied";
    }
  }
  if (permission !== "granted") {
    showToast("Desktop alerts were not enabled.", "error");
    renderNotifyButton();
    return;
  }
  S.notifyEnabled = true;
  const current = S.heartbeatState;
  const age = S.lastStateAt ? (Date.now() - S.lastStateAt) / 1000 : 0;
  const ok =
    current === "warning" || current === "offline"
      ? notifyDesk(current, age)
      : sendNotification(
          "Desktop alerts on",
          "You will be notified if the paper desk goes stale or offline."
        );
  if (!ok) {
    S.notifyEnabled = false;
    localStorage.setItem("deskNotify", "0");
    renderNotifyButton();
    showToast("Desktop alerts are not available in this browser.", "error");
    return;
  }
  localStorage.setItem("deskNotify", "1");
  renderNotifyButton();
  showToast("Desktop alerts on.", "success");
}

function showToast(message, type = "") {
  const toast = $("#toast");
  toast.textContent = message;
  toast.className = `toast show ${type}`.trim();
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.className = "toast";
  }, 4200);
}

// -- controls --------------------------------------------------------------

function buildControls() {
  $("#ticker").innerHTML = COINS.map(
    (coin) => `
      <div class="ticker-item" data-tick="${coin}">
        <span class="tick-coin">${coin}</span>
        <span class="tick-price">—</span>
        <span class="tick-change flat">—</span>
      </div>`
  ).join("");

  $("#coinTabs").innerHTML = COINS.map(
    (coin) => `
      <button class="coin-tab ${coin === S.coin ? "active" : ""}" type="button"
        data-coin="${coin}" role="tab" aria-selected="${coin === S.coin}">
        <span class="coin-glyph">${coin[0]}</span>${coin}
      </button>`
  ).join("");

  $("#timeframes").innerHTML = INTERVALS.map(
    (interval) => `
      <button type="button" data-interval="${interval}" class="${interval === S.interval ? "active" : ""}">
        ${interval}
      </button>`
  ).join("");
}

function syncControls() {
  $$("#coinTabs [data-coin]").forEach((button) => {
    const active = button.dataset.coin === S.coin;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  $$("#timeframes [data-interval]").forEach((button) => {
    button.classList.toggle("active", button.dataset.interval === S.interval);
  });
  $$("#sideToggle [data-side]").forEach((button) => {
    button.classList.toggle("active", button.dataset.side === S.side);
  });
  $$("#leveragePills [data-lev]").forEach((button) => {
    button.classList.toggle("active", Number(button.dataset.lev) === S.leverage);
  });
  $$("#orderType [data-order-type]").forEach((button) => {
    button.classList.toggle("active", button.dataset.orderType === S.orderType);
  });
  $("#chart").setAttribute("aria-label", `${S.coin} paper price chart`);
}

function bindEvents() {
  $("#coinTabs").addEventListener("click", (event) => {
    const button = event.target.closest("[data-coin]");
    if (!button || button.dataset.coin === S.coin) return;
    S.coin = button.dataset.coin;
    S.market = S.markets[S.coin] || null;
    if (S.orderType === "limit") {
      $("#limitPrice").value = S.market ? String(S.market.mid) : "";
      S.limitAuto = true;
    }
    syncControls();
    renderAll();
    loadCandles();
    loadFocusCandles();
  });

  $("#focusTabs").addEventListener("click", (event) => {
    const button = event.target.closest("[data-focus]");
    if (!button) return;
    S.focusMinutes = Number(button.dataset.focus) || 15;
    renderFocus();
  });

  $("#timeframes").addEventListener("click", (event) => {
    const button = event.target.closest("[data-interval]");
    if (!button || button.dataset.interval === S.interval) return;
    S.interval = button.dataset.interval;
    syncControls();
    loadCandles();
  });

  $("#sideToggle").addEventListener("click", (event) => {
    const button = event.target.closest("[data-side]");
    if (!button) return;
    S.side = button.dataset.side;
    syncControls();
    renderTicket();
  });

  $("#orderType").addEventListener("click", (event) => {
    const button = event.target.closest("[data-order-type]");
    if (!button) return;
    setOrderType(button.dataset.orderType);
  });

  $("#leveragePills").addEventListener("click", (event) => {
    const button = event.target.closest("[data-lev]");
    if (!button) return;
    S.leverage = Number(button.dataset.lev);
    syncControls();
    renderTicket();
  });

  $("#presetRow").addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    const available = Math.max(0, Number(S.account?.buying_power || 0));
    const pct = button.dataset.max ? 1 : Number(button.dataset.pct || 0);
    const amount = Math.max(10, Math.floor(available * pct));
    $("#notional").value = String(amount);
    updateTicketSummary();
  });

  $("#notional").addEventListener("input", updateTicketSummary);
  $("#limitPrice").addEventListener("input", () => {
    S.limitAuto = false;
    updateTicketSummary();
  });
  $("#orderForm").addEventListener("submit", submitOrder);

  $("#positionsBody").addEventListener("click", (event) => {
    const button = event.target.closest("[data-close]");
    if (button) closePosition(button.dataset.close, button);
  });

  $("#ordersBody").addEventListener("click", (event) => {
    const button = event.target.closest("[data-cancel-order]");
    if (button) cancelOrder(button.dataset.cancelOrder, button);
  });

  $("#autoToggle").addEventListener("click", toggleAuto);
  $("#autoCoin").addEventListener("change", autoSettingsChanged);
  $("#autoStrategy").addEventListener("change", autoSettingsChanged);
  $("#autoSizing").addEventListener("change", autoSettingsChanged);
  $("#autoInterval").addEventListener("change", autoSettingsChanged);
  $("#autoDrawdown").addEventListener("change", autoSettingsChanged);
  $("#killSwitch").addEventListener("click", killSwitch);
  const __grokBtn = $("#grokTuneBtn"); if (__grokBtn) __grokBtn.addEventListener("click", askGrokTune);

  $("#mobileTradeBar").addEventListener("click", (event) => {
    const side = event.target.closest("[data-mobile-side]");
    if (side) openTicketSheet(side.dataset.mobileSide);
    else if (event.target.closest("#mobileTradeBtn")) openTicketSheet();
  });
  $("#ticketClose").addEventListener("click", closeTicketSheet);
  $("#ticketBackdrop").addEventListener("click", closeTicketSheet);
  $("#notifyBtn").addEventListener("click", toggleNotify);
  $("#shortcutsBtn").addEventListener("click", openShortcuts);
  $("#shortcutsModal").addEventListener("click", (event) => {
    if (event.target.closest("[data-close-shortcuts]")) closeShortcuts();
  });

  $("#resetBtn").addEventListener("click", openReset);
  $("#resetModal").addEventListener("click", (event) => {
    if (event.target.closest("[data-close-modal]")) closeReset();
  });
  $("#confirmReset").addEventListener("click", resetAccount);
  document.addEventListener("keydown", handleShortcut);
  window.addEventListener("resize", () => {
    if (window.innerWidth > 760) closeTicketSheet();
  });
}

// -- state -----------------------------------------------------------------

function applyState(data) {
  if (!data) return;
  renderFeed(data);
  if (!data.account) {
    S.lastError = data.error || "market data unavailable";
    return;
  }
  S.state = data;
  S.account = data.account;
  S.positions = Array.isArray(data.positions) ? data.positions : [];
  S.orders = Array.isArray(data.orders) ? data.orders : [];
  S.fills = Array.isArray(data.fills) ? data.fills : [];
  S.journal = Array.isArray(data.journal) ? data.journal : [];
  S.curve = Array.isArray(data.equity_curve) ? data.equity_curve : [];
  S.auto = data.auto || null;
  S.forward = data.forward_review || null;
  S.scout = data.scout_agent || null;
  S.grok = data.grok_tuner || null;
  S.readiness = data.live_readiness || null;
  S.markets = data.markets || {};
  if (!S.markets[S.coin]) {
    const first = Object.keys(S.markets)[0];
    if (first) S.coin = first;
  }
  S.market = S.markets[S.coin] || null;
  syncControls();
  renderAll();
}

async function refreshState() {
  if (S.refreshing) return;
  S.refreshing = true;
  try {
    const data = await api("/api/state", { signal: AbortSignal.timeout(20000) });
    S.lastStateAt = Date.now();
    S.lastStateError = "";
    applyState(data);
    if (data.stale || data.feed_health?.stalled) {
      renderFeed(data);
    } else {
      setFeed("live", "LIVE · PAPER");
    }
    S.lastError = "";
    renderHeartbeat();
  } catch (error) {
    S.lastStateError = error.message;
    if (error.payload) S.lastStateAt = Date.now();
    renderHeartbeat();
    renderFeed(error.payload || { error: error.message, stale: true });
    setFeed("offline", "FEED OFFLINE");
    if (S.lastError !== error.message) {
      S.lastError = error.message;
      showToast(error.message, "error");
    }
  } finally {
    S.refreshing = false;
  }
}

async function loadCandles() {
  const coin = S.coin;
  const interval = S.interval;
  const empty = $("#chartEmpty");
  empty.hidden = false;
  empty.textContent = "Loading public candles…";
  try {
    const hours = INTERVAL_HOURS[interval] || 24;
    const data = await api(
      `/api/candles?coin=${encodeURIComponent(coin)}&interval=${encodeURIComponent(interval)}&hours=${hours}`
    );
    if (coin !== S.coin || interval !== S.interval) return;
    S.candles = Array.isArray(data.candles) ? data.candles : [];
    chart.setData(S.candles);
    empty.hidden = S.candles.length > 0;
    if (!S.candles.length) empty.textContent = "No candles returned for this window.";
  } catch (error) {
    if (coin !== S.coin || interval !== S.interval) return;
    empty.hidden = false;
    empty.textContent = error.message;
  }
}

async function loadFocusCandles() {
  if (S.focusLoading) return;
  S.focusLoading = true;
  const coin = S.coin;
  try {
    const data = await api(
      `/api/candles?coin=${encodeURIComponent(coin)}&interval=1m&hours=1`,
      { signal: AbortSignal.timeout(20000) }
    );
    if (coin !== S.coin) return;
    S.focusCandles = Array.isArray(data.candles) ? data.candles : [];
    S.focusError = "";
  } catch (error) {
    if (coin !== S.coin) return;
    S.focusError = error.message;
  } finally {
    S.focusLoading = false;
    if (coin === S.coin) renderFocus();
  }
}

function fmtFocusTime(timestamp) {
  const date = new Date(timestamp);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toISOString().slice(11, 16);
}

function renderFocus() {
  const title = $("#focusTitle");
  const meta = $("#focusMeta");
  const empty = $("#focusEmpty");
  const canvas = $("#focusChart");
  if (!title || !meta || !empty || !canvas) return;
  title.textContent = `Last ${S.focusMinutes} minutes`;
  canvas.setAttribute(
    "aria-label",
    `Last ${S.focusMinutes} minutes of 1-minute ${S.coin} candles`
  );
  $$("#focusTabs [data-focus]").forEach((button) => {
    const active = Number(button.dataset.focus) === S.focusMinutes;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", active ? "true" : "false");
  });
  const data = S.focusCandles.slice(-S.focusMinutes);
  if (!data.length) {
    empty.hidden = false;
    empty.textContent = S.focusError || "waiting for 1m candles…";
    meta.textContent = S.focusError || "waiting for 1m candles…";
    if (focusChart) focusChart.setData([], S.focusMinutes);
    return;
  }
  empty.hidden = true;
  const first = data[0];
  const last = data[data.length - 1];
  const high = Math.max(...data.map((c) => c.high));
  const low = Math.min(...data.map((c) => c.low));
  const range = `${fmtFocusTime(first.t)}–${fmtFocusTime(last.t)} UTC`;
  meta.textContent = `${S.coin} · 1m · ${data.length} bars · ${range} · H ${fmtPrice(high)} · L ${fmtPrice(low)} · last ${fmtPrice(last.close)}${S.focusError ? ` · ${S.focusError}` : ""}`;
  if (focusChart) focusChart.setData(S.focusCandles, S.focusMinutes);
}

// -- rendering -------------------------------------------------------------

function renderAll() {
  renderTicker();
  renderChartMeta();
  renderAccount();
  renderPositions();
  renderOrders();
  renderFills();
  renderJournal();
  renderTicket();
  renderPulse();
  renderAuto();
  renderForward();
  notifyScoutCrosses();
  renderScout();
  renderGrok();
  renderReadiness();
  renderFeed();
  renderMobileBar();
}

function renderTicker() {
  for (const coin of COINS) {
    const item = $(`[data-tick="${coin}"]`);
    if (!item) continue;
    const market = S.markets[coin];
    item.querySelector(".tick-price").textContent = market ? `$${fmtPrice(market.mid)}` : "—";
    const change = item.querySelector(".tick-change");
    change.textContent = market ? fmtPct(market.change_24h) : "—";
    change.className = `tick-change ${market ? pnlClass(market.change_24h) : "flat"}`;
  }
}

function renderChartMeta() {
  const market = S.market;
  $("#chartCoin").textContent = S.coin;
  $("#chartIcon").textContent = S.coin[0];
  $("#chartSub").textContent = `${COIN_NAMES[S.coin] || S.coin} perpetual · paper`;
  if (!market) {
    $("#chartPrice").textContent = "—";
    $("#chartChange").textContent = "—";
    $("#chartStats").innerHTML = "";
    return;
  }
  $("#chartPrice").textContent = `$${fmtPrice(market.mid)}`;
  const change = $("#chartChange");
  change.textContent = `${fmtPct(market.change_24h)} today`;
  change.className = `chart-change ${pnlClass(market.change_24h)}`;
  $("#chartStats").innerHTML = [
    ["24h volume", fmtCompact(market.volume_24h)],
    ["Open interest", fmtCompact(market.open_interest_usd)],
    ["Funding / h", `${(market.funding_hourly * 100).toFixed(4)}%`],
    ["Spread", market.spread_bps == null ? "—" : `${market.spread_bps.toFixed(2)} bps`],
  ]
    .map(
      ([label, value]) => `
        <div class="chart-stat"><span>${label}</span><strong>${value}</strong></div>`
    )
    .join("");
}

function renderAccount() {
  const account = S.account;
  if (!account) return;
  $("#equity").textContent = fmtUsd(account.equity);
  const returnEl = $("#equityReturn");
  returnEl.textContent = fmtPct(account.return_pct);
  returnEl.className = pnlClass(account.return_pct);
  $("#available").textContent = fmtUsd(account.buying_power);
  $("#availableSub").textContent = `${fmtUsd(account.margin_used)} margin · ${fmtUsd(account.reserved_notional || 0)} reserved`;
  $("#unrealized").textContent = fmtSigned(account.unrealized_pnl);
  $("#unrealized").className = `stat-value ${pnlClass(account.unrealized_pnl)}`;
  $("#unrealizedSub").textContent = `${account.positions_open} open position${account.positions_open === 1 ? "" : "s"}`;
  $("#realized").textContent = fmtSigned(account.realized_pnl);
  $("#realized").className = `stat-value ${pnlClass(account.realized_pnl)}`;
  $("#realizedSub").textContent =
    account.closed_fills > 0
      ? `${account.closed_fills} closed · ${account.win_rate == null ? "—" : account.win_rate.toFixed(0) + "% win"}`
      : "No closed trades";

  const values = S.curve.map((point) => Number(point.v)).filter(Number.isFinite);
  if (values.length === 0) values.push(account.starting_equity || 100, account.equity);
  if (values.length === 1) values.push(values[0]);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const spread = max - min || Math.max(1, Math.abs(max) * 0.002);
  const path = values
    .map((value, index) => {
      const x = (index / (values.length - 1)) * 140;
      const y = 32 - ((value - min) / spread) * 26;
      return `${index === 0 ? "M" : "L"}${x.toFixed(1)} ${y.toFixed(1)}`;
    })
    .join(" ");
  $("#sparkPath").setAttribute("d", path);
  $("#sparkPath").setAttribute("stroke", account.equity >= (account.starting_equity || 100) ? "#4ade80" : "#fb7185");
}

function renderPositions() {
  const count = S.positions.length;
  $("#positionCount").textContent = String(count);
  $("#positionsTableWrap").hidden = count === 0;
  $("#positionsEmpty").hidden = count > 0;
  $("#positionsBody").innerHTML = S.positions
    .map((position) => {
      const cls = pnlClass(position.unrealized_pnl);
      const protection = [
        position.stop_loss == null ? null : `SL $${fmtPrice(position.stop_loss)}`,
        position.take_profit == null ? null : `TP $${fmtPrice(position.take_profit)}`,
      ].filter(Boolean);
      return `
        <tr>
          <td>
            <div class="coin-cell">
              <span class="mkt-glyph">${position.coin[0]}</span>
              <div><strong>${position.coin}</strong><small>${position.leverage.toFixed(0)}x</small></div>
            </div>
          </td>
          <td><span class="side-pill ${position.side}">${position.side.toUpperCase()}</span></td>
          <td class="num">${fmtQty(position.size)}</td>
          <td class="num">$${fmtPrice(position.entry)}</td>
          <td class="num">$${fmtPrice(position.mark)}</td>
          <td class="num pnl ${cls}">${fmtSigned(position.unrealized_pnl)}</td>
          <td class="num pnl ${cls}">${fmtPct(position.roe_pct, 1)}</td>
          <td class="muted-cell">${protection.length ? protection.join(" · ") : "—"}</td>
          <td><button class="close-row" type="button" data-close="${position.coin}">Close</button></td>
        </tr>`;
    })
    .join("");
}

function renderOrders() {
  const count = S.orders.length;
  $("#orderCount").textContent = String(count);
  $("#ordersTableWrap").hidden = count === 0;
  $("#ordersEmpty").hidden = count > 0;
  const mid = Number(S.market?.mid || 0);
  $("#ordersBody").innerHTML = S.orders
    .map((order) => {
      const distance = mid > 0 ? (Number(order.limit_price) / mid - 1) * 100 : null;
      return `
        <tr>
          <td class="muted-cell">${fmtFillTime(order.created_at)}</td>
          <td><div class="coin-cell"><span class="mkt-glyph">${order.coin[0]}</span><strong>${order.coin}</strong></div></td>
          <td><span class="side-pill ${order.side}">${order.side.toUpperCase()}</span></td>
          <td class="num">${fmtQty(order.qty)}</td>
          <td class="num">$${fmtPrice(order.limit_price)}</td>
          <td class="num">${fmtUsd(order.notional)}</td>
          <td class="num ${distance == null ? "muted-cell" : pnlClass(distance)}">${distance == null ? "—" : fmtPct(distance)}</td>
          <td><button class="close-row" type="button" data-cancel-order="${order.id}">Cancel</button></td>
        </tr>`;
    })
    .join("");
}

function renderJournal() {
  const count = S.journal.length;
  $("#journalTableWrap").hidden = count === 0;
  $("#journalEmpty").hidden = count > 0;
  $("#journalBody").innerHTML = S.journal
    .map((row) => `
      <tr>
        <td class="muted-cell">${row.date}</td>
        <td class="num">${row.fills}</td>
        <td class="num">${fmtUsd(row.volume_usd)}</td>
        <td class="num pnl ${pnlClass(row.realized_pnl)}">${fmtSigned(row.realized_pnl)}</td>
        <td class="num muted-cell">${fmtUsd(row.fees)}</td>
        <td class="num pnl ${pnlClass(row.net_pnl)}">${fmtSigned(row.net_pnl)}</td>
        <td class="num muted-cell">${row.win_rate == null ? "—" : row.win_rate.toFixed(0) + "%"}</td>
      </tr>`)
    .join("");
}

function renderMobileBar() {
  const market = S.market;
  $("#mobilePrice").textContent = market ? `$${fmtPrice(market.mid)}` : "—";
  $("#mobileCoin").textContent = `${S.coin}-PERP · paper`;
}

function renderFills() {
  const count = S.fills.length;
  $("#fillCount").textContent = String(count);
  $("#fillsTableWrap").hidden = count === 0;
  $("#fillsEmpty").hidden = count > 0;
  $("#fillsBody").innerHTML = S.fills
    .map((fill) => `
      <tr>
        <td class="muted-cell">${fmtFillTime(fill.ts)}</td>
        <td><div class="coin-cell"><span class="mkt-glyph">${fill.coin[0]}</span><strong>${fill.coin}</strong></div></td>
        <td><span class="side-pill ${fill.side}">${fill.side.toUpperCase()}</span></td>
        <td class="num">${fmtQty(fill.size)}</td>
        <td class="num">$${fmtPrice(fill.price)}</td>
        <td class="num">${fmtUsd(fill.notional)}</td>
        <td class="num muted-cell">${fmtUsd(fill.fee)}</td>
        <td class="num pnl ${pnlClass(fill.realized_pnl)}">${
          Math.abs(Number(fill.realized_pnl)) < 0.005 ? "—" : fmtSigned(fill.realized_pnl)
        }</td>
      </tr>`)
    .join("");
}

function renderTicket() {
  const market = S.market;
  const buy = S.side === "long";
  $("#limitPriceWrap").hidden = S.orderType !== "limit";
  if (S.orderType === "limit" && S.limitAuto && !$("#limitPrice").value && market) {
    $("#limitPrice").value = String(market.mid);
  }
  $("#submitLabel").textContent = `${buy ? "Buy" : "Sell"} ${S.coin}`;
  $("#submitMeta").textContent = `${S.orderType} · ${S.leverage}x · paper`;
  $("#submitBtn").classList.toggle("short", !buy);
  $("#submitBtn").disabled = !market || S.submitting;
  updateTicketSummary();
}

function parseNumber(value) {
  return Number(String(value ?? "").replace(/,/g, "").trim());
}

function updateTicketSummary() {
  const notional = parseNumber($("#notional").value);
  const market = S.market;
  const account = S.account;
  const limit = parseNumber($("#limitPrice").value);
  const price = S.orderType === "limit" ? limit : Number(market?.mid || 0);
  const valid = Number.isFinite(notional) && notional >= 10;
  const validPrice = Number.isFinite(price) && price > 0;
  const fee = valid ? notional * FEE_RATE : 0;
  const margin = valid ? notional / S.leverage : 0;
  const available = Number(account?.buying_power || 0);

  $("#estQty").textContent = valid && validPrice ? `${fmtQty(notional / price)} ${S.coin}` : "—";
  $("#estFee").textContent = valid ? fmtUsd(fee) : "—";
  $("#estMargin").textContent = valid ? fmtUsd(margin) : "—";
  $("#availableTicket").textContent = account ? fmtUsd(available, 0) : "—";
  $("#estMargin").classList.toggle("warn", valid && notional > available + 0.01);
  $("#submitBtn").disabled = !market || S.submitting || !valid || !validPrice;
}

function fmtAutoAction(action) {
  if (!action) return "—";
  const side = action.side === "long" ? "LONG" : "SHORT";
  return `${side} ${action.coin} · ${fmtUsd(action.notional, 0)} @ ${fmtPrice(action.price)}`;
}

function renderAuto() {
  const auto = S.auto;
  const running = Boolean(auto?.enabled);
  const toggle = $("#autoToggle");
  toggle.classList.toggle("active", running);
  toggle.setAttribute("aria-checked", String(running));
  toggle.disabled = S.autoBusy;
  const mode = auto?.coin || "EVERY";
  const strategy = auto?.strategy || "ema";
  const sizing = auto?.sizing || "normal";
  const coinSelect = $("#autoCoin");
  const strategySelect = $("#autoStrategy");
  const sizingSelect = $("#autoSizing");
  const intervalSelect = $("#autoInterval");
  const drawdownInput = $("#autoDrawdown");
  if (document.activeElement !== coinSelect) coinSelect.value = mode;
  if (document.activeElement !== strategySelect) strategySelect.value = strategy;
  if (document.activeElement !== sizingSelect) sizingSelect.value = sizing;
  if (document.activeElement !== intervalSelect) intervalSelect.value = auto?.interval || "1m";
  if (document.activeElement !== drawdownInput) {
    drawdownInput.value = String(auto?.max_drawdown_pct ?? 10);
  }
  const strategyLabel =
    strategy === "auto"
      ? `Agent${auto?.strategy_pick ? ` · ${AUTO_STRATEGY_NAMES[auto.strategy_pick] || auto.strategy_pick}` : ""}`
      : AUTO_STRATEGY_NAMES[strategy] || strategy;
  $("#autoMeta").textContent = `${strategyLabel} · ${AUTO_UNIVERSE_NAMES[mode] || mode} · ${auto?.interval || "1m"}`;
  $("#autoStatusRow").classList.toggle("running", running);
  $("#autoStatus").textContent = running ? "RUNNING" : "PAUSED";
  const guard = Number(auto?.max_drawdown_pct ?? 10);
  const sizingShort = sizing === "aggressive" ? "Aggressive" : "Normal";
  $("#autoPair").textContent = auto
    ? `${AUTO_UNIVERSE_NAMES[mode] || mode} · ${auto.interval} · ${sizingShort} · ${guard > 0 ? guard + "% DD" : "no DD"}`
    : "All universes · 15m · 10% DD";
  $("#killSwitch").disabled = S.autoBusy;
  $("#autoAction").textContent = fmtAutoAction(auto?.last_action);
  $("#autoSignal").textContent = auto?.last_signal ? auto.last_signal.toUpperCase() : "—";
  const error = auto?.last_error;
  $("#autoError").hidden = !error;
  $("#autoError").textContent = error || "";
  const pause = auto?.paused_reason;
  $("#autoPause").hidden = !pause;
  $("#autoPause").textContent = pause ? `${pause}. Re-enable Auto desk to start a fresh run.` : "";
  renderCandidates(auto);
  renderAgentPick(auto);
}

function renderAgentPick(auto) {
  const box = $("#autoPick");
  if (!auto || auto.strategy !== "auto") {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const pick = auto.strategy_pick;
  $("#autoPickValue").textContent = pick
    ? AUTO_STRATEGY_NAMES[pick] || pick
    : "scoring…";
  const scores = auto.strategy_scores || {};
  const parts = [];
  for (const key of ["ema", "breakout"]) {
    const raw = scores[key];
    const value = Number(raw);
    if (raw !== null && raw !== undefined && Number.isFinite(value)) {
      parts.push(`${AUTO_STRATEGY_NAMES[key]} ${value >= 0 ? "+" : ""}${value.toFixed(0)} bps`);
    }
  }
  const reason = auto.strategy_reason || "Scores EMA vs breakout on recent candles every four hours and stands aside when neither is positive.";
  $("#autoPickReason").textContent = `${reason}${parts.length ? ` · ${parts.join(" / ")}` : ""}`;
}

function renderForward() {
  const review = S.forward;
  const summary = review?.summary || {};
  const baseline = review?.baseline || {};
  const min = Number(review?.min_trades || 20);
  const trades = Number(summary.trades || 0);
  $("#forwardTrades").textContent = `${trades} / ${min}`;
  $("#forwardWin").textContent =
    summary.win_rate === null || summary.win_rate === undefined
      ? "—"
      : `${Number(summary.win_rate).toFixed(0)}%`;
  const net = Number(summary.net || 0);
  const expected = Number(baseline.expected_at_sample || 0);
  const delta = Number(review?.delta || 0);
  $("#forwardNet").textContent = fmtSigned(net);
  $("#forwardBase").textContent = fmtSigned(expected);
  const deltaEl = $("#forwardDelta");
  deltaEl.textContent = fmtSigned(delta);
  deltaEl.className = delta > 0 ? "pos" : delta < 0 ? "neg" : "";
  const verdictEl = $("#forwardVerdict");
  if (review?.verdict === "insufficient_sample") {
    verdictEl.textContent = trades ? `need ${Math.max(0, min - trades)} more` : "no sample";
    verdictEl.className = "forward-verdict pending";
  } else if (review?.verdict === "ahead") {
    verdictEl.textContent = "ahead of baseline";
    verdictEl.className = "forward-verdict pos";
  } else {
    verdictEl.textContent = "behind baseline";
    verdictEl.className = "forward-verdict neg";
  }
  const note = $("#forwardNote");
  if (!trades) {
    note.textContent =
      "No closed tagged NEW-rule trades yet. Entries placed after tagging carry meta.profile=\"new\"; the first round trip will appear here.";
  } else {
    const avg = Number(summary.avg_net || 0);
    const strategies = summary.strategies || {};
    const mix = Object.entries(strategies)
      .map(([name, count]) => `${count} ${name}`)
      .join(" / ");
    note.textContent = `${summary.wins || 0} wins / ${summary.losses || 0} losses · ${fmtSigned(
      avg
    )}/trade${mix ? ` · ${mix}` : ""} · late-window baseline ${fmtSigned(
      expected
    )} at this sample.`;
  }
  const allEl = $("#forwardAll");
  if (allEl) {
    const wide = review?.breakdown || {};
    const overall = wide.overall || {};
    const allTrades = Number(overall.trades || 0);
    if (!allTrades) {
      allEl.textContent = "All closed trades: none yet.";
    } else {
      const fmtGroup = (groups, limit) =>
        Object.entries(groups || {})
          .sort((a, b) => Number(b[1].trades || 0) - Number(a[1].trades || 0))
          .slice(0, limit)
          .map(([name, row]) => `${name} ${row.trades} · ${fmtSigned(Number(row.net || 0))}`)
          .join(" · ");
      const byProfile = fmtGroup(wide.by_profile, 5);
      const byCoin = fmtGroup(wide.by_coin, 5);
      allEl.textContent =
        `All closed trades: ${allTrades} · net ${fmtSigned(Number(overall.net || 0))}` +
        (byProfile ? ` | profile: ${byProfile}` : "") +
        (byCoin ? ` | coins: ${byCoin}` : "");
    }
  }
}

function notifyScoutCrosses() {
  const scout = S.scout;
  const findings = Array.isArray(scout?.findings) ? scout.findings : [];
  const current = {};
  let fresh = [];
  for (const finding of findings) {
    const cross = finding.fresh_cross;
    if (!cross || !finding.coin) continue;
    const coin = String(finding.coin).toUpperCase();
    const key = `${coin}:${cross.interval}:${cross.direction}`;
    current[key] = true;
    if (!(key in S.seenScoutCrosses)) fresh.push({ coin, cross });
  }
  // Drop crosses that have disappeared so a later re-cross alerts again.
  S.seenScoutCrosses = current;
  if (!S.scoutCrossesPrimed) {
    S.scoutCrossesPrimed = true;
    return;
  }
  if (!fresh.length || !S.notifyEnabled || !("Notification" in window)) return;
  const label = fresh
    .map(({ coin, cross }) => `${coin} ${cross.direction} ${cross.interval}`)
    .slice(0, 3)
    .join(", ");
  const more = fresh.length > 3 ? ` +${fresh.length - 3} more` : "";
  sendNotification("Scout fresh cross", `${label}${more} — advisory only, no trade placed.`);
}



function renderReadiness() {
  const list = $("#readinessList"); if (!list) return;
  const r = S.readiness || {};
  const meta = $("#readinessMeta");
  const summary = $("#readinessSummary");
  const gates = Array.isArray(r.gates) ? r.gates : [];
  const pass = Number(r.passed || 0), total = Number(r.total || gates.length || 0);
  if (meta) meta.textContent = total ? `${pass}/${total} gates · ${r.live_ready_paper_gates ? "PAPER READY" : "NOT READY"} · live exec ${r.live_execution_enabled ? "ON" : "OFF"}` : "unavailable";
  if (summary) {
    const m = r.metrics || {};
    summary.textContent = `Net ${Number(m.net_after_fees||0).toFixed(2)} after fees · ${m.closed_trades||0} closes · PF ${m.profit_factor ?? "—"} · DD ${Number(m.max_drawdown_pct||0).toFixed(2)}% · expectancy ${m.expectancy_per_trade ?? "—"}. ${r.disclaimer || ""}`;
  }
  const items = [];
  gates.filter(g=>!g.ok).slice(0,6).forEach(g => items.push(`<div class="scout-row"><div><div><span class="scout-coin">FAIL</span><span class="scout-reason">${String(g.name)}</span></div><div class="scout-cross short">${String(g.value)} (target ${String(g.target)})</div></div><div class="scout-meta"><span>${String(g.detail||"").slice(0,140)}</span></div></div>`));
  (r.next_actions||[]).slice(0,3).forEach(a => items.push(`<div class="scout-row"><div><div><span class="scout-coin">NEXT</span><span class="scout-reason">auto</span></div><div class="scout-cross long">${String(a).slice(0,180)}</div></div></div>`));
  list.innerHTML = items.join("") || `<div class="scout-empty">Readiness data unavailable.</div>`;
}
function renderGrok() {
  const list = $("#grokList");
  if (!list) return;
  const g = S.grok || {};
  const meta = $("#grokMeta");
  const summary = $("#grokSummary");
  const note = $("#grokNote");
  const checkedAt = g.checked_at;
  const checkedMs = checkedAt ? Date.parse(checkedAt) : NaN;
  const ageSeconds = checkedAt && Number.isFinite(checkedMs) ? Math.max(0, (Date.now() - checkedMs) / 1000) : null;
  if (meta) {
    const ov = g.overseer || {};
    const next = ov.next_run_at ? ` · next ${new Date(ov.next_run_at).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"})}` : "";
    if (!checkedAt) meta.textContent = g.configured ? "configured · not run" : "XAI_API_KEY not configured";
    else meta.textContent = `${ageSeconds === null ? "checked" : fmtAgo(ageSeconds)} · ${g.model || "grok"} · ${g.confidence || "?"} confidence${next}`;
    meta.classList.toggle("stale", ageSeconds !== null && ageSeconds > 1800);
  }
  if (summary) {
    summary.textContent = g.summary || (g.configured ? "Ask Grok for bounded tuning advice. It reads desk state and never applies changes." : "Set XAI_API_KEY in the desk environment (or muskbot/.secrets.local) then ask Grok.");
  }
  if (note) {
    const aa = g.auto_apply;
    const aaTxt = aa && aa.applied && Object.keys(aa.applied).length ? ` Auto-applied de-risk: ${Object.entries(aa.applied).map(([k,v])=>`${k}=${v}`).join(", ")}.` : "";
    const nc = g.next_check ? ` Next check: ${g.next_check}` : "";
    note.textContent = (g.last_error ? `Last error: ${g.last_error}` : "Overseer runs in background; Apply buttons need your click.") + aaTxt + nc;
    note.classList.toggle("warn", Boolean(g.last_error));
  }
  const recs = Array.isArray(g.recommendations) ? g.recommendations : [];
  if (!recs.length) {
    list.innerHTML = g.watchouts && g.watchouts.length ? `<div class="scout-empty">${(g.watchouts[0] || "").slice(0,140)}</div>` : `<div class="scout-empty">No Grok recommendations yet.</div>`;
    return;
  }
  const applyable = (r) => {
    if (!r || r.setting === "none" || r.suggested == null) return null;
    const v = String(r.suggested).trim();
    if (r.setting === "sizing" && v === "conservative") return { setting: "sizing", value: "normal", note: "→ normal (conservative≈normal)" };
    if (r.setting === "sizing" && ["normal","aggressive"].includes(v)) return { setting: "sizing", value: v, note: `→ ${v}` };
    if (r.setting === "interval" && ["1m","5m","15m"].includes(v)) return { setting: "interval", value: v, note: `→ ${v}` };
    if (r.setting === "strategy" && ["ema","breakout","auto"].includes(v)) return { setting: "strategy", value: v, note: `→ ${v}` };
    return null;
  };
  list.innerHTML = recs.slice(0, 5).map((r, idx) => {
    const setting = String(r.setting || "none");
    const sug = r.suggested == null ? "no change" : String(r.suggested);
    const cur = r.current == null ? "" : ` (now ${String(r.current)})`;
    const pri = String(r.priority || "low");
    const app = applyable(r);
    const btn = app ? `<button class="action action-buy grok-apply-btn" type="button" data-grok-apply="${app.setting}" data-grok-value="${app.value}">Apply ${app.note}</button>` : "";
    return `
      <div class="scout-row">
        <div>
          <div><span class="scout-coin">${setting}</span><span class="scout-reason">${pri}</span></div>
          <div class="scout-cross ${pri === "high" ? "short" : "long"}">→ ${sug}${cur}</div>
          ${btn}
        </div>
        <div class="scout-meta"><span>${String(r.reason || "").slice(0,160)}</span></div>
      </div>`;
  }).join("");
  list.querySelectorAll("[data-grok-apply]").forEach((b) => b.addEventListener("click", async () => {
    const setting = b.getAttribute("data-grok-apply");
    const value = b.getAttribute("data-grok-value");
    if (!window.confirm(`Apply Grok suggestion ${setting}=${value} to the paper desk? This changes live paper settings.`)) return;
    b.disabled = true; b.textContent = "Applying…";
    try {
      const payload = { confirm: "apply", settings: { [setting]: value } };
      const data = await api("/api/grok-apply", { method: "POST", body: JSON.stringify(payload), signal: AbortSignal.timeout(30000) });
      if (data?.ok) { showToast(`Applied ${setting}=${value}`); if (data.state) applyState(data.state); }
      else showToast(data?.error || "Apply failed", "error");
    } catch (err) { showToast(err.message || "Apply failed", "error"); }
    finally { b.disabled = false; b.textContent = `Apply ${setting}=${value}`; }
  }));
}

async function askGrokTune() {
  const btn = $("#grokTuneBtn");
  if (btn) { btn.disabled = true; btn.textContent = "Asking Grok…"; }
  try {
    const data = await api("/api/grok-tune", { method: "POST", body: "{}" , signal: AbortSignal.timeout(120000) });
    if (data && data.grok_tuner) S.grok = data.grok_tuner;
    if (!data?.ok) showToast(data?.grok_tuner?.last_error || data?.error || "Grok tune failed", "error");
    renderGrok();
  } catch (err) {
    showToast(err.message || "Grok tune failed", "error");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Ask Grok"; }
  }
}

function renderScout() {
  const list = $("#scoutList");
  if (!list) return;
  const scout = S.scout;
  const meta = $("#scoutMeta");
  const note = $("#scoutNote");
  const checkedAt = scout?.checked_at;
  const checkedMs = checkedAt ? Date.parse(checkedAt) : NaN;
  const ageSeconds =
    checkedAt && Number.isFinite(checkedMs) ? Math.max(0, (Date.now() - checkedMs) / 1000) : null;
  const universe = Number(scout?.universe_count || 0);
  meta.textContent = !checkedAt
    ? "waiting for first scan…"
    : `${ageSeconds === null ? "checked" : fmtAgo(ageSeconds)} · ${universe} coins scanned`;
  meta.classList.toggle("stale", ageSeconds !== null && ageSeconds > 180);
  if (scout?.last_error) {
    note.classList.add("warn");
    note.textContent = `Scout scan error: ${scout.last_error} — showing the last good scan${ageSeconds === null ? "" : ` (${fmtAgo(ageSeconds)})`}.`;
  } else {
    note.classList.remove("warn");
    const llm = scout?.llm;
    const llmNote = llm?.summary ? ` Local LLM (${llm.model || "qwen"}): ${llm.summary}` : (llm?.error ? ` Local LLM unavailable: ${llm.error}.` : "");
    note.textContent =
      "Advisory only — the scout never trades or changes auto settings. Held and recently-closed (cooling) coins are excluded." + llmNote;
  }
  const findings = Array.isArray(scout?.findings) ? scout.findings : [];
  const reasons = {
    top_mover_24h: "top mover",
    volume_leader: "volume leader",
    funding_extreme: "funding extreme",
  };
  const rows = findings
    .slice(0, 6)
    .map((finding) => {
      const coin = String(finding.coin || "").toUpperCase();
      const cross = finding.fresh_cross;
      const crossHtml = cross
        ? `<div class="scout-cross ${cross.direction === "short" ? "short" : "long"}">${cross.direction === "short" ? "▼" : "▲"} fresh ${cross.interval} ${cross.direction} · score ${Number(cross.score || 0).toFixed(2)}</div>`
        : "";
      const flags = Array.isArray(finding.flags)
        ? finding.flags.map((flag) => `<span class="scout-flag">${flag}</span>`).join("")
        : "";
      return `
        <div class="scout-row">
          <div>
            <div>
              <span class="scout-coin">${coin}</span><span class="scout-reason">${reasons[finding.reason] || finding.reason || "signal"}</span>${flags}
            </div>
            ${crossHtml}
          </div>
          <div class="scout-meta">
            <span class="${pnlClass(finding.change_24h_pct)}">${fmtPct(finding.change_24h_pct, 1)}</span>
            <span>${fmtCompact(finding.volume_24h)} vol</span>
          </div>
        </div>`;
    })
    .join("");
  const fresh = Array.isArray(scout?.new_listings) ? scout.new_listings : [];
  const freshNote = fresh.length
    ? `<div class="scout-new">NEW ${fresh.length}: ${fresh
        .map((coin) => String(coin).toUpperCase())
        .join(", ")} since last scan</div>`
    : "";
  list.innerHTML = rows
    ? rows + freshNote
    : `<div class="scout-empty">${scout?.last_error ? "No findings — the last scan errored (see note below)." : "No qualifying movers this scan."}</div>${freshNote}`;
}

function renderCandidates(auto) {
  const box = $("#autoCandidates");
  if (!auto || !["NEW", "EVERY"].includes(auto.coin)) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const listings = auto.new_listings || null;
  const coins = Array.isArray(listings?.coins) ? listings.coins : [];
  const pending = Number(listings?.pending || 0);
  $("#autoCandidateMeta").textContent = listings
    ? `${coins.length} in window${pending ? ` · ${pending} scanning` : ""}`
    : "waiting for first scan";
  if (!coins.length) {
    $("#autoCandidateList").innerHTML = `<div class="candidate-empty">${
      pending
        ? `Scanning ${pending} market${pending === 1 ? "" : "s"} for listing dates…`
        : "No perps listed in the last 60 days meet the volume filter."
    }</div>`;
    return;
  }
  $("#autoCandidateList").innerHTML = coins
    .map(
      (row) => `<div class="candidate-row"><strong>${row.coin}</strong><span>${Number(
        row.age_days
      ).toFixed(1)}d old</span></div>`
    )
    .join("");
}

function autoSaveFailed(error) {
  const fresh = error.payload?.auto;
  if (fresh) {
    // The settings on this page are older than the server's copy. Drop focus
    // so renderAuto repaints every control, not just the unfocused ones.
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    S.auto = fresh;
    renderAuto();
  }
  showToast(error.message, "error");
}

async function toggleAuto() {
  if (S.autoBusy) return;
  const enabled = !S.auto?.enabled;
  S.autoBusy = true;
  renderAuto();
  try {
    const data = await api("/api/auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled,
        coin: $("#autoCoin").value || "EVERY",
        strategy: $("#autoStrategy").value || "ema",
        sizing: $("#autoSizing").value || "normal",
        interval: $("#autoInterval").value || "1m",
        max_drawdown_pct: parseNumber($("#autoDrawdown").value),
        revision: S.auto?.revision ?? 0,
      }),
    });
    S.auto = data.auto || S.auto;
    if (data.state) applyState(data.state);
    showToast(
      enabled
        ? `Auto desk running on ${AUTO_UNIVERSE_NAMES[S.auto?.coin] || S.auto?.coin} · risk-capped paper size (max 3x).`
        : "Auto desk paused. Existing positions stay open.",
      "success"
    );
    refreshState();
  } catch (error) {
    autoSaveFailed(error);
  } finally {
    S.autoBusy = false;
    renderAuto();
  }
}

async function autoSettingsChanged() {
  if (S.autoBusy) return;
  const coin = $("#autoCoin").value || "EVERY";
  const strategy = $("#autoStrategy").value || "ema";
  const sizing = $("#autoSizing").value || "normal";
  const interval = $("#autoInterval").value || "1m";
  const maxDrawdown = parseNumber($("#autoDrawdown").value);
  const enabled = Boolean(S.auto?.enabled);
  S.autoBusy = true;
  try {
    const data = await api("/api/auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled,
        coin,
        strategy,
        sizing,
        interval,
        max_drawdown_pct: maxDrawdown,
        revision: S.auto?.revision ?? 0,
      }),
    });
    S.auto = data.auto || S.auto;
    if (data.state) applyState(data.state);
    showToast(
      enabled
        ? `Auto desk now scanning ${AUTO_UNIVERSE_NAMES[coin] || coin} with ${AUTO_STRATEGY_NAMES[strategy] || strategy}.`
        : "Saved. Toggle Auto desk to run this setup.",
      "success"
    );
    refreshState();
  } catch (error) {
    autoSaveFailed(error);
  } finally {
    S.autoBusy = false;
    renderAuto();
  }
}

async function killSwitch() {
  if (S.autoBusy) return;
  const confirmed = window.confirm(
    "Kill switch: pause the auto desk, cancel working limits and flatten every paper position?"
  );
  if (!confirmed) return;
  S.autoBusy = true;
  renderAuto();
  try {
    const data = await api("/api/kill", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: "kill" }),
    });
    if (data.state) applyState(data.state);
    const closed = Array.isArray(data.closed) ? data.closed.length : 0;
    const cancelled = Array.isArray(data.cancelled_orders) ? data.cancelled_orders.length : 0;
    const failures = Array.isArray(data.errors) ? data.errors.length : 0;
    showToast(
      failures
        ? `Auto paused. ${closed} flattened, ${failures} could not close.`
        : `Auto paused. ${closed} position${closed === 1 ? "" : "s"} flattened, ${cancelled} order${cancelled === 1 ? "" : "s"} cancelled.`,
      failures ? "error" : "success"
    );
    refreshState();
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    S.autoBusy = false;
    renderAuto();
  }
}

function renderPulse() {
  $("#pulseCoin").textContent = `${S.coin}-PERP`;
  const market = S.market;
  if (!market) {
    $("#pulseList").innerHTML = '<div class="pulse-row"><span>Waiting for public data</span><strong>—</strong></div>';
    return;
  }
  const fundingClass = pnlClass(market.funding_hourly);
  $("#pulseList").innerHTML = [
    ["Mark price", `$${fmtPrice(market.mark)}`],
    ["Oracle price", `$${fmtPrice(market.oracle)}`],
    ["24h change", fmtPct(market.change_24h)],
    ["Funding / hour", `<span class="${fundingClass}">${(market.funding_hourly * 100).toFixed(4)}%</span>`],
    ["Funding / year", `<span class="${fundingClass}">${fmtPct(market.funding_annualized, 1)}</span>`],
    ["Open interest", `${fmtCompact(market.open_interest_usd)} · ${fmtQty(market.open_interest)} ${S.coin}`],
    ["24h volume", fmtCompact(market.volume_24h)],
    ["Book spread", market.spread_bps == null ? "—" : `${market.spread_bps.toFixed(2)} bps`],
  ]
    .map(([label, value]) => `<div class="pulse-row"><span>${label}</span><strong>${value}</strong></div>`)
    .join("");
}

// -- actions ---------------------------------------------------------------

async function submitOrder(event) {
  event.preventDefault();
  if (S.submitting) return;
  const notional = parseNumber($("#notional").value);
  if (!Number.isFinite(notional) || notional < 10) {
    showToast("Enter at least $10 of paper size.", "error");
    return;
  }
  const body = {
    coin: S.coin,
    side: S.side === "long" ? "buy" : "sell",
    notional,
    leverage: S.leverage,
    order_type: S.orderType,
  };
  if (S.orderType === "limit") {
    const limit = parseNumber($("#limitPrice").value);
    if (!Number.isFinite(limit) || limit <= 0) {
      showToast("Enter a valid limit price.", "error");
      return;
    }
    body.limit_price = limit;
  }
  const stop = parseNumber($("#stopLoss").value);
  const take = parseNumber($("#takeProfit").value);
  if ($("#stopLoss").value.trim() && Number.isFinite(stop) && stop > 0) body.stop_loss = stop;
  if ($("#takeProfit").value.trim() && Number.isFinite(take) && take > 0) body.take_profit = take;

  S.submitting = true;
  $("#submitBtn").disabled = true;
  $("#submitLabel").textContent = "Filling…";
  try {
    const data = await api("/api/order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (data.state) applyState(data.state);
    const fill = data.fill;
    if (fill) {
      showToast(
        `Paper fill · ${fmtQty(fill.size)} ${fill.coin} @ $${fmtPrice(fill.price)} · fee ${fmtUsd(fill.fee)}`,
        "success"
      );
      loadCandles();
    } else {
      const order = data.order;
      showToast(
        `Limit working · ${order.side.toUpperCase()} ${fmtQty(order.qty)} ${order.coin} @ $${fmtPrice(order.limit_price)}`,
        "success"
      );
    }
    if (window.innerWidth <= 760) closeTicketSheet();
    $("#stopLoss").value = "";
    $("#takeProfit").value = "";
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    S.submitting = false;
    $("#submitBtn").disabled = false;
    renderTicket();
  }
}

async function closePosition(coin, button) {
  if (!coin) return;
  button.disabled = true;
  button.textContent = "…";
  try {
    const data = await api("/api/close", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ coin }),
    });
    if (data.state) applyState(data.state);
    const fill = data.fill;
    showToast(
      `Closed ${coin} · ${fmtQty(fill.size)} @ $${fmtPrice(fill.price)} · ${fmtSigned(fill.realized_pnl)}`,
      "success"
    );
    loadCandles();
  } catch (error) {
    showToast(error.message, "error");
    button.disabled = false;
    button.textContent = "Close";
  }
}

async function cancelOrder(orderId, button) {
  const order = S.orders.find((row) => row.id === orderId);
  button.disabled = true;
  button.textContent = "…";
  try {
    const data = await api("/api/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ order_id: orderId }),
    });
    if (data.state) applyState(data.state);
    showToast(`Cancelled ${order ? order.coin + " " : ""}limit order.`, "success");
  } catch (error) {
    showToast(error.message, "error");
    button.disabled = false;
    button.textContent = "Cancel";
  }
}

function setOrderType(type) {
  if (type !== "market" && type !== "limit") return;
  S.orderType = type;
  if (type === "limit" && !(parseNumber($("#limitPrice").value) > 0)) {
    $("#limitPrice").value = S.market ? String(S.market.mid) : "";
    S.limitAuto = true;
  }
  syncControls();
  renderTicket();
}

function chooseSide(side) {
  S.side = side;
  if (window.innerWidth <= 760) {
    openTicketSheet();
  } else {
    syncControls();
    renderTicket();
  }
}

function openTicketSheet(side) {
  if (side) S.side = side;
  syncControls();
  renderTicket();
  $("#ticketPanel").classList.add("sheet-open");
  $("#ticketBackdrop").hidden = false;
  document.body.classList.add("sheet-open");
}

function closeTicketSheet() {
  $("#ticketPanel").classList.remove("sheet-open");
  $("#ticketBackdrop").hidden = true;
  document.body.classList.remove("sheet-open");
}

function openShortcuts() {
  $("#shortcutsModal").hidden = false;
}

function closeShortcuts() {
  $("#shortcutsModal").hidden = true;
}

function cycleCoin(delta) {
  const index = COINS.indexOf(S.coin);
  S.coin = COINS[(index + delta + COINS.length) % COINS.length];
  S.market = S.markets[S.coin] || null;
  if (S.orderType === "limit") {
    $("#limitPrice").value = S.market ? String(S.market.mid) : "";
  }
  syncControls();
  renderAll();
  loadCandles();
  loadFocusCandles();
}

function handleShortcut(event) {
  if (event.key === "Escape") {
    closeReset();
    closeShortcuts();
    closeTicketSheet();
    return;
  }
  if (!$("#resetModal").hidden || !$("#shortcutsModal").hidden) return;
  if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
    event.preventDefault();
    $("#orderForm").requestSubmit();
    return;
  }
  const target = event.target;
  const typing =
    target instanceof HTMLElement &&
    (["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName) || target.isContentEditable);
  if (typing || event.metaKey || event.ctrlKey || event.altKey) return;

  const key = event.key;
  const lower = key.toLowerCase();
  if (key === "?") {
    openShortcuts();
    event.preventDefault();
  } else if (lower === "b") {
    chooseSide("long");
    event.preventDefault();
  } else if (lower === "s") {
    chooseSide("short");
    event.preventDefault();
  } else if (lower === "m") {
    setOrderType("market");
    event.preventDefault();
  } else if (lower === "l") {
    setOrderType("limit");
    event.preventDefault();
  } else if (["1", "2", "3"].includes(key)) {
    S.leverage = Number(key);
    syncControls();
    renderTicket();
    event.preventDefault();
  } else if (lower === "f") {
    if (window.innerWidth <= 760) openTicketSheet();
    setTimeout(() => {
      const input = $("#notional");
      input.focus();
      input.select();
    }, 260);
    event.preventDefault();
  } else if (key === "[") {
    cycleCoin(-1);
    event.preventDefault();
  } else if (key === "]") {
    cycleCoin(1);
    event.preventDefault();
  }
}

function openReset() {
  closeShortcuts();
  closeTicketSheet();
  // Capture the account revision this tab last saw. If the account moves
  // while the modal is up (auto fill, another tab, kill switch), the
  // server refuses the reset instead of wiping unseen state.
  S.resetRevision = Number.isFinite(S.state?.revision) ? S.state.revision : null;
  $("#resetModal").hidden = false;
  $("#confirmReset").focus();
}
function closeReset() {
  $("#resetModal").hidden = true;
}
async function resetAccount() {
  const button = $("#confirmReset");
  button.disabled = true;
  button.textContent = "Resetting…";
  try {
    const body = { confirm: "reset" };
    if (S.resetRevision !== null) body.revision = S.resetRevision;
    const data = await api("/api/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (data.state) applyState(data.state);
    closeReset();
    showToast("Paper account reset to $10,000.", "success");
  } catch (error) {
    // Stale tab: refresh to the live account and never imply the reset ran.
    const freshRevision = error.payload?.revision;
    if (Number.isFinite(freshRevision)) S.resetRevision = freshRevision;
    closeReset();
    refreshState();
    showToast(
      `${error.message} Nothing was reset.`,
      "error"
    );
  } finally {
    button.disabled = false;
    button.textContent = "Reset paper account";
  }
}

// -- chart -----------------------------------------------------------------

class CandleChart {
  constructor(canvas, tooltip) {
    this.canvas = canvas;
    this.tooltip = tooltip;
    this.ctx = canvas.getContext("2d");
    this.data = [];
    this.hover = null;
    this.w = 0;
    this.h = 0;
    this.pad = { top: 18, right: 70, bottom: 24, left: 10 };
    this.resizeObserver = new ResizeObserver(() => this.resize());
    this.resizeObserver.observe(canvas.parentElement);
    canvas.addEventListener("mousemove", (event) => this.onMove(event));
    canvas.addEventListener("mouseleave", () => {
      this.hover = null;
      this.tooltip.hidden = true;
      this.draw();
    });
    this.resize();
  }

  resize() {
    const rect = this.canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const dpr = window.devicePixelRatio || 1;
    this.w = rect.width;
    this.h = rect.height;
    const width = Math.round(rect.width * dpr);
    const height = Math.round(rect.height * dpr);
    if (this.canvas.width !== width || this.canvas.height !== height) {
      this.canvas.width = width;
      this.canvas.height = height;
    }
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.draw();
  }

  setData(data) {
    this.data = Array.isArray(data) ? data : [];
    this.hover = null;
    this.tooltip.hidden = true;
    this.draw();
  }

  x(index) {
    const n = this.data.length || 1;
    return this.pad.left + ((index + 0.5) / n) * (this.w - this.pad.left - this.pad.right);
  }

  draw() {
    const { ctx, w, h, data, pad } = this;
    if (!w || !h) return;
    ctx.clearRect(0, 0, w, h);
    if (!data.length) return;

    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;
    const volumeH = plotH * 0.18;
    const priceH = plotH - volumeH - 12;
    if (plotW <= 0 || priceH <= 0) return;

    let min = Math.min(...data.map((c) => c.low));
    let max = Math.max(...data.map((c) => c.high));
    const padding = (max - min || max * 0.001 || 1) * 0.07;
    min -= padding;
    max += padding;
    const y = (price) => pad.top + ((max - price) / (max - min)) * priceH;
    const volumeTop = pad.top + priceH + 12;

    const background = ctx.createLinearGradient(0, 0, 0, h);
    background.addColorStop(0, "rgba(16,185,129,0.035)");
    background.addColorStop(0.55, "rgba(5,9,14,0.01)");
    background.addColorStop(1, "rgba(244,63,94,0.02)");
    ctx.fillStyle = background;
    ctx.fillRect(0, 0, w, h);

    ctx.font = '9px "SFMono-Regular", "Cascadia Code", Consolas, monospace';
    ctx.textBaseline = "middle";
    ctx.strokeStyle = "rgba(148,163,184,0.075)";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i += 1) {
      const gy = pad.top + (priceH * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.left, gy);
      ctx.lineTo(w - pad.right, gy);
      ctx.stroke();
      const price = max - ((max - min) * i) / 4;
      ctx.fillStyle = "#5c6a7d";
      ctx.textAlign = "left";
      ctx.fillText(fmtPrice(price), w - pad.right + 8, gy);
    }

    const ticks = Math.min(5, data.length);
    for (let i = 0; i < ticks; i += 1) {
      const index = Math.round((i / Math.max(1, ticks - 1)) * (data.length - 1));
      const gx = this.x(index);
      ctx.strokeStyle = "rgba(148,163,184,0.055)";
      ctx.beginPath();
      ctx.moveTo(gx, pad.top);
      ctx.lineTo(gx, volumeTop + volumeH);
      ctx.stroke();
      ctx.fillStyle = "#5c6a7d";
      ctx.textAlign = "center";
      ctx.fillText(this.timeLabel(data[index].t), gx, h - 10);
    }

    const step = plotW / data.length;
    const bodyWidth = Math.max(1.2, Math.min(9, step * 0.58));
    const maxVolume = Math.max(...data.map((c) => c.volume), 1);

    for (let i = 0; i < data.length; i += 1) {
      const candle = data[i];
      const cx = this.x(i);
      const up = candle.close >= candle.open;
      const color = up ? "#4ade80" : "#fb7185";
      ctx.strokeStyle = color;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx, y(candle.high));
      ctx.lineTo(cx, y(candle.low));
      ctx.stroke();

      const openY = y(candle.open);
      const closeY = y(candle.close);
      const top = Math.min(openY, closeY);
      const height = Math.max(1, Math.abs(closeY - openY));
      ctx.fillStyle = up ? "rgba(74,222,128,0.88)" : "rgba(251,113,133,0.88)";
      ctx.fillRect(cx - bodyWidth / 2, top, bodyWidth, height);

      const volHeight = (candle.volume / maxVolume) * volumeH;
      ctx.fillStyle = up ? "rgba(74,222,128,0.16)" : "rgba(251,113,133,0.16)";
      ctx.fillRect(cx - bodyWidth / 2, volumeTop + volumeH - volHeight, bodyWidth, volHeight);
    }

    this.drawEma(20, "#fbbf24", y, priceH);
    this.drawEma(50, "#a78bfa", y, priceH);

    const last = data[data.length - 1].close;
    const lastY = y(last);
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = "rgba(103,232,249,0.42)";
    ctx.beginPath();
    ctx.moveTo(pad.left, lastY);
    ctx.lineTo(w - pad.right, lastY);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "rgba(15,23,32,0.96)";
    ctx.strokeStyle = "rgba(103,232,249,0.45)";
    this.roundRect(w - pad.right + 3, lastY - 9, pad.right - 8, 18, 4);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = "#67e8f9";
    ctx.textAlign = "center";
    ctx.fillText(fmtPrice(last), w - pad.right / 2 + 1, lastY);

    if (this.hover && this.hover.index >= 0 && this.hover.index < data.length) {
      this.drawCrosshair(data[this.hover.index], y, priceH);
    }
  }

  drawEma(period, color, y, priceH) {
    if (this.data.length < period) return;
    const k = 2 / (period + 1);
    let value = this.data[0].close;
    const points = [];
    for (let i = 0; i < this.data.length; i += 1) {
      value = i === 0 ? value : this.data[i].close * k + value * (1 - k);
      if (i >= period - 1) points.push([this.x(i), y(value)]);
    }
    if (points.length < 2) return;
    const ctx = this.ctx;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    points.forEach(([x, py], index) => {
      if (index === 0) ctx.moveTo(x, py);
      else ctx.lineTo(x, py);
    });
    ctx.stroke();
    ctx.lineWidth = 1;
  }

  drawCrosshair(candle, y, priceH) {
    const { ctx } = this;
    const x = this.x(this.hover.index);
    const my = Math.max(this.pad.top, Math.min(this.pad.top + priceH, this.hover.my));
    ctx.setLineDash([3, 4]);
    ctx.strokeStyle = "rgba(226,232,240,0.28)";
    ctx.beginPath();
    ctx.moveTo(x, this.pad.top);
    ctx.lineTo(x, this.pad.top + (this.h - this.pad.top - this.pad.bottom));
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(this.pad.left, my);
    ctx.lineTo(this.w - this.pad.right, my);
    ctx.stroke();
    ctx.setLineDash([]);

    const date = new Date(candle.t).toISOString();
    const tooltip = this.tooltip;
    tooltip.innerHTML = `
      <div class="tt-time">${date.slice(0, 16).replace("T", " ")} UTC</div>
      <div class="tt-row"><span>O</span><b>$${fmtPrice(candle.open)}</b></div>
      <div class="tt-row"><span>H</span><b>$${fmtPrice(candle.high)}</b></div>
      <div class="tt-row"><span>L</span><b>$${fmtPrice(candle.low)}</b></div>
      <div class="tt-row"><span>C</span><b>$${fmtPrice(candle.close)}</b></div>
      <div class="tt-row"><span>Vol</span><b>${fmtQty(candle.volume)}</b></div>`;
    const width = 174;
    let left = this.hover.mx + 16;
    if (left + width > this.w - 8) left = this.hover.mx - width - 16;
    const top = Math.max(8, Math.min(this.h - 142, this.hover.my - 54));
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
    tooltip.hidden = false;
  }

  timeLabel(timestamp) {
    const iso = new Date(timestamp).toISOString();
    return iso.slice(11, 16);
  }

  roundRect(x, y, width, height, radius) {
    const ctx = this.ctx;
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.arcTo(x + width, y, x + width, y + height, radius);
    ctx.arcTo(x + width, y + height, x, y + height, radius);
    ctx.arcTo(x, y + height, x, y, radius);
    ctx.arcTo(x, y, x + width, y, radius);
    ctx.closePath();
  }

  onMove(event) {
    if (!this.data.length) return;
    const rect = this.canvas.getBoundingClientRect();
    const mx = event.clientX - rect.left;
    const my = event.clientY - rect.top;
    const plotW = this.w - this.pad.left - this.pad.right;
    const index = Math.floor(((mx - this.pad.left) / plotW) * this.data.length);
    if (index < 0 || index >= this.data.length) {
      this.hover = null;
      this.tooltip.hidden = true;
    } else {
      this.hover = { index, mx, my };
    }
    this.draw();
  }
}

class FocusChart {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.data = [];
    this.minutes = 15;
    this.w = 0;
    this.h = 0;
    this.pad = { top: 12, right: 58, bottom: 22, left: 8 };
    this.resizeObserver = new ResizeObserver(() => this.resize());
    this.resizeObserver.observe(canvas.parentElement);
    this.resize();
  }

  resize() {
    const rect = this.canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const dpr = window.devicePixelRatio || 1;
    this.w = rect.width;
    this.h = rect.height;
    const width = Math.round(rect.width * dpr);
    const height = Math.round(rect.height * dpr);
    if (this.canvas.width !== width || this.canvas.height !== height) {
      this.canvas.width = width;
      this.canvas.height = height;
    }
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.draw();
  }

  setData(data, minutes) {
    this.data = Array.isArray(data) ? data : [];
    this.minutes = Number(minutes) || 15;
    this.draw();
  }

  draw() {
    const { ctx, w, h, pad } = this;
    if (!w || !h) return;
    ctx.clearRect(0, 0, w, h);
    const data = this.data.slice(-this.minutes);
    if (!data.length) return;

    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;
    const volumeH = plotH * 0.16;
    const priceH = plotH - volumeH - 10;
    if (plotW <= 0 || priceH <= 0) return;

    let min = Math.min(...data.map((c) => c.low));
    let max = Math.max(...data.map((c) => c.high));
    const padding = (max - min || max * 0.001 || 1) * 0.08;
    min -= padding;
    max += padding;
    const y = (price) => pad.top + ((max - price) / (max - min)) * priceH;
    const volumeTop = pad.top + priceH + 10;

    ctx.font = '9px "SFMono-Regular", "Cascadia Code", Consolas, monospace';
    ctx.textBaseline = "middle";
    ctx.strokeStyle = "rgba(148,163,184,0.075)";
    ctx.lineWidth = 1;
    for (let i = 0; i <= 4; i += 1) {
      const gy = pad.top + (priceH * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.left, gy);
      ctx.lineTo(w - pad.right, gy);
      ctx.stroke();
      const price = max - ((max - min) * i) / 4;
      ctx.fillStyle = "#5c6a7d";
      ctx.textAlign = "left";
      ctx.fillText(fmtPrice(price), w - pad.right + 7, gy);
    }

    const slot = plotW / data.length;
    const bodyWidth = Math.max(3, Math.min(48, slot * 0.62));
    const maxVolume = Math.max(...data.map((c) => c.volume), 1);
    const last = data[data.length - 1];
    const lastTs = new Date(last.t).getTime();
    const live = Number.isFinite(lastTs) && Date.now() - lastTs < 60_000;

    if (live) {
      ctx.fillStyle = "rgba(148,163,184,0.055)";
      ctx.fillRect(pad.left + slot * (data.length - 1), pad.top, slot, plotH);
    }

    for (let i = 0; i < data.length; i += 1) {
      const candle = data[i];
      const cx = pad.left + slot * (i + 0.5);
      const up = candle.close >= candle.open;
      const color = up ? "#4ade80" : "#fb7185";
      ctx.strokeStyle = color;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(cx, y(candle.high));
      ctx.lineTo(cx, y(candle.low));
      ctx.stroke();

      const openY = y(candle.open);
      const closeY = y(candle.close);
      const top = Math.min(openY, closeY);
      const height = Math.max(1.5, Math.abs(closeY - openY));
      ctx.fillStyle = up ? "rgba(74,222,128,0.9)" : "rgba(251,113,133,0.9)";
      ctx.fillRect(cx - bodyWidth / 2, top, bodyWidth, height);

      const volHeight = (candle.volume / maxVolume) * volumeH;
      ctx.fillStyle = up ? "rgba(74,222,128,0.18)" : "rgba(251,113,133,0.18)";
      ctx.fillRect(cx - bodyWidth / 2, volumeTop + volumeH - volHeight, bodyWidth, volHeight);
    }

    const lastY = y(last.close);
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = "rgba(103,232,249,0.42)";
    ctx.beginPath();
    ctx.moveTo(pad.left, lastY);
    ctx.lineTo(w - pad.right, lastY);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "rgba(15,23,32,0.96)";
    ctx.strokeStyle = "rgba(103,232,249,0.45)";
    this.roundRect(w - pad.right + 2, lastY - 9, pad.right - 6, 18, 4);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = "#67e8f9";
    ctx.textAlign = "center";
    ctx.fillText(fmtPrice(last.close), w - pad.right / 2 + 1, lastY);

    const lastX = pad.left + slot * (data.length - 0.5);
    ctx.fillStyle = last.close >= last.open ? "#4ade80" : "#fb7185";
    ctx.beginPath();
    ctx.arc(lastX, lastY, 2.5, 0, Math.PI * 2);
    ctx.fill();

    const ticks = Math.min(3, data.length);
    for (let i = 0; i < ticks; i += 1) {
      const index = Math.round((i / Math.max(1, ticks - 1)) * (data.length - 1));
      const gx = pad.left + slot * (index + 0.5);
      ctx.fillStyle = "#5c6a7d";
      ctx.textAlign = "center";
      ctx.fillText(this.timeLabel(data[index].t), gx, h - 9);
    }
  }

  timeLabel(timestamp) {
    const date = new Date(timestamp);
    if (Number.isNaN(date.getTime())) return "—";
    return date.toISOString().slice(11, 16);
  }

  roundRect(x, y, width, height, radius) {
    const ctx = this.ctx;
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.arcTo(x + width, y, x + width, y + height, radius);
    ctx.arcTo(x + width, y + height, x, y + height, radius);
    ctx.arcTo(x, y + height, x, y, radius);
    ctx.arcTo(x, y, x + width, y, radius);
    ctx.closePath();
  }
}

// -- boot ------------------------------------------------------------------

function init() {
  buildControls();
  bindEvents();
  chart = new CandleChart($("#chart"), $("#chartTooltip"));
  focusChart = new FocusChart($("#focusChart"));
  initNotify();
  syncControls();
  renderTicket();
  renderHeartbeat();
  refreshState();
  loadCandles();
  loadFocusCandles();
  setInterval(renderHeartbeat, 1000);
  // Keep polling in the background: the server/auto desk runs headless
  // regardless, and this page must not go blind (or false-OFFLINE) just
  // because the tab lost focus. Slower cadence while hidden; the
  // visibilitychange handler below refreshes immediately on return.
  const pollState = () => {
    refreshState();
    setTimeout(pollState, document.hidden ? 30000 : 5000);
  };
  pollState();
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshState();
      renderHeartbeat();
      loadCandles();
      loadFocusCandles();
    }
  });
  window.addEventListener("online", () => {
    refreshState();
    renderHeartbeat();
    loadFocusCandles();
  });
  window.addEventListener("offline", renderHeartbeat);
  setInterval(() => {
    if (!document.hidden) loadCandles();
  }, 30000);
  setInterval(() => {
    if (!document.hidden) loadFocusCandles();
  }, 15000);
}

init();
