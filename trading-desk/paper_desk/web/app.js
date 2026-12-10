"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const COINS = ["BTC", "ETH", "SOL", "HYPE"];
const COIN_NAMES = { BTC: "Bitcoin", ETH: "Ethereum", SOL: "Solana", HYPE: "Hyperliquid" };
const INTERVALS = ["1m", "5m", "15m", "1h", "4h"];
const INTERVAL_HOURS = { "1m": 6, "5m": 24, "15m": 72, "1h": 168, "4h": 720 };
const FEE_RATE = 0.00045;
const AUTO_STRATEGY_NAMES = { ema: "EMA 9/21", breakout: "Breakout 20" };
const AUTO_UNIVERSE_NAMES = { DEX: "DEX movers", ALL: "4 majors", BTC: "BTC", ETH: "ETH", SOL: "SOL", HYPE: "HYPE" };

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
  autoBusy: false,
  submitting: false,
  refreshing: false,
  lastError: "",
};

let chart = null;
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
  if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
  return payload;
}

function setFeed(state, label) {
  const pill = $("#feedStatus");
  pill.dataset.state = state;
  $("#feedLabel").textContent = label;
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

  $("#mobileTradeBar").addEventListener("click", (event) => {
    const side = event.target.closest("[data-mobile-side]");
    if (side) openTicketSheet(side.dataset.mobileSide);
    else if (event.target.closest("#mobileTradeBtn")) openTicketSheet();
  });
  $("#ticketClose").addEventListener("click", closeTicketSheet);
  $("#ticketBackdrop").addEventListener("click", closeTicketSheet);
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
  if (!data || !data.account) return;
  S.state = data;
  S.account = data.account;
  S.positions = Array.isArray(data.positions) ? data.positions : [];
  S.orders = Array.isArray(data.orders) ? data.orders : [];
  S.fills = Array.isArray(data.fills) ? data.fills : [];
  S.journal = Array.isArray(data.journal) ? data.journal : [];
  S.curve = Array.isArray(data.equity_curve) ? data.equity_curve : [];
  S.auto = data.auto || null;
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
    const data = await api("/api/state");
    applyState(data);
    setFeed("live", "LIVE · PAPER");
    S.lastError = "";
  } catch (error) {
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
  renderMobileBar();
  $("#lastUpdated").textContent = fmtClock(S.state?.as_of);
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
  if (values.length === 0) values.push(account.starting_equity || 10000, account.equity);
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
  $("#sparkPath").setAttribute("stroke", account.equity >= (account.starting_equity || 10000) ? "#4ade80" : "#fb7185");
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
  const mode = auto?.coin || "DEX";
  const strategy = auto?.strategy || "ema";
  const coinSelect = $("#autoCoin");
  const strategySelect = $("#autoStrategy");
  if (document.activeElement !== coinSelect) coinSelect.value = mode;
  if (document.activeElement !== strategySelect) strategySelect.value = strategy;
  $("#autoMeta").textContent = `${AUTO_STRATEGY_NAMES[strategy] || strategy} · ${AUTO_UNIVERSE_NAMES[mode] || mode} · ${auto?.interval || "1m"}`;
  $("#autoStatusRow").classList.toggle("running", running);
  $("#autoStatus").textContent = running ? "RUNNING" : "PAUSED";
  $("#autoPair").textContent = auto ? `${mode} · ${auto.interval} · ${auto.leverage || 3}x cap` : "DEX · 1m · 3x cap";
  $("#autoAction").textContent = fmtAutoAction(auto?.last_action);
  $("#autoSignal").textContent = auto?.last_signal ? auto.last_signal.toUpperCase() : "—";
  const error = auto?.last_error;
  $("#autoError").hidden = !error;
  $("#autoError").textContent = error || "";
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
        coin: $("#autoCoin").value || "DEX",
        strategy: $("#autoStrategy").value || "ema",
        interval: "1m",
      }),
    });
    S.auto = data.auto || S.auto;
    if (data.state) applyState(data.state);
    showToast(
      enabled
        ? `Auto desk running on ${AUTO_UNIVERSE_NAMES[S.auto?.coin] || S.auto?.coin} · full 3x paper size.`
        : "Auto desk paused. Existing positions stay open.",
      "success"
    );
    refreshState();
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    S.autoBusy = false;
    renderAuto();
  }
}

async function autoSettingsChanged() {
  if (S.autoBusy) return;
  const coin = $("#autoCoin").value || "DEX";
  const strategy = $("#autoStrategy").value || "ema";
  const enabled = Boolean(S.auto?.enabled);
  S.autoBusy = true;
  try {
    const data = await api("/api/auto", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled, coin, strategy, interval: "1m" }),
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
    const data = await api("/api/reset", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirm: "reset" }),
    });
    if (data.state) applyState(data.state);
    closeReset();
    showToast("Paper account reset to $10,000.", "success");
  } catch (error) {
    showToast(error.message, "error");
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

// -- boot ------------------------------------------------------------------

function init() {
  buildControls();
  bindEvents();
  chart = new CandleChart($("#chart"), $("#chartTooltip"));
  syncControls();
  renderTicket();
  refreshState();
  loadCandles();
  setInterval(() => {
    if (!document.hidden) refreshState();
  }, 5000);
  setInterval(() => {
    if (!document.hidden) loadCandles();
  }, 30000);
}

init();
