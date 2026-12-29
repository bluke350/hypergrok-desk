# Local desk workspace

[![desk checks](https://github.com/bluke350/hypergrok-desk/actions/workflows/desk-checks.yml/badge.svg?branch=main)](https://github.com/bluke350/hypergrok-desk/actions/workflows/desk-checks.yml)
[![weekly review](https://github.com/bluke350/hypergrok-desk/actions/workflows/weekly-review.yml/badge.svg?branch=main)](https://github.com/bluke350/hypergrok-desk/actions/workflows/weekly-review.yml)

This folder is the desk's working area. It pairs with the pinned HyperGrok checkout at
`../hypergrok` (release `v1.10.2`, commit `e9f32dd8ea58749780257cb688b5765762ff61e7`).

The release was written for `/workspace/trading-desk` and `/workspace/hypergrok`.
`/workspace` cannot be created on this host, so the same two-folder layout lives here:

| Release path | Local path |
| --- | --- |
| `/workspace/hypergrok` | `../hypergrok` |
| `/workspace/trading-desk` | `.` |

The checkout itself is never modified, so `git diff refs/tags/v1.10.2` stays empty and the
release evidence in `desk.md` stays true.

## Paper trading terminal

`paper_desk/` is a local, simulated trading terminal. It reads public Hyperliquid
`/info` data, walks the visible L2 book for fills, charges a 4.5 bps taker fee, and
persists its virtual account to `data/paper-state.json`. It has no key loader, no
`/exchange` route and no account read.

```bash
cd trading-desk
python3 paper_desk/server.py --port 8787
```

Open `http://127.0.0.1:8787`. The terminal covers BTC, ETH, SOL and HYPE, caps paper
leverage at 3x and positions at 5, and starts with $100. Market orders fill against the
visible book. **Limit orders** reserve their notional and rest in the Pending orders table
until the public book crosses; fills are all-or-nothing at the visible book. Stops and
targets are checked on each five-second refresh, not by an exchange. **Reset** returns the
paper account to $100.

The Paper journal aggregates fills by UTC day and **Export CSV** downloads
`/api/journal.csv` with volume, realized PnL, fees and net PnL. Keyboard shortcuts: `B`/`S`
side, `M`/`L` order type, `1`/`2`/`3` leverage, `F` order size, `Ctrl`/`Cmd`+`Enter` submit,
`?` for the full list. On narrow screens a bottom bar opens the order ticket as a sheet.

```bash
python3 -m unittest discover -s tests -p 'test_*.py'   # 60 offline tests
```

The state and server log are ignored by git. Paper fills are research tooling: they do not
change the exchange approval gate, provision a key or authorize an order.

## Auto desk

The **Auto desk** toggle runs a paper-only bot in the server process, so it keeps working
while the page is closed. It reads 1m, 5m or 15m public candles and supports two
strategies: **EMA 9/21** and a **20-bar breakout**, plus an **Agent** mode. The
agent scores both strategies' recent direction calls on the active universe,
net of a round-trip fee per direction change, and re-checks every 30 minutes on 1m (four hours on 5m/15m).
It switches only when the other strategy wins by at least 20 bps, so noise does
not flip the desk between two positive rules. If both scores are negative it
stands aside — no new entries, while an open position is still managed by the
rule that opened it — and it needs a positive score of at least 20 bps before
leaving stand-aside. The panel shows the active pick and the recent score for
each strategy. Auto settings carry a revision: the page saves with the revision
it rendered, and the server rejects a stale save with HTTP 409 and the current
config, so a tab left open across a mode switch cannot silently revert it. Every
rejected save is written to the server journal as an `auto_save_rejected` JSON line
with its timestamp, client, submitted and current revision, and requested settings.
The universe can be **All universes** — the four majors, DEX movers and new listings
scanned together, with each coin keeping its own stop, target and confirmation rules —
the four majors, a single coin, **DEX movers** — up to 16 liquid Hyperliquid perps
selected by volume and 24h move — or **New listings only**, perps whose first public
daily candle is at most 60 days old. Entries target ~90% of available paper buying power at the 3x cap.
DEX alts use a 150 bps stop / 300 bps take (2R); majors use 75/150 bps (2R, widened 2026-12-13: 15/45 sat inside one median 15m bar and lost ~23% win rate live) and NEW listings 100/200 bps. Non-major entries are also capped by visible depth and a
risk backstop (2% of equity normal / 3% aggressive at stop + 50 bps gap buffer), because thin books can gap through a tight stop. New listings use the
tuned profile: 100 bps stop, 200 bps target, 3-bar entry and exit confirmation,
36-bar minimum hold and 36-bar cooldown, which cut backtest turnover by 97% (827 to
26 trades over three listings) and turned both sizing profiles positive. The **DEX
sizing** selector adds an aggressive profile (3% risk backstop, 40% of visible depth);
the 3x paper leverage cap does not change. The **Max drawdown** field arms an
auto-pause: equity is tracked from the run's peak, and at the set loss (default 10%,
0 disables) the desk pauses, cancels working limits and flattens every paper
position. Re-enabling starts a fresh peak. The **Kill switch** button does the same
immediately via `POST /api/kill` with `{"confirm": "kill"}`. The panel lists the
new-listing candidates and their ages from the persisted scan. Listing age comes
from the first daily candle, so a cold scan warms up a few markets per tick and backs
off on rate limits instead of firing one request per market at once. The age table
persists to the gitignored `data/listing-ages.json`, so a restart does not re-warm
the scan. There is no key, signer or `/exchange` route, and the bot never touches a
real account.

The desk tracks its own feed health. `/api/state` reports the last successful public
read, how old it is, any current error and whether DNS needed the DoH fallback. When
the feed stalls, the terminal shows a banner with that timestamp and keeps serving the
last good snapshot with frozen paper marks instead of failing the whole page; stops are
not evaluated against stale prices. On networks that answer plain DNS with NXDOMAIN for
the exchange, the read client resolves over DNS-over-HTTPS and pins the returned
address while still verifying TLS against `api.hyperliquid.xyz`. The top bar shows a
desk heartbeat based on the last successful state read, the browser tab title carries
the same live/stale/offline age, and the Auto panel shows the age of the last auto tick;
all turn amber/red when the page or loop goes stale. A bell button opts in to desktop
notifications on the live→stale and stale→offline transitions.

`GET /api/health` is a small read-only endpoint for external monitors: it returns
server uptime, the last auto tick and its age, and an `ok` flag. It answers HTTP 200
with `ok: false` when Auto is enabled but has not ticked for 120 seconds.

`tools/backtest_new_listings.py` replays the new-listing profile on public candles,
with `--confirm`, `--exit-confirm`, `--min-hold`, `--cooldown`, stop/target knobs and
`--sweep` for the rule grid. Use 15m or 1h: Hyperliquid keeps only a few days of 5m
history. Age lookups are cache-only by default; pass `--lookup-ages` only when you
accept slow, rate-limited calls. `--newer-than XTEN --min-age 15` restricts a run to
perps listed after XTEN once they have two weeks of history. The 2026-12-10 tuning
pass and its caveats are in `research/new-listings-backtest-2026-12-10.md`.

`tools/forward_review.py` rebuilds closed round trips from the paper fill ledger and
reports entries tagged `meta.profile = "new"` against the XTEN 15m days 15-45
baseline (70 trades, 27% wins, -$934.79, -$13.35/trade, 13.56% max drawdown). The
report refuses to judge a sample under 20 trades by default. `--baseline both` adds
the first-14-day window, `--legacy-since` includes pre-tagging entries on
NEW-universe coins, and `--json` writes the full result. It is read-only. The same
snapshot appears in the Auto desk panel: closed sample, win rate, net, the
late-window baseline scaled to that sample, and the delta, with an explicit
"insufficient sample" label below 20 trades.

`tools/backtest_dex_movers.py` freezes the eight most liquid non-major perps at
the 2026-12-10 snapshot (ZEC, NEAR, XRP, ENA, LIT, XMR, PONS, VVV) and compares
the live 50/100 DEX rule, a wider 100/200 bracket, the NEW turnover controls and
the full NEW tuned rule over a recent window. The 30-day run lost money on every
rule and on both 15m and 1h; the live raw rule was the worst. No DEX setting was
changed. The table and caveats are in the research note.

`tools/backtest_stand_aside.py` asks whether the agent's stand-aside rule would have
beaten either fixed rule on the same frozen basket. It walks the agent forward bar by
bar (each review sees only candles up to that bar), applies one pick to the whole
universe like the desk, and blocks new entries while flat. Stand-aside cut the loss
against both always-EMA and always-breakout in all four interval/rule pairs, but every
mode stayed negative. Read it as a turnover filter, not an edge: net per trade was
still worse than the fixed rules on most pairs.

The server also starts a read-only **newer-listing out-of-sample watcher**. Every
six hours it looks for a perp listed after XTEN that has reached 15 days, then
runs the tuned NEW rule on that coin's first 15 days and, once there is at least
a day after day 15, on the day-15-onward window. Results land in
`data/oos-watch/` and `data/oos-watch.json`; `/api/state` exposes the status.
Run it manually with `python3 paper_desk/oos_watch.py` (`--status`, `--dry-run`,
`--force`). Until a post-XTEN perp reaches 15 days it records a clear no-match
status instead of failing.

## Remote access

`https://paper.wildbillsproplans.com` is routed through the existing `trading-desk`
Cloudflare tunnel to `127.0.0.1:8787` by `~/.cloudflared/trading-desk.yml`. The route serves
this paper terminal only. It is a public hostname without app-level authentication, so
anyone with the link can place paper orders, toggle the auto desk or reset the virtual
account. Do not put a key-bearing or exchange-write service behind this route.

`desk.wildbillsproplans.com` belongs to a separate project and remains routed to its own
port-3000 service; it is not this paper desk.

```bash
cloudflared --config ~/.cloudflared/trading-desk.yml run trading-desk
```

## Running the seven roles without Grok Bot

Grok Bot seats, shared skills and group chats do not exist in this runtime. The release's
own answer for other runtimes is labelled role passes, and `tools/role_pass.py` does that:

```bash
python3 tools/role_pass.py --role market-analyst --ask "Brief us on BTC."
python3 tools/role_pass.py --role risk-manager --ask "Size a long BTC at 48394.5, stop 47910.6, equity 10000."
python3 tools/role_pass.py --role trade-reviewer --ask "Open today's journal entry."
```

Each run:

1. checks `../hypergrok` HEAD equals the pinned tag commit;
2. checks `agents/<role>.md` is byte-identical to `refs/tags/v1.10.2:agents/<role>.md`;
3. writes `passes/<UTC>-<role>.md` with the release id, the agent file hash, the prompt
   hash, the request and the output;
4. refuses an `--ask` that contains a 32-byte hex key, a seed phrase or a private key;
5. runs the approval-gate preflight. An **Execution Trader** pass is blocked with exit 5
   until `approval-gate.md` is verified, because that is the only role that can send.
   Key material in the desk or environment blocks **every** role with exit 2. Read-only
   passes still run and record the gate state in the pass file. `--require-gate` applies
   the block to all seven roles.

`--runner none` (the default) assembles the prompt and stops: paste it into any model.
`--runner claude` pipes the same prompt to the local `claude -p` and records the answer.
No pass can call `/exchange`; the Execution Trader pass still needs a Risk PASS and
approval by ticket id before anything is sent, and nothing here supplies those.

A pass is not a Bot. It proves the instructions delivered to that run, not what a product
stored, and it has no memory between runs.

## Verifying a future native install

When a real Grok Bot seat exists, export it and compare it with the pinned bytes:

```bash
python3 tools/verify_native.py --native-json export.json
python3 tools/verify_native.py --skills-dir /path/to/exported/skills
python3 tools/verify_native.py --selftest
```

Statuses: skills `match` (stored body equals the release body after frontmatter, leading
empty lines and final newline are removed) or `pointer` (a verified pointer to a hash-matched
local file), otherwise `mismatch` or `missing`. Bots: `exact` (stored System prompt equals the
release prompt) or `delivery-and-pointer` (a delivery record pointing at a hash-matched agent
file), otherwise `mismatch` or `missing`. Exit status is non-zero unless all seventeen skills
and seven Bots verify, so it can gate an install.

`--selftest` builds fixtures from the tag, verifies a perfect export passes, then breaks one
skill body and one Bot prompt to prove the failure path fires. It tests the comparison
plumbing, not the native product.

## One-command check (CI style)

```bash
python3 tools/check_all.py          # human summary
python3 tools/check_all.py --json   # machine-readable
```

Runs six checks and exits non-zero on any fatal failure: the release pin (HEAD equals the
pinned tag and `agents/` is unmodified), the preflight suite, the `verify_native` selftest,
the desk doctor, the paper-desk engine tests, and the exchange gate. The gate is reported rather than fatal while it is
`unverified`, because that is the expected research state; key material found in the desk or
environment fails the run. Dropping this into CI gives one signal for "is the desk still
sane and still read-only".

The repository workflow is `.github/workflows/desk-checks.yml`. It checks out the desk,
clones the pinned tag beside it, asserts `HEAD` and the tag both equal the pinned commit,
and runs `check_all.py`. A second job, `gate, block and journal preflight`, runs the
gate/block preflight suite and the journal stage-detection tests
(`tools/test_journal_stages.py`), so a gate or negation regression is attributed to that
job rather than to the whole desk.

The scheduled `.github/workflows/weekly-review.yml` runs Mondays at 00:15 UTC, regenerates
`reviews/<ISO-week>.md` for the week that just ended with `tools/journal_query.py --week
<week> --markdown`, and opens or updates a pull request on
`desk/weekly-review-<week>`. Weeks with no journal entries are skipped, so quiet weeks do
not create empty reviews. The job reads the journal only; it never requests a key or
creates an order. The pull request itself triggers `desk-checks.yml` on its head commit.
GitHub requires approval for `GITHUB_TOKEN`-created PR runs, so the workflow uses
`actions: write` to approve only the required-check runs whose head SHA matches its own
review PR; the checks then run normally. The approval is constrained to that SHA and
covers every required workflow, so no required context is left unreported.

Run the workflow manually with **Run workflow** and an optional `week` input
(`YYYY-Www`, for example `2026-W50`) to regenerate that week's review. An invalid ISO
week fails the run; a week with no journal entries is skipped. The manual run uses the
same branch and approval path as the scheduled run. Every run writes a summary to the
run page with the week, journal entry count, review file, review PR link and the review
PR approval outcome; it reports FAIL if the review step or the follow-up approval fails,
and SKIPPED for a quiet week.

## CI status

The badges at the top link to the desk and weekly-review workflows:

- `desk checks` runs the five-check desk entrypoint on pull requests and on pushes to
  `main`. Its two jobs are the required checks: `pinned release + desk checks` and
  `gate, block and journal preflight`.
- `weekly review` runs the scheduled or manually dispatched review generation. It is not a
  required check.
- `README badges` checks that the badge URLs in this README return SVG images and runs
  the checker's own offline tests (`tools/test_badges.py`). It runs on every pull request
  (a required check must report on every PR, not only README changes), on `main` when the
  README or badge tooling changes, and weekly. A preflight test fails if any required
  workflow stops running on every pull request, for example by regaining a `pull_request`
  path filter.
- `branch protection contract` compares the required checks, `strict` and `enforce_admins`
  on `main` with the job names in the desk-check and badge workflows and writes its PASS or
  FAIL verdict and the differing names to the job summary. It needs a read-only
  Administration token; see below.

The desk-check jobs, the weekly review and the branch-protection contract write a summary
to the run page; the desk checks name the failing check and its output tail when something
goes wrong.

`main` requires three checks on every pull request — both desk-check jobs and
`README badge URLs` — and requires the branch to be up to date before merging;
administrators are subject to the same rule. The repository is
public because GitHub Free does not offer branch protection or rulesets for private
repositories. The badge shows the latest `main` run; the pull request's own checks are on
the PR.

### Branch-protection token

The default `GITHUB_TOKEN` cannot read classic branch protection. Create a fine-grained
PAT scoped to this repository with **Administration: Read-only**, then store it as an
Actions secret:

```bash
gh secret set BRANCH_PROTECTION_TOKEN --repo bluke350/hypergrok-desk
```

`trading-desk/tools/assert_required_checks.py` uses it to assert the required checks on
`main` (`strict` and `enforce_admins` included) against the job names in
`.github/workflows/desk-checks.yml` and `.github/workflows/badge-check.yml`. Until the
secret exists, the workflow skips the live comparison with a warning.

## Exchange approval gate

No API wallet key may be provisioned until the runtime's own approval control is shown to
cover SDK calls, scripts and direct HTTP `/exchange`. `tools/gate_check.py` enforces that:

```bash
python3 tools/gate_check.py            # verdict: verified | unverified | incident
python3 tools/gate_check.py --json
```

It returns non-zero unless `approval-gate.md` records a verified gate covering all three
routes, so it can gate key provisioning. It also fails if key material appears in the desk
folder or the environment, and reports the Claude Code hook as a backstop, not as coverage.
Recording is explicit and refuses to call a claim verified unless you assert it:

```bash
python3 tools/gate_check.py --record --runtime "Grok Bot" \
  --control "Settings > General > Auto-review: Ask first for financial actions and /exchange" \
  --covers sdk,script,http --evidence "readback 2026-12-10, rule listed for exchange writes" \
  --confirm-verified
```

Without `--confirm-verified` the record is stored as `declared` and the desk stays
research-only. This tool cannot read another product's settings; it records what you checked
and refuses to grant itself permission.

## Moving the desk

```bash
python3 tools/package_desk.py                       # dist/desk-<UTC>.tar.gz
python3 tools/package_desk.py --verify dist/desk-<UTC>.tar.gz
```

The bundle holds the desk folder, `release-pin.json` (tag, commit, clone command), a
SHA-256 `MANIFEST.sha256` and `RESTORE.md`. The checkout is not bundled: it is reproducible
from the pin, and `--verify` re-hashes every file and checks the required desk files.

## Journal queries

```bash
python3 tools/journal_query.py --counts
python3 tools/journal_query.py --type pass
python3 tools/journal_query.py --type limits --since 2026-12-01
python3 tools/journal_query.py --weekly                    # ISO week review
python3 tools/journal_query.py --week 2026-W50
python3 tools/journal_query.py --trade HG-20261210-01
python3 tools/journal_query.py --markdown > reviews/2026-W50.md
```

Reads the append-only journal and groups entries into `pass`, `limits`, `incident` and
`setup`. The weekly view groups by ISO week and, per trade id, lists the lifecycle stages
the journal evidences plus the Trade Reviewer's `process:` and `outcome:` fields; missing
stages and ungraded trades are named as missing, never inferred. `--markdown` renders the
same review as a report for the Trade Reviewer under `reviews/`. `--json` for scripts.
Read-only: it never writes an entry.

## Desk files

| File | What it is |
| --- | --- |
| `desk.md` | desk record: release, engagement level, verified seats and chat ids |
| `risk-limits.md` | limits written with the user; only the user changes it |
| `manual-cards.md` | byte-exact profile and System prompt for each of the seven seats |
| `briefs/`, `research/`, `strategies/`, `data/`, `watch/`, `proposals/` | working material |
| `journal/` | append-only desk diary, `journal/incidents/` for incidents |
| `reviews/` | weekly review reports rendered by `tools/journal_query.py --markdown` |
| `passes/` | labelled role-pass transcripts from `tools/role_pass.py` |
| `approval-gate.md` | recorded exchange approval coverage; absent or unverified means no key |
| `dist/` | packaged bundles from `tools/package_desk.py` |
| `paper_desk/` | local paper-trading engine, limit orders, journal API and terminal UI |
| `tests/` | offline paper-engine tests, also run by `tools/check_all.py` |
| `tools/` | runner, verifier, gate check, journal query, packager and CI checks; not part of the pinned release |

## Desk agent & exit guards

- `paper_desk/desk_agent.py` runs in-process every 60s (status: `data/desk-agent.json`). It only wakes a stalled auto loop and disables copy mode after 20min of sustained copy-feed errors; it never increases risk, enables auto/copy, or places orders.
- `paper_desk/scout_agent.py` runs in-process every 60s (status: `data/scout-agent.json`, surfaced read-only as `scout_agent` in `/api/state`). It scans the public universe for top movers, volume leaders, funding extremes, fresh EMA crosses on the top findings (1m/5m/15m) and new listings, excluding held/cooling coins. Advisory only: it never places orders or changes auto/copy config.
- 2-slot backtest (`tools/backtest_slots.py`, 72h on a shared $100 account): 1 slot net -$86.90 (1058 trades, $79.06 fees) vs 2 slots net -$92.46 (1398 trades, $84.18 fees) — both deeply negative and 2 slots worse, so live stays at 1 slot. Bar-close ticking makes sim turnover an upper bound vs the live 10s loop.
- Copied positions are never auto-flipped by EMA — only stop/take or the source wallet's exit closes them.
- Flip backtest (72h, 8 coins): trend-confirm+min-hold was worse than the current signal-cross flip on the live breakout pick, so the signal-cross rule was kept. Churn remains an agent recommendation, not an automatic change.
- The auto desk scans all three intervals every tick: the selected interval owns exits/brackets/sizing, and fresh crosses on the other two are also eligible entries. Cooldowns are per-symbol.

Autotuner (report-only): `python3 tools/autotune.py --days 2` replays the live desk rules over fetched public candles and ranks one-factor variants (deploy fraction, risk backstop, stop/take multipliers, cooldown, trend confirmation) against the live baseline. It never writes desk config — winners are for a human to judge. 1-day smoke (10 coins): every variant net-negative on a choppy day (baseline -$46.66/422 trades); 20-bar cooldown was least-bad (-$34.16, lowest drawdown). Rows under 30 trades are flagged underpowered/overfit-prone.
