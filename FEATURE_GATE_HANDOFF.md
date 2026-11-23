# FEATURE_GATE_HANDOFF.md — incremental handoff

**Task:** measure the live BUY-gate damage caused by `disabled_features.json`
and install an interlock in `evolution.py` that refuses a disable list which
would leave the live-tradable universe with ZERO viable BUY entries.

**Repo:** `/Users/amandaai/.openclaw/workspace/trading_bot` (git, branch `main`)
**Started:** 2026-11-23 02:33 GMT
**Commit at start:** `73a0632` (15 commits ahead of origin/main — NEVER PUSH)
**Venv:** `./venv/bin/python3`

---

## DONE

- [x] Repo oriented: HEAD `73a0632`, working tree has runtime artifacts
      modified (evolution.json, disabled_features.json, symbol_position.json,
      time_blocklist.json, auto_blacklist.json, position_state.json,
      v7_journal.json) + untracked scratch scripts from earlier work. NONE of
      these are to be committed.
- [x] Broker book confirmed LIVE and readable:
      `learning.load_trades()` → 223 rows, all `source == "broker_ledger"`,
      all closed, `LAST_LEDGER.ok == True`,
      realised P&L **+$39,175.77**, 1,879 fills, journal join 88/223 rows
      carry a journal signal, 70/223 carry reasons.
      => the BROKER artifact is available; no journal fallback needed for the
      measurement artifact.
- [x] Read the live gate: `auto_trade.py:2616-2623` skips a BUY when **ANY**
      of `analysis["reasons"]` is in `disabled_features()`. One disabled
      reason kills the whole entry (reasons co-occur).
- [x] Read `evolution.py:571-634` (`detect_disabled_features`) and
      `evolution.py:736-748` (`run_evolution` -> the four tuning writes).
- [x] Read `evolution.py` degradation path (`_save_tuning` refuses to write
      when `truth["broker"]` is False) — the new interlock must sit BELOW
      that and must not touch the other three artifacts on refusal.
- [x] Read the universe derivation in `auto_trade.py:385-406`
      (`SYMBOL_BLACKLIST`, `ALL_SYMBOLS`) and `get_auto_blacklist()`
      (`auto_trade.py:1068`).

## LEFT / IN PROGRESS

- [ ] Deliverable 2: `FEATURE_GATE_REPORT.md` — measured tables
      (live-tradable universe; per-reason n/wins/WR; surviving-entry
      fraction for current / previous / empty list; symbols left with zero
      viable entries).
- [ ] Deliverable 3: the interlock in `evolution.py`.
- [ ] Deliverable 5: `test_feature_gate_guard.py`.
- [ ] Deliverable 6: restart + PID/epoch/md5 proof.
- [ ] Deliverable 7: commit only evolution.py, test_feature_gate_guard.py,
      FEATURE_GATE_HANDOFF.md, FEATURE_GATE_REPORT.md.

## GUARDRAILS (must not change)

- the 35% win-rate cut, the `>= 10` observation floor
- which reasons are currently disabled — `["Trend: BULL", "Trend: UP",
  "RSI oversold"]` stays on disk as-is (that decision belongs to the user)
- `auto_trade.py` gate semantics, the blacklist, Kelly sizing, the confidence
  gate, the raw-journal write path (`learning.record_trade` / `save_journal`)
- no cron job, no order
- no runtime artifact committed; no push

---

# INCREMENTAL UPDATE — 2026-11-23 05:45 GMT (recovery child)

The previous child (session `agent:main:subagent:1cf67059-253c-4067-86b2-01f865920797`)
died with an empty result. Its on-disk work survived and is the starting
point of this run. HEAD is still `73a0632`; the working tree still carries
only runtime artifacts as modifications, so **no half-applied delta exists**.

## DONE (this run)

- [x] Recovery orientation: re-read the committed `evolution.py` (CLEAN, no
      interlock — verified with `git status` + `git diff`), the untracked
      draft `evolution_feature_gate_draft.py` (48 KB, full copy of
      `evolution.py` + the guard), and the draft↔`evolution.py` diff
      (553 lines: `write=False` flags on the three other tuning writers,
      `detect_disabled_features(truth, candidates, guard)`,
      `_candidate_disabled_features()`, `live_tradable_universe()`,
      `surviving_entry_fraction()`, `feature_gate_guard()`,
      `_previous_disabled_list()`, `_refused_features_artifact()`,
      `_log_interlock_refusal()`, and the `run_evolution()` interlock block).
- [x] Re-verified the live BUY gate (`auto_trade.py:2616-2623`: ANY reason
      in `disabled_features()` skips the whole BUY) and the universe chain
      (`ALL_SYMBOLS` minus `SYMBOL_BLACKLIST`, minus `get_auto_blacklist()`,
      minus the `SYMBOL_WHITELIST` filter).
- [x] Re-verified the broker book is live and readable:
      `learning.load_trades()` → 223 rows, all `source == "broker_ledger"`,
      70 rows carry `reasons` (the broker ledger does not own reasons --
      they are joined from the journal at load time, but the ROW SET and
      every P&L/win number is the broker's).
- [x] **Deliverable 2 — `FEATURE_GATE_REPORT.md` written.** Measured
      tables: the live-tradable universe, the per-reason n/wins/WR, the
      surviving-entry fraction for the current / previous / empty lists,
      and the symbols left with zero viable entries.
- [x] **Deliverable 3 — the interlock is LANDED in `evolution.py`.** Ported
      from the draft and adapted: the population is the BROKER-TRUTH book
      (deduplicated to entries on `(symbol, entry_timestamp)`, broker rows
      only, reasons-bearing rows only), not the journal. Threshold is
      EXACTLY zero. On refusal the previous list stays on disk, the
      refusal is written to `evolution.json` AND to the artifact, the
      other three tuning artifacts are computed with `write=False` and
      never written, and no error path can crash the pass.
- [x] **Deliverable 4 — `test_feature_gate_guard.py` written** (26 tests,
      all offline/synthetic).
- [x] **Deliverable 5 — full suite green:** `199 passed, 7 subtests
      passed` (`venv/bin/python3 -m pytest -q`, 13.63s). The +26 are the
      new interlock tests; nothing regressed.
- [x] **Deliverable 6 — the bot is restarted and PROVEN.** Method: the
      repo's established one, `launchctl kickstart -k
      gui/501/ai.nova.trading-bot` (a restart of the running job; **no
      plist, schedule, cron or scheduler was modified**).

      ```
      OLD PID    : 2240    started Mon Nov 23 02:15:38 2026   epoch 1795400138
      restart    : launchctl kickstart -k gui/501/ai.nova.trading-bot
      NEW PID    : 27029   started Mon Nov 23 06:10:45 2026   epoch 1795414245

      evolution.py mtime : 1795414059  (2026-11-23 06:07:39 GMT)
      auto_trade.py mtime: 1795395316  (2026-11-23 00:15:16 GMT)
      learning.py   mtime: 1795399900  (2026-11-23 01:18:20 GMT)
      NEW PID start epoch: 1795414245  (2026-11-23 06:10:45 GMT)

      PROOF: 1795414245 > 1795414059   (PID start time > evolution.py mtime)  ✅
      PROOF: 1795414245 > 1795399900   (PID start time > learning.py   mtime)  ✅
      OLD PID 2240: gone ✅
      ```

      **`trades.err.log` — byte-identical before and after (zero stderr):**
      ```
      before : mtime 1792849324  size 24065  md5 d0824e9eeb499326f02f019141a719da
      after  : mtime 1792849324  size 24065  md5 d0824e9eeb499326f02f019141a719da
      ```
      Unchanged since Oct 24 — the restart produced **zero** stderr.

      **`trade_journal.json` — byte-identical:**
      ```
      before : mtime 1795198407  size 77569  md5 3e57f7e7125a09067c9259c31cf94668
      after  : mtime 1795198407  size 77569  md5 3e57f7e7125a09067c9259c31cf94668
      ```

      The new process is healthy (`trades.log`: "🚀 Starting V9 Trading
      Loop", market closed → sleeping; no exception on stderr).

## MEASURED (from the broker-truth book — see FEATURE_GATE_REPORT.md)

- Live-tradable universe = **3 symbols: ABBV, QQQ, SLV**
  (19 `ALL_SYMBOLS` − 22 broker-blacklisted − the 9-name whitelist).
- Broker book: 223 rows, all `broker_ledger`, all closed, +$39,175.77.
  39 rows in the live universe → **24 distinct entries** → **8 scorable**
  (carry a `reasons` attribution).
- Surviving-entry fraction (broker-truth scorable population):
  - CURRENT `["Trend: BULL","Trend: UP","RSI oversold"]` → **1/8 = 12.5%**
  - PREVIOUS `["Trend: UP"]` → 8/8 = 100.0%
  - EMPTY `[]` → 8/8 = 100.0%
- Journal cross-check (12 BUY rows in the live universe) reproduces the
  earlier headline: CURRENT → **1/12 = 8.3%**.
- **Zero-viable symbols under CURRENT: ABBV and SLV** (2 of 3).

## LEFT / IN PROGRESS (this run)

- [x] Deliverable 6: restart + PID/epoch/md5 proof — DONE (see above).
- [x] Deliverable 7: commit only the four own files — DONE.

## STILL OPEN (deliberately NOT done — the user's call)

- **The disable list on disk is UNCHANGED**:
  `["Trend: BULL", "Trend: UP", "RSI oversold"]`. Which reasons are
  disabled is the user's decision; the interlock does not touch it.
- **The near-halt is NOT fixed, only recorded.** 1 of 8 scorable
  live-tradable entries survive (12.5%) and ABBV + SLV have ZERO viable
  entries. The interlock's threshold is EXACTLY zero by design, so a
  near-halt is recorded, not refused. Tightening the threshold, or
  re-examining the three disabled reasons, is the user's call.
- `evolution_feature_gate_draft.py` is left UNTRACKED on purpose (it was
  the working draft; `evolution.py` is the landed version).

## COMMIT HASH

- **Code + tests + docs: `535cc6f` — "trading bot: refuse a disable list
  that would zero the live BUY gate"** (files: `evolution.py`,
  `test_feature_gate_guard.py`, `FEATURE_GATE_REPORT.md`,
  `FEATURE_GATE_HANDOFF.md`).
- This docs-only commit (recording the hash) follows it.
- **NOT PUSHED.** The branch is 16 commits ahead of `origin/main`; pushing
  is the user's call.
- Runtime JSON artifacts (evolution.json, disabled_features.json,
  symbol_position.json, time_blocklist.json, auto_blacklist.json,
  position_state.json, v7_journal.json, earnings_sentiment.json) are
  modified in the working tree and were NOT committed.
- `evolution_feature_gate_draft.py` is left UNTRACKED on purpose.
