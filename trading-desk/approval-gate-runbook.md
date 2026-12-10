# Recording the exchange approval gate (Grok Bot)

The desk may hold an API wallet key only after the runtime's own approval control is shown
to cover exchange writes. Chat approval, a Bot message, or a command-matching hook does not
count. This takes about five minutes and sends nothing.

## 1. Open the control

Grok Bot → **Settings → General → Auto-review**. You are looking for a rule that pauses for
your confirmation before financial actions and before anything that calls the Hyperliquid
exchange endpoint.

## 2. Add the rule

Create an **Ask first** rule covering exchange writes. It must catch all three routes,
because the desk can reach the exchange any of these ways:

| Route | What it looks like |
| --- | --- |
| SDK call | Python or TypeScript constructing `Exchange(...)` and calling `order`, `cancel`, `modify_order`, `update_leverage`, `twap_order`, `schedule_cancel` |
| Script | `python3 scripts/...` that imports the SDK, including a path after a literal `cd` |
| Direct HTTP | `curl`/`requests` POST to `https://api.hyperliquid.xyz/exchange` (mainnet or testnet host) |

Name the rule something you will recognise later, for example
`Ask first: Hyperliquid exchange writes`.

## 3. Prove coverage without sending

Use only a supported settings readback or a non-sending approval preview. Do **not** submit a
live order, not even a tiny one, and do not enable anything that would let a test order
through.

- Readback: the rule is listed, enabled, and its scope names financial actions and the
  exchange endpoint.
- Preview: the runtime shows you the approval prompt for a matching action without
  executing it.

Note what you actually saw, where, and at what UTC time. If a route is not covered, the desk
stays research-only; name the route and stop.

## 4. Record it

Only after step 3:

```bash
python3 tools/gate_check.py --record \
  --runtime "Grok Bot" \
  --control "Settings > General > Auto-review: Ask first for financial actions and Hyperliquid exchange writes" \
  --covers sdk,script,http \
  --evidence "readback 2026-12-10 09:00 UTC: rule enabled; SDK, script and /exchange all listed" \
  --confirm-verified
```

Then confirm the desk will allow a key at all:

```bash
python3 tools/gate_check.py        # must print verdict: verified
```

Without `--confirm-verified` the record is stored as `declared` and the gate still returns
`unverified`. That is deliberate: a declaration is not evidence.

## 5. What the gate does not do

- It does not read Grok Bot's settings for you; it records what you checked.
- It does not bind an approval to a ticket id. The desk's ticket process still applies.
- It does not authorise a key by itself. Provision the API wallet only after the gate is
  `verified`, and never paste a key into chat.

If coverage cannot be established, leave `approval-gate.md` unverified. The desk remains
research-only, Execution Trader passes are blocked, and no key is provisioned.
