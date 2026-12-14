# New-listings profile — backtest note

- date: 2026-12-10
- tool: `tools/backtest_new_listings.py`
- data: public Hyperliquid candles only; no key, no exchange write
- coins: XTEN (listed ~44.6 days before the run), PONS (~101.6 days), USELESS (~93.6 days)
- window: first 14 days after each listing
- baseline rules: EMA 9/21 or 20-bar breakout; 50 bps stop; 100 bps target; 4.5 bps
  fee per side; one position per coin; exit on stop, target or opposite trend;
  3x notional cap. `normal` risks 0.5% of equity per entry, `aggressive` 2%.
- intervals: 5m data is only retained for a few days on Hyperliquid, so the
  run used 15m and 1h.

## Baseline results (1h candles, first 14 days)

| coin | age (d) | bars | sizing | trades | win % | net $ | fees $ | max DD % |
|---|---:|---:|---|---:|---:|---:|---:|---:|
| XTEN | 44.6 | 331 | normal | 212 | 23 | -4,162.45 | 1,577.67 | 42.18 |
| XTEN | 44.6 | 331 | aggressive | 212 | 23 | -8,065.51 | 3,395.07 | 81.19 |
| PONS | 101.6 | 334 | normal | 314 | 16 | -6,685.32 | 1,646.70 | 67.54 |
| PONS | 101.6 | 334 | aggressive | 314 | 16 | -9,650.10 | 2,199.16 | 96.71 |
| **total** | | | normal | 526 | 19 | **-10,847.77** | 3,224.37 | |
| **total** | | | aggressive | 526 | 19 | **-17,715.61** | 5,594.23 | |

Breakout 20 produced the same shape: 527 trades, 18% wins, -10,913.99 normal
and -17,695.06 aggressive at 1h. At 15m the EMA run was worse still: 544 trades,
26% wins, -6,637.20 normal and -9,646.69 aggressive on XTEN alone.

## Tuning pass (same day)

The baseline flips on almost every trend change. The tuned rule set is:

- 100 bps stop / 200 bps target (wider than 50/100, so the risk-based size is
  smaller and the target is not inside normal noise);
- 3 consecutive trend bars required to enter;
- 3 consecutive opposite-trend bars required to exit;
- 36-bar minimum hold before a trend exit (stops and targets still act);
- 36-bar cooldown after any exit.

This cuts turnover by 97% versus the baseline and is positive in both tested
intervals:

| interval | coins | sizing | trades | win % | net $ | fees $ | max DD % |
|---|---|---:|---:|---:|---:|---:|---:|
| 1h | 3 | normal | 26 | 38 | 87.23 | 116.93 | 3.25 |
| 1h | 3 | aggressive | 26 | 38 | **401.97** | 467.42 | 12.46 |
| 15m | XTEN only | normal | 28 | 46 | 143.13 | 128.69 | 3.38 |
| 15m | XTEN only | aggressive | 28 | 46 | **500.29** | 543.06 | 13.04 |

1h per coin, aggressive: XTEN -556.78 (8 trades), USELESS +1,720.82 (9),
PONS -762.07 (9). The positive 1h total is carried by USELESS, and 15m has only
XTEN, so this is not proof of a universal edge. It is evidence that the rule no
longer loses primarily to fees: 827 trades became 26, and fees fell from
$4,967.58 to $116.93 on normal sizing.

## Decision

- New-listing mode uses the tuned 100/200 bps, 3-bar confirmation, 36-bar
  hold/cooldown profile.
- The live desk runs `NEW · ema · 15m · aggressive`, with a 10% drawdown
  auto-pause. Re-enabling after a pause starts a fresh equity peak.
- Aggressive sizing stays only with this rule set. The 10% guard will pause
  before the backtest's 12.5–13.0% aggressive drawdown, so live results can
  differ from a full-window backtest.
- The 36-bar settings are bar-based: 9 hours on 15m, 36 hours on 1h.

## Out-of-sample check (days 15-45 after listing)

The tuning above used only the first 14 days after each listing. XTEN is now
~44.6 days old, so days 15-45 are a window the rule was never fitted on. The
tool's new `--start-day` flag makes that split explicit:

`python3 tools/backtest_new_listings.py --coins XTEN --interval 15m --start-day 15 --days 30`

| window | interval | coins | sizing | trades | win % | net $ | fees $ | max DD % |
|---|---|---|---:|---:|---:|---:|---:|---:|
| days 0-14 | 15m | XTEN | normal | 28 | 43 | 125.91 | 128.68 | 3.38 |
| days 0-14 | 15m | XTEN | aggressive | 28 | 43 | 428.93 | 543.03 | 13.04 |
| days 15-45 | 15m | XTEN | normal | 70 | 27 | **-934.79** | 307.10 | 13.56 |
| days 15-45 | 15m | XTEN | aggressive | 70 | 27 | **-3,376.07** | 1,137.82 | 45.08 |
| days 15-45 | 1h | XTEN | normal | 19 | 16 | **-572.18** | 82.72 | 5.72 |
| days 15-45 | 1h | XTEN | aggressive | 19 | 16 | **-2,135.10** | 300.00 | 21.35 |
| days 15-45 | 1h | PONS+USELESS | normal | 38 | 37 | 19.31 | 170.53 | 2.86 |
| days 15-45 | 1h | PONS+USELESS | aggressive | 38 | 37 | -40.61 | 677.80 | 11.10 |
| days 15-45 | 15m | USELESS | normal | 8 | 25 | -136.99 | 35.85 | 1.65 |
| days 15-45 | 15m | USELESS | aggressive | 8 | 25 | -557.11 | 139.94 | 6.48 |

The 15m rule still cuts turnover versus the raw 50/100 flip (1,929 trades to 70
in the late window) and the in-sample result reproduces (+$428.93 aggressive),
but the net edge does not survive the later window. The raw rule loses -$9,895.63
normal in the same late window, so most of the improvement is fee avoidance,
not a directional edge.

A 324-configuration sweep of the same grid on both 15m windows found **zero**
rules positive in both. The best worst-window configuration was still negative
(150/300, 3-bar confirm, 3-bar exit, 36-bar hold/cooldown: -$630 early /
-$1,927 late aggressive). PONS and USELESS were flat-to-slightly-negative at
1h in the late window, so XTEN's late loss is not universal, but no coin shows
a durable edge after day 14.

Implication: do not re-tune on this window; that would fit a second sample. Keep
the tuned rules, keep aggressive sizing off until forward paper results exist,
and treat the first two weeks after listing as the only period with evidence.

## Entry-filter test (days 0-14 vs 15-45, XTEN 15m)

The bracket/hold grid was already searched on this window, so this test changes
only the entry gate. The tool gained four filters:

- `--min-trend-bps`: require `|EMA9 - EMA21| / close` at least that wide;
- `--max-ext-bps`: skip entries further than that from EMA21;
- `--vol-mult`: require the entry bar's volume at least N times the prior
  20-bar average;
- `--htf-agree`: require the last completed 4-bar higher timeframe to agree.

Method: both windows fetched once, then all 71 filter combinations (4 trend
thresholds x 3 extension caps x 3 volume multiples x 2 HTF states, baseline
excluded) run in memory. The tuned bracket is fixed at 100/200 bps, 3-bar
entry/exit confirmation and 36-bar hold/cooldown; normal sizing. A filter only
counts if it is positive in the first window and again after day 14.

| variant | early trades | early net $ | late trades | late net $ | late max DD % |
|---|---:|---:|---:|---:|---:|
| baseline, no filter | 28 | 136.91 | 70 | -934.79 | 13.56 |
| trend>=50 · ext<=200 · vol>=1.5 · htf | 8 | 12.01 | 34 | -209.22 | 5.50 |
| trend>=50 · ext<=200 · vol>=1.2 · htf | 9 | 107.67 | 36 | -315.51 | 6.52 |
| ext<=200 only | 28 | -221.37 | 67 | -361.29 | 7.14 |
| best picked on early (trend>=50 · ext<=200) | 18 | 216.14 | 60 | -1,506.20 | 17.11 |
| best late result (oracle) | 8 | 12.01 | 34 | -209.22 | 5.50 |
| breakout entry, no filter | 29 | 499.78 | 70 | -798.21 | 10.93 |

The early baseline re-ran at +$136.91 (the earlier table's +$125.91) because
`--start-day 0` is anchored to the current clock; the late window reproduces
exactly at -$934.79.

71 variants, **15 positive in the early window, 0 positive in both**. The best
worst-window result is still -$209.22 late and only +$12.01 early on 8 trades.
The bracket pick that looked best on days 0-14 (-$1,506.20 late, 17.11% drawdown)
is the clearest warning against selecting on the first window. Filters mostly
buy smaller late losses by taking fewer trades; none keeps the early gains.
Breakout entry has the same shape (+$499.78 early, -$798.21 late).

A 1h cross-check of the best-early filter (trend>=50 · ext<=400 · vol>=1.2 ·
htf) gave +$192.00 on 2 early trades and -$441.58 on 11 late trades, so it does
not rescue the result on another interval either.

Implication: do not add an entry filter on this evidence. The only variants
near break-even late have too few early trades to trust, and their improvement
is a turnover effect, not a directional edge. Any filter chosen from the late
window would be pure overfit.

## Forward review and newer-listing watch (2026-12-10, 18:00 UTC)

- The live desk was set to `NEW · ema · 15m · normal` with the 10% drawdown guard,
  and auto entries now carry `meta.profile = "new"` in the paper fill ledger so
  forward trades can be separated from DEX, major and manual fills.
- `tools/forward_review.py` rebuilds closed round trips and compares them with the
  day 15-45 baseline above (70 trades, 27% wins, -$934.79, -$13.35/trade, 13.56%
  max drawdown). It reports "insufficient sample" below 20 closed trades.
- `--legacy-since 2026-12-10T15:30:00Z` reconstructs the two earlier tuned XTEN
  trades that predate tagging: -$11.68 gross, $1.25 fees, -$12.93 net. They remain
  far below the 20-trade threshold and are not a verdict.
- Listing-age coverage: all 152 perps that pass the NEW volume/leverage filter
  have a cached age. XTEN is the youngest at 44.75 days; no perp was listed after
  XTEN, so there is no newer-listing out-of-sample window to run yet.
  `--newer-than XTEN --min-age 15` returns no perps. When one appears, run
  `--newer-than XTEN --min-age 15 --start-day 15 --days 30` on 15m and 1h.

## DEX mover fixed-basket check (2026-12-10, 18:20 UTC)

The live DEX universe changes every scan, so the check froze the eight most liquid
non-major perps at that moment: **ZEC, NEAR, XRP, ENA, LIT, XMR, PONS, VVV**.
Each coin was simulated as its own $10k account over the last 30 days (normal
sizing, 4.5 bps/side, 3x notional cap). The desk itself holds one position at a
time, so the aggregate is a rule comparison, not a portfolio return. Run:

```bash
python3 tools/backtest_dex_movers.py --days 30 --interval both
```

| interval | rule | trades | win% | net $ | net/trade $ | fees $ | max DD % |
|---|---|---:|---:|---:|---:|---:|---:|
| 15m | DEX live 50/100 raw | 11,708 | 33 | -57,914.79 | -4.95 | 57,297.23 | 90.93 |
| 15m | widen 100/200 raw | 5,203 | 34 | -17,311.92 | -3.33 | 21,121.29 | 49.14 |
| 15m | 50/100 + NEW turnover | 595 | 31 | -7,061.65 | -11.87 | 5,152.59 | 14.25 |
| 15m | NEW tuned 100/200 cf3 | 531 | 35 | -855.12 | -1.61 | 2,398.39 | 14.00 |
| 1h | DEX live 50/100 raw | 4,831 | 29 | -46,456.56 | -9.62 | 29,069.63 | 75.65 |
| 1h | widen 100/200 raw | 2,989 | 34 | -11,457.24 | -3.83 | 12,502.39 | 30.30 |
| 1h | 50/100 + NEW turnover | 152 | 30 | -2,213.47 | -14.56 | 1,354.00 | 5.45 |
| 1h | NEW tuned 100/200 cf3 | 149 | 34 | -421.09 | -2.83 | 666.42 | 6.12 |

Every rule lost on both intervals. The live raw 50/100 rule was the worst: the
15m run paid $57k in fees and nearly wiped each independent account. The NEW
turnover controls (3-bar entry/exit, 36-bar hold/cooldown) cut 15m trades by
about 95% and the loss by about 98.5%, but did not turn the basket positive.
The wider 100/200 bracket helped the raw rule and still lost.

Implication: **do not change DEX settings on this evidence**. In particular, do
not widen toward the raw profile or assume the NEW tuned rule is positive on
liquid movers; neither is. The live DEX-era paper record (+$926 over 15 round
trips) is one session and remains too small to offset this. If DEX is revisited,
test a single-position portfolio with the agent-selected strategy and keep the
basket frozen.

## Stand-aside vs always-on (2026-12-10, 22:17 UTC)

The agent can pick `flat` when both EMA and breakout have a negative recent
score. This run put it against the two fixed rules on the same frozen basket,
with the same bracket, fee and sizing in every mode. The agent was walked
forward one bar at a time: each four-hour review saw only candles up to that
bar, and one pick applied to the whole universe like the live desk. Flat blocks
new entries; an open position is still exited by the rule that opened it.

```bash
python3 tools/backtest_stand_aside.py --days 30 --interval both --rule both
```

| interval | bracket | mode | trades | win% | net $ | net/trade $ | fees $ | max DD % |
|---|---|---|---:|---:|---:|---:|---:|---:|
| 15m | 50/100 | always EMA | 11,674 | 33 | -57,648.37 | -4.94 | 57,285.36 | 90.70 |
| 15m | 50/100 | always breakout | 11,970 | 33 | -56,699.86 | -4.74 | 56,906.04 | 93.92 |
| 15m | 50/100 | stand-aside agent | 6,219 | 33 | -38,126.20 | -6.13 | 39,654.71 | 81.35 |
| 15m | 100/200 | always EMA | 5,177 | 34 | -16,755.60 | -3.24 | 21,088.49 | 49.14 |
| 15m | 100/200 | always breakout | 5,875 | 31 | -18,396.53 | -3.13 | 23,094.33 | 59.95 |
| 15m | 100/200 | stand-aside agent | 3,017 | 31 | -14,882.40 | -4.93 | 12,456.37 | 44.89 |
| 1h | 50/100 | always EMA | 4,820 | 30 | -45,896.54 | -9.52 | 29,223.71 | 75.42 |
| 1h | 50/100 | always breakout | 4,817 | 30 | -45,230.82 | -9.39 | 30,004.74 | 72.72 |
| 1h | 50/100 | stand-aside agent | 3,144 | 30 | -33,070.02 | -10.52 | 21,723.13 | 64.20 |
| 1h | 100/200 | always EMA | 2,981 | 34 | -11,252.64 | -3.77 | 12,431.35 | 30.30 |
| 1h | 100/200 | always breakout | 3,035 | 34 | -10,334.52 | -3.41 | 12,976.91 | 32.04 |
| 1h | 100/200 | stand-aside agent | 1,996 | 33 | -8,437.46 | -4.23 | 8,514.75 | 26.01 |

The agent beat both fixed rules on total net in every interval/bracket pair, by
$1.9k to $19.5k, and cut fees and drawdown. It was flat for 1,424 of 2,881 15m
bars and 244 of 721 1h bars, with 34 and 25 switches. But **every mode stayed
negative**, and net per trade was worse for the agent on three of four pairs:
the gain came from not paying fees, not from picking better trades. Standing
aside is a loss limiter, not an edge. No live message should call this
profitable, and the paper desk's own DEX record remains the deciding check.

## Limits

- Historical L2 depth is not public, so the depth cap is not modeled.
- 15m/1h bars cannot say whether the stop or target traded first; the stop is
  assumed first (conservative).
- Funding, the shared 3-position cap and the desk's per-coin cooldown are not
  modeled exactly.
- Three coins at 1h and one coin at 15m is a small sample. The rule grid was
  searched on these same coins, so the winning configuration is partly fitted.
  Prefer forward paper results before trusting the net figures.
- The DEX basket is eight coins over one recent month. It is enough to reject
  the raw 50/100 profile as a fee-generating rule, not enough to prove a
  replacement. It also ignores funding, the one-position desk limit and depth.
- Listing age comes from the first daily candle, so ages are approximate to
  within a day.
- The out-of-sample check covers one full late window (30 days) on three coins;
  it is enough to reject the current rule as a general edge-bearing system, not
  enough to prove a replacement.
- The earlier baseline run re-queried every missing listing age and could trip
  the public endpoint's 429 limit. The backtest now uses the cached age table by
  default; `--lookup-ages` is opt-in.
