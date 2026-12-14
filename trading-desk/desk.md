# Desk record

- created: 2026-12-10 08:09 UTC
- updated: 2026-12-10 — risk limits v1, protective-stop approval, setup verification and paper terminal recorded
- instructions commit: e9f32dd8ea58749780257cb688b5765762ff61e7
- engagement level: research
- network: mainnet-for-reads
- account: none
- bots: Desk Lead, Market Analyst, Research Analyst, Strategist, Risk Manager, Execution Trader, Trade Reviewer
- bot ids: none verified — all seven seats pending; this runtime exposes no native Bot creation or instruction readback
- group chats: Trading Floor (6) — pending, not created
- trading floor id and member ids: pending — no native group creation or membership readback in this runtime
- risk limits: v1 written 2026-12-10 (risk-limits.md)
- standing approvals: protective stops (reduce-only), any network — approved 2026-12-10
- standing mandate: none
- exchange approval gate: unverified; required before provisioning any API wallet key
- unprotected position deadline: 15m (per risk-limits.md v1)
- status: research-only; no API wallet provisioned
- paper trading: local simulator in paper_desk/; public /info reads, simulated market and limit fills, daily PnL CSV, no exchange writes
- public endpoint: https://paper.wildbillsproplans.com via the existing trading-desk Cloudflare tunnel; public hostname, no app-level auth, paper UI only
- auto desk: server-side paper EMA 9/21, 20-bar breakout, or an agent that scores both every 30 minutes on 1m (four hours on 5m/15m) on 1m/5m/15m candles and stands aside (no new entries; open positions still managed) when both scores are negative; new-listings-only (first daily candle ≤60 days), DEX movers, 4 majors or single-coin universe; entries target ~90% of available paper buying power, capped by visible depth (25% normal / 40% aggressive for non-majors; majors deep) and an equity risk backstop (2% normal / 3% aggressive at the stop distance; non-majors budget stop + 50 bps gap buffer), never above the 3x paper leverage limit (majors keep 75/150 bps brackets at stop distance (widened from 15/45 on 2026-12-13; see engine.py); DEX/new keep wider 150/300 and 100/200 brackets); new listings tuned to 100 bps stop / 200 bps target, 3-bar entry/exit confirmation, 36-bar minimum hold and cooldown; max-drawdown auto-pause (default 10%) flattens and stops the desk, re-enable resets the peak; `POST /api/kill` with `{"confirm":"kill"}` pauses auto, cancels working limits and flattens every paper position; per-symbol cooldowns (10 bars non-NEW, 36 bars NEW) — a cooling coin never idles the desk; all three intervals scanned every tick; no key or exchange write
Autotuner (report-only): `python3 tools/autotune.py --days 2` replays the live desk rules over fetched public candles and ranks one-factor variants (deploy fraction, risk backstop, stop/take multipliers, cooldown, trend confirmation) against the live baseline. It never writes desk config — winners are for a human to judge. 1-day smoke (10 coins): every variant net-negative on a choppy day (baseline -$46.66/422 trades); 20-bar cooldown was least-bad (-$34.16, lowest drawdown). Rows under 30 trades are flagged underpowered/overfit-prone.
- paper feed health: `/api/state` reports the last successful `/info` read, its age, any error and whether DNS needed the DoH fallback; the UI shows a stalled-feed banner, a desk heartbeat based on the last successful state read, the age of the last auto tick, a live tab title, opt-in desktop alerts on stale/offline transitions, keeps the last good marks frozen and skips stop evaluation on stale prices; `GET /api/health` exposes uptime and last auto tick for external monitoring
- stand-aside backtest 2026-12-10 (frozen DEX basket, 30 days): the agent beat always-EMA and always-breakout on 15m and 1h for both 50/100 and 100/200 (15m 100/200: -$14,882 vs -$16,756 / -$18,397), but every mode stayed negative; treat it as lower turnover, not an edge. Live desk set to DEX · agent · 1m · aggressive; first pick was stand-aside (EMA -60.3 bps / breakout -150.5 bps)
- host paths: checkout /run/media/wildbill/storage/hypergrok/hypergrok, desk /run/media/wildbill/storage/hypergrok/trading-desk; /workspace is not creatable on this host, so the two-folder layout is mirrored under the project directory
- setup checks: 2026-12-10 12:41 UTC — check.sh pass; 17/17 skill hashes match; SDK 0.24.1 in ~/.hypergrok/venv; Opening Bell and desk doctor 11/11; mainnet /info ok; testnet DNS unreachable from this host; Execution Trader pass blocked (exit 5)

## Desk agent & exit guards

- `paper_desk/desk_agent.py` runs in-process every 60s (status: `data/desk-agent.json`). It only wakes a stalled auto loop and disables copy mode after 20min of sustained copy-feed errors; it never increases risk, enables auto/copy, or places orders.
- `paper_desk/scout_agent.py` runs in-process every 60s (status: `data/scout-agent.json`, surfaced read-only as `scout_agent` in `/api/state`). It scans the public universe for top movers, volume leaders, funding extremes, fresh EMA crosses on the top findings (1m/5m/15m) and new listings, excluding held/cooling coins. Advisory only: it never places orders or changes auto/copy config.
- Copied positions are never auto-flipped by EMA — only stop/take or the source wallet's exit closes them.
- Flip backtest (72h, 8 coins): trend-confirm+min-hold was worse than the current signal-cross flip on the live breakout pick, so the signal-cross rule was kept. Churn remains an agent recommendation, not an automatic change.
- The auto desk currently scans only the selected interval (1m/5m/15m), not all three at once.
