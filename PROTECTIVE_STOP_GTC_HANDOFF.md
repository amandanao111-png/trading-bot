# Protective Stop — GTC Overnight Coverage Handoff

Date: 2026-11-23
Repo: /Users/amandaai/.openclaw/workspace/trading_bot (branch `main`, base HEAD `b6b7d1a`)
Agent: subagent (broker-side protective stop lifecycle + GTC switch)

## Why this task exists

The broker-side protective stop for ABBV is a **DAY** order, so it expires at
tonight's close (21:00 UTC). The bot does not help overnight either: after the
close it logs "Sleeping until next market open check" and runs no exit checks
until the next open, and there is no EOD flatten. Between 21:00 UTC and the
next open there was **ZERO** protection on ABBV.

Additionally `rearm_protective_stop()` hard-coded `time_in_force="day"`, so a
re-armed stop inherited the same one-session lifetime.

## Task breakdown

1. **PART 1** — stale-stop guard on BUY entries (code only).
2. **PART 2** — GTC support + time-in-force preservation on re-arm (code only).
3. **PART 3** — switch the ONE live ABBV stop from DAY to GTC (broker action).

---

## DONE

- [x] Handoff file created before long work.
- [ ] PART 1 — stale-stop guard on BUY entries.
- [ ] PART 2 — GTC support + TIF preservation.
- [ ] PART 3 — live stop switched to GTC.
- [ ] Offline tests added + full suite green.
- [ ] Committed (conventional message), NOT pushed.

## LEFT

- _(updated as work proceeds)_

## COMMIT HASH

- _(filled in after the commit)_

## BROKER ACTIONS

- _(filled in as broker steps are executed)_

---
