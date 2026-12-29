# Tuning playbook (paper, profit-first)

Goal: improve **net after fees** on paper. No setting guarantees profit. A change is good only when forward paper evidence shows it.

## 1) Read the evidence (before any change)

Run from `trading-desk/`:

```bash
python3 -c "import json,sys; sys.path.insert(0,'.'); from paper_desk.engine import PaperEngine; from paper_desk.market import HyperliquidMarket; from paper_desk import live_readiness; from pathlib import Path
st=PaperEngine(Path('data/paper-state.json'), HyperliquidMarket()).state({})
lr=live_readiness.evaluate(st); print(lr['passed'],'/',lr['total'], lr['metrics'])
[print(('PASS' if g['ok'] else 'FAIL'), g['name'], g['value'], 'target', g['target']) for g in lr['gates']]"
python3 paper_desk/grok_tuner.py --status
python3 paper_desk/review.py --json   # forward review; NEW-sleeve verdict needs >=20 closes
python3 tools/autotune.py --days 2 --json /tmp/autotune.json
```

Read: net after fees, expectancy per trade, profit factor, max drawdown, fee drag, and win rate by sleeve/strategy/coin. If net after fees <= 0 or expectancy <= 0, the desk has no proven edge.

## 2) What the desk can tune (paper only)

- `interval`: `1m`, `5m`, `15m` (slower = less churn/fees).
- `sizing`: `normal` or `aggressive` (aggressive raises loss size; use only with proven edge).
- `strategy`: `ema`, `breakout`, or `auto` (agent/stand-aside).
- `max_drawdown_pct`: auto-pause guard (smaller = stops bad regimes sooner).
- `coin`/universe: `EVERY`, `ALL` (majors), `DEX`, `NEW`, or one coin.
- Copy sleeve: off for a clean strategy test; it adds outside dependency.

Do not raise leverage above 3x. Do not use `--apply`-style auto-apply as proof; it only applies de-risking moves.

## 3) Safe tuning loop (one change at a time)

1. **Freeze a baseline.** Record current config and the readiness metrics. Do not reset paper history.
2. **Change one knob.** Prefer de-risking first when net is negative:
   - negative net / high fee drag -> slower interval (5m or 15m), `normal` sizing, tighter `max_drawdown_pct`.
   - one sleeve loses money -> disable that sleeve (for example turn copy off, or avoid the losing coin/profile) and keep the rest unchanged.
3. **Collect enough paper evidence.** Minimum: 50 closed trades and 14 calendar days before any "live rehearsal" talk (see `paper_desk/live_readiness.py` gates). For a small knob test, collect at least 20-30 new closes.
4. **Compare forward, not in-sample.** Use forward review and live_readiness. A backtest/autotune winner is only a candidate; it is overfit-prone when trade count is small.
5. **Keep or revert.** Keep only if net after fees, expectancy, and drawdown improve versus baseline. Revert if they get worse.

## 4) Rules from desk evidence

- Fees kill small edges. Fewer, higher-quality trades beat many flips.
- `normal` sizing is the default. `aggressive` is manual opt-in and only after positive forward net.
- DEX/NEW wide stops reduce noise but do not create edge by themselves (see `research/new-listings-backtest-2026-12-10.md`).
- Stand-aside can cut loss/fees but did not create profit in the frozen DEX backtest; treat it as risk control.
- Autotune rows with `< 30` trades are underpowered. Never "apply the best" from a 1-day net-negative run.

## 5) When (and only when) to consider a real $20 rehearsal

Only after paper readiness gates pass (`live_readiness` all PASS). Even then:
- live execution is **not** enabled in this repo (no key, no `/exchange` write path);
- the exchange approval gate must be verified (`python3 tools/gate_check.py`);
- user must set up keys/approval outside this repo and approve by ticket id.
- $20 rehearsal proves plumbing, not edge. Start at minimum size, keep the same risk limits.

## 6) Daily operator habit

- Check feed health and auto status (`/api/health`, `/api/state`).
- Read grok-tuner status and treat it as advisory.
- Log decisions in `journal/` and review weekly (`python3 tools/journal_query.py --weekly`).
- If drawdown pauses the desk, diagnose before re-enabling; do not raise risk to "win it back".

## 7) Run log — 2026-12-15 (continue-Tuning run)

Paper state: 87 closed round trips, net **-$6.46** after fees ($8.26 fees on $1.80 gross). Average per trade -$0.074. Profit factor 0.82. Last 30 closes: -$10.19. First 57 closes: +$3.73. The desk is getting worse, not better.

### Money loss by exit reason

| Exit reason | Trades | Net $ | Wins |
|---|---:|---:|---:|
| `take_profit` | 13 | +23.17 | 13 |
| `copy_exit` | 12 | +3.89 | 9 |
| `stop_loss` | 28 | -25.69 | 0 |
| `auto_flip` | 17 | -4.86 | 5 |
| manual | 14 | -2.70 | 3 |

Stops take too much. Flips lose money. Winners are small. That means repeat flips cost fees and stop too early.

### Money loss by group

- Major EMA: -$5.07 on 13 trades. 2 wins. This is the worst group. ETH -$3.97, SOL -$3.47 (0 wins), HYPE -$2.37.
- DEX EMA: +$0.42 on 31 trades. Near flat.
- NEW EMA: +$0.97 on 4 trades. Too few trades to trust.
- Copy: -$0.10 on 26 trades. Near flat.
- Manual / untagged: -$2.68 on 13 trades. Exclude manual trades when you judge the bot.
- BTC is the only major with a positive net (+$1.96 on 18 trades). It carries large copy trades too, so do not read it as an EMA win.

### Autotune test (2 days, report only)

Command: `python3 tools/autotune.py --days 2 --json data/autotune-latest.json` (saved 2026-12-15).

Every row lost money. Baseline: -$64.10 net, 678 trades, $63.21 fees, 64.5% max drawdown. Best rows only lose less:

| Row | Net $ | Trades | Fees $ |
|---|---:|---:|---:|
| `risk_frac=0.005` (small size) | -51.68 | 678 | 52.79 |
| `deploy_frac=0.5` (half size) | -52.48 | 678 | 51.16 |
| `stop_mult=1.5` | -55.88 | 657 | 59.09 |
| baseline (live) | -64.10 | 678 | 63.21 |
| `risk_frac=0.03` (big size) | -70.62 | 678 | 68.61 |

Rule: smaller size loses less when there is no edge. It does not create profit. Do not adopt any autotune row.

### One change applied

- Tightened the loss-stop guard: `max_drawdown_pct` 10.0 -> **5.0** via `POST /api/auto` (revision 38 -> 39). All other settings stayed the same: 15m, normal size, auto strategy, EVERY coins, copy on at 0.25.
- Why: the tuner and this playbook say tighten the guard when net is negative. A 5% guard stops a bad run sooner. It does not promise profit.
- Effect to watch: if the desk pauses at 5%, read the pause reason. Do not re-enable and raise risk. Diagnose first.

### Do not do yet

- Do not raise size to `aggressive`.
- Do not switch strategy or coin on this sample.
- Do not turn copy off or on to chase the last 26 trades; copy is near flat.
- Next check: collect 20-30 new closes at the 5% guard. Pass only if net after fees > 0, average per trade > 0, and fees are at most 40% of gross profit. Fail otherwise. If it fails, consider pausing auto entries or testing majors-only off (majors are the worst group).
