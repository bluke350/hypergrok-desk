# Seat-creation checklist (Grok Bot)

Use this with `manual-cards.md`. Each card is generated from the pinned tag bytes, so the
text is exact; the risk is in transcription, so verify rather than trust.

Work one seat at a time. Do not create a Bot from memory of a card you read earlier.

## Before you start

- [ ] Desk record open at `desk.md`.
- [ ] `manual-cards.md` open at the card for the seat you are creating.
- [ ] Mascot ready: `../hypergrok/assets/mascot.jpg`.
- [ ] You know which skills belong to this seat (listed on its card).

## For each of the seven seats

Order: Desk Lead, Market Analyst, Research Analyst, Strategist, Risk Manager, Execution
Trader, Trade Reviewer.

1. **Create the Bot.**
   - [ ] Name: copy from the card's **Name** field.
   - [ ] Job: copy from the card's **Job** field.
   - [ ] Description: copy the card's **Description** verbatim. No paraphrasing, no shortening.
   - [ ] Avatar: the desk mascot.
2. **Deliver the standing instructions.**
   - [ ] Send the card's standing-instructions line, then the complete **System prompt** in
         the same first message. Do not split it across messages or summarise it.
   - [ ] Ask it to confirm it has read them and to state its job in one sentence.
3. **Verify the profile.**
   - [ ] Native Name matches the card exactly.
   - [ ] Native Job matches exactly.
   - [ ] Native Description matches exactly, including punctuation.
   - [ ] The Bot's one-sentence job answer does not contradict the card.
4. **Verify the instructions.**
   - [ ] Preferred: the complete stored System prompt is readable back and matches the card.
   - [ ] Otherwise record `delivery-and-pointer`: you have the exact delivered message, the
         Bot's acknowledgement that it follows the pinned agent file, and the local file hashes
         to the tagged bytes. Note the limitation: this proves delivery and the target, not
         byte-identical persistent memory.
   - [ ] Never accept a matching name, summary or file path as instruction evidence.
5. **Record it.**
   - [ ] Native Bot ID into `desk.md` under `bot ids`.
   - [ ] Proof method (`stored-exact` or `delivery-and-pointer`) beside it.
   - [ ] Seat status changed from pending only when both profile and instruction checks pass.

## Seat-specific notes

| Seat | Skills on the card | Watch for |
| --- | --- | --- |
| Desk Lead | operating model, trade lifecycle, monitoring, setup, api reference | It must not claim it can send orders |
| Market Analyst | market data, websocket, api reference, operating model | Numbers need network, source and UTC time |
| Research Analyst | operating model, trade lifecycle, market data, api reference | Tiers: verified / reported / claimed / inferred |
| Strategist | strategy lab, operating model, market data, api reference, websocket | It ships no strategies of its own |
| Risk Manager | risk limits, trade lifecycle, monitoring, account, market data, api reference | It can refuse; a missing stop is a reject |
| Execution Trader | execution protocol, trade lifecycle, incident response, orders, positions, account, market data, setup, api reference | The only writer; no ticket and gate means no send |
| Trade Reviewer | post-trade review, incident response, operating model, account, market data, api reference | Stays off the floor; process graded separately from outcome |

## Then the Trading Floor

- [ ] Create one private group named **Trading Floor**.
- [ ] Add exactly six: Desk Lead, Market Analyst, Research Analyst, Strategist, Risk Manager,
      Execution Trader. The Trade Reviewer stays in DM.
- [ ] Read membership back and confirm those six IDs.
- [ ] Record the group ID and the six member IDs in `desk.md`.
- [ ] Post the welcome message from `SETUP.md` section 6.
- [ ] Reuse an existing group only if its ID is already selected for this desk and readback
      confirms exactly those members; the name alone is not evidence.

## Afterwards

- [ ] Export the native Bots and skills, then run:

  ```bash
  python3 tools/verify_native.py --native-json export.json
  ```

- [ ] All 7 Bots should report `exact` or `delivery-and-pointer`; all 17 skills `match` or
      `pointer`. Anything else is `mismatch` and fails native readiness.
- [ ] Record the gate: `approval-gate-runbook.md`. Until it is verified, the Execution Trader
      pass stays blocked and no API wallet key is provisioned.
