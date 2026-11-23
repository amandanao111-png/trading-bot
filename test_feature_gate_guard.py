#!/usr/bin/env python3
"""test_feature_gate_guard.py — the feature-gate interlock in evolution.py.

2026-11-23 (FEATURE_GATE_REPORT.md). `disabled_features.json` is not a
tuning table -- it is the LIVE BUY GATE (`auto_trade.py:2616-2623` skips
a BUY when ANY of the entry's reasons is in `disabled_features()`).

The reason list is a VETO list, and reasons co-occur: one weak reason
vetoes an entry whose other reasons are fine. Measured on the live
broker book, the list on disk (`["Trend: BULL", "Trend: UP", "RSI
oversold"]`) leaves 1 of 8 scorable live-tradable entries viable
(12.5%), and leaves 2 of the 3 live-tradable symbols (ABBV, SLV) with
NO viable entry at all.

So `evolution.py` now carries an INTERLOCK: a candidate disable list
that would leave the live-tradable universe with EXACTLY ZERO surviving
BUY entries is REFUSED -- the previous list stays on disk and the
refusal is recorded loudly in `evolution.json` and in the artifact.

These tests are OFFLINE: the universe, the entry population and the
broker book are SYNTHETIC fixtures, the live Alpaca API is never called,
and every file the module writes is redirected into a tmp dir.

Run:
    venv/bin/python3 -m pytest test_feature_gate_guard.py -q
"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.environ.setdefault("ALPACA_API_KEY", "test-key")
os.environ.setdefault("ALPACA_API_SECRET", "test-secret")

import learning      # noqa: E402
import evolution     # noqa: E402


# --------------------------------------------------------------------------
# fixtures / helpers
# --------------------------------------------------------------------------
UNIVERSE = ["ABBV", "QQQ", "SLV"]


def broker_entry(symbol, reasons, entry_ts="2026-11-20T15:00:00Z", pnl=-100.0):
    """One broker-truth ENTRY (the unit the gate's veto applies to)."""
    return {
        "symbol": symbol,
        "qty": 10.0,
        "pnl": pnl,
        "closed": True,
        "source": evolution.TRUTH_BROKER,
        "entry_timestamp": entry_ts,
        "exit_timestamp": entry_ts,
        "reasons": list(reasons),
    }


def losing_trades(count=12, reason="Trend: BULL", symbol="QQQ"):
    """`count` distinct losing entries that all carry `reason`.

    Twelve observations is what it takes for the reason to become a
    CANDIDATE (WR < 35% AND n >= 10) -- below that the candidate list is
    empty and there is nothing for the interlock to refuse.
    """
    return [broker_entry(symbol, [reason],
                         entry_ts=f"2026-11-20T15:{i:02d}:00Z", pnl=-100.0)
            for i in range(count)]


def broker_order(symbol, reasons, entry_ts="2026-11-20T15:00:00Z", pnl=-100.0):
    """One broker exit ORDER (an entry can be closed by several)."""
    row = broker_entry(symbol, reasons, entry_ts, pnl)
    row["exit_timestamp"] = "2026-11-20T16:00:00Z"
    return row


def make_truth(trades, broker=True, source=None):
    """A `load_truth()`-shaped dict."""
    return {
        "source": source or (evolution.TRUTH_BROKER if broker
                              else evolution.TRUTH_JOURNAL),
        "broker": broker,
        "trades": list(trades),
        "stats": {},
        "diagnostics": {},
    }


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Point every file evolution.py writes at a temp dir."""
    paths = {
        "confidence": tmp_path / "symbol_confidence.json",
        "position": tmp_path / "symbol_position.json",
        "time": tmp_path / "time_blocklist.json",
        "features": tmp_path / "disabled_features.json",
        "log": tmp_path / "evolution.json",
        "journal": tmp_path / "trade_journal.json",
    }
    paths["journal"].write_text("[]")
    monkeypatch.setattr(evolution, "SYMBOL_CONFIDENCE_FILE", str(paths["confidence"]))
    monkeypatch.setattr(evolution, "SYMBOL_POSITION_FILE", str(paths["position"]))
    monkeypatch.setattr(evolution, "TIME_BLOCKLIST_FILE", str(paths["time"]))
    monkeypatch.setattr(evolution, "DISABLED_FEATURES_FILE", str(paths["features"]))
    monkeypatch.setattr(evolution, "EVOLUTION_LOG", str(paths["log"]))
    monkeypatch.setattr(learning, "JOURNAL_FILE", str(paths["journal"]))
    return paths


@pytest.fixture
def universe(monkeypatch):
    """Pin the live-tradable universe -- no auto_trade import, no network."""
    monkeypatch.setattr(evolution, "live_tradable_universe", lambda: list(UNIVERSE))
    return UNIVERSE


def write_previous(paths, disabled, extra=None):
    """Put a previous disable list on disk (what a refusal must keep)."""
    payload = {"disabled": list(disabled), "feature_stats": {}, "updated": "x"}
    if extra:
        payload.update(extra)
    paths["features"].write_text(json.dumps(payload, indent=2))
    return payload


def read(path):
    return json.loads(path.read_text())


# --------------------------------------------------------------------------
# 1. a refusal KEEPS the previous list
# --------------------------------------------------------------------------
def test_refusal_keeps_the_previous_list_on_disk(monkeypatch, isolated, universe):
    """A candidate that would zero the live universe does NOT get written."""
    previous = ["Trend: UP"]
    write_previous(isolated, previous)

    truth = make_truth([
        broker_entry("QQQ", ["Trend: BULL"]),
        broker_entry("SLV", ["RSI oversold"]),
    ])
    # both entries are vetoed by the candidate -> zero survivors -> refuse
    candidates = {"disabled": ["Trend: BULL", "RSI oversold"],
                  "feature_stats": {}}

    out = evolution.detect_disabled_features(truth=truth, candidates=candidates)

    assert out["interlock"]["applied"] is False
    assert read(isolated["features"])["disabled"] == previous, \
        "the previous disable list must stay on disk"
    assert out["disabled"] == previous


def test_refusal_keeps_the_previous_list_even_when_the_candidate_is_worse(
        monkeypatch, isolated, universe):
    """The candidate is recorded, but it is NOT applied."""
    write_previous(isolated, ["Trend: UP"])
    truth = make_truth([broker_entry("QQQ", ["Trend: BULL"])])
    candidates = {"disabled": ["Trend: BULL"], "feature_stats": {}}

    evolution.detect_disabled_features(truth=truth, candidates=candidates)

    artifact = read(isolated["features"])
    assert artifact["disabled"] == ["Trend: UP"]
    assert artifact["interlock"]["applied"] is False
    assert artifact["interlock"]["candidate_disabled"] == ["Trend: BULL"]
    assert artifact["interlock"]["kept_disabled"] == ["Trend: UP"]


def test_an_applied_list_is_written(monkeypatch, isolated, universe):
    """The normal path is unchanged: a non-halting candidate IS written."""
    write_previous(isolated, ["Trend: UP"])
    truth = make_truth([
        broker_entry("QQQ", ["Trend: BULL"]),
        broker_entry("SLV", ["Trend: SIDEWAYS"]),
    ])
    candidates = {"disabled": ["Trend: BULL"], "feature_stats": {}}

    out = evolution.detect_disabled_features(truth=truth, candidates=candidates)

    assert out["interlock"]["applied"] is True
    assert read(isolated["features"])["disabled"] == ["Trend: BULL"]


# --------------------------------------------------------------------------
# 2. the refusal is RECORDED
# --------------------------------------------------------------------------
def test_refusal_is_recorded_in_evolution_json(monkeypatch, isolated, universe):
    """A refusal that is only visible in a return value is a silent refusal."""
    write_previous(isolated, ["Trend: UP"])
    truth = make_truth([
        broker_entry("QQQ", ["Trend: BULL"]),
        broker_entry("SLV", ["RSI oversold"]),
    ])
    candidates = {"disabled": ["Trend: BULL", "RSI oversold"], "feature_stats": {}}

    evolution.detect_disabled_features(truth=truth, candidates=candidates)

    log = read(isolated["log"])
    refusals = [t for t in log.get("tunings", [])
                if t.get("type") == "feature_gate_interlock_refusal"]
    assert len(refusals) == 1
    entry = refusals[0]
    assert entry["candidate_disabled"] == ["Trend: BULL", "RSI oversold"]
    assert entry["kept_disabled"] == ["Trend: UP"]
    assert entry["surviving"] == 0
    assert entry["total"] == 2
    assert "REFUSED" in entry["reason"]


def test_refusal_is_recorded_in_the_written_artifact(monkeypatch, isolated, universe):
    """The artifact itself says the list was refused, and why."""
    write_previous(isolated, ["Trend: UP"])
    truth = make_truth([broker_entry("QQQ", ["Trend: BULL"])])
    candidates = {"disabled": ["Trend: BULL"], "feature_stats": {}}

    evolution.detect_disabled_features(truth=truth, candidates=candidates)

    record = read(isolated["features"])["interlock"]
    assert record["applied"] is False
    assert record["candidate_disabled"] == ["Trend: BULL"]
    assert record["kept_disabled"] == ["Trend: UP"]
    assert record["refused_at"]
    assert "REFUSED" in record["reason"]


def test_an_applied_list_is_also_recorded(monkeypatch, isolated, universe):
    """The applied path records its score too (a near-halt must be visible)."""
    write_previous(isolated, [])
    truth = make_truth([broker_entry("QQQ", ["Trend: SIDEWAYS"])])
    candidates = {"disabled": ["Trend: BULL"], "feature_stats": {}}

    evolution.detect_disabled_features(truth=truth, candidates=candidates)

    record = read(isolated["features"])["interlock"]
    assert record["applied"] is True
    assert record["surviving"] == 1
    assert record["total"] == 1
    assert record["surviving_fraction"] == 1.0


# --------------------------------------------------------------------------
# 3. a near-halt is recorded but NOT refused
# --------------------------------------------------------------------------
def test_a_near_halt_is_recorded_but_not_refused(monkeypatch, isolated, universe):
    """ONE survivor is a near-halt, not a halt: applied, but flagged."""
    write_previous(isolated, ["Trend: UP"])
    truth = make_truth([
        broker_entry("QQQ", ["Trend: BULL"]),
        broker_entry("SLV", ["Trend: BULL"]),
        broker_entry("ABBV", ["Trend: SIDEWAYS"]),
    ])
    candidates = {"disabled": ["Trend: BULL"], "feature_stats": {}}

    out = evolution.detect_disabled_features(truth=truth, candidates=candidates)

    assert out["interlock"]["applied"] is True, "a near-halt must NOT be refused"
    assert out["interlock"]["surviving"] == 1
    assert out["interlock"]["total"] == 3
    assert out["interlock"]["near_halt"] is True
    assert read(isolated["features"])["disabled"] == ["Trend: BULL"]


def test_the_near_halt_reason_names_the_surviving_count(monkeypatch, isolated,
                                                         universe):
    """The record says how bad it is, so the operator can see it."""
    write_previous(isolated, [])
    truth = make_truth([
        broker_entry("QQQ", ["Trend: BULL"]),
        broker_entry("ABBV", ["Trend: SIDEWAYS"]),
    ])
    candidates = {"disabled": ["Trend: BULL"], "feature_stats": {}}

    out = evolution.detect_disabled_features(truth=truth, candidates=candidates)

    reason = out["interlock"]["reason"]
    assert "1/2" in reason
    assert "applied" in reason


def test_a_healthy_list_is_not_flagged_as_a_near_halt(monkeypatch, isolated,
                                                       universe):
    """Everything surviving -> applied, not near_halt."""
    write_previous(isolated, [])
    truth = make_truth([
        broker_entry("QQQ", ["Trend: SIDEWAYS"]),
        broker_entry("SLV", ["Trend: SIDEWAYS"]),
    ])
    candidates = {"disabled": ["Trend: BULL"], "feature_stats": {}}

    out = evolution.detect_disabled_features(truth=truth, candidates=candidates)

    assert out["interlock"]["applied"] is True
    assert out["interlock"]["near_halt"] is False


# --------------------------------------------------------------------------
# 4. a broker outage never disables a feature and never crashes
# --------------------------------------------------------------------------
def test_a_broker_outage_disables_nothing_and_writes_nothing(
        monkeypatch, isolated, universe):
    """On a broker outage the disable list is left exactly as it was."""
    write_previous(isolated, ["Trend: UP"])
    before = isolated["features"].read_text()
    truth = make_truth([], broker=False, source=evolution.TRUTH_JOURNAL)

    out = evolution.detect_disabled_features(truth=truth)

    assert out.get("degraded") is True
    assert out["disabled"] == []
    assert isolated["features"].read_text() == before, \
        "a broker outage must not rewrite the disable list"


def test_the_guard_survives_a_broker_outage(monkeypatch, isolated, universe):
    """`feature_gate_guard` on a degraded truth never raises."""
    truth = make_truth([], broker=False, source=evolution.TRUTH_JOURNAL)

    verdict = evolution.feature_gate_guard(["Trend: BULL"], truth=truth)

    assert verdict["applied"] is True
    assert verdict["surviving_fraction"] is None


def test_a_raising_score_does_not_crash_and_does_not_refuse(
        monkeypatch, isolated, universe):
    """An error in the score is an error path: apply the list unchanged."""
    def boom(*_args, **_kwargs):
        raise RuntimeError("score exploded")

    monkeypatch.setattr(evolution, "_broker_truth_entries", boom)
    truth = make_truth([broker_entry("QQQ", ["Trend: BULL"])])

    verdict = evolution.feature_gate_guard(["Trend: BULL"], truth=truth)

    assert verdict["applied"] is True
    assert "unchanged" in verdict["reason"]


def test_an_uncomputable_universe_does_not_refuse(monkeypatch, isolated):
    """No universe -> no behaviour change on the error path."""
    monkeypatch.setattr(evolution, "live_tradable_universe", lambda: None)
    truth = make_truth([broker_entry("QQQ", ["Trend: BULL"])])

    verdict = evolution.feature_gate_guard(["Trend: BULL"], truth=truth)

    assert verdict["applied"] is True
    assert verdict["surviving_fraction"] is None


# --------------------------------------------------------------------------
# 5. the guard never writes the other three tuning files
# --------------------------------------------------------------------------
def test_the_guard_never_writes_the_other_three_tuning_files(
        monkeypatch, isolated, universe):
    """A refusal must not touch confidence / sizing / time-block tables."""
    sentinels = {
        "confidence": '{"sentinel": "confidence"}',
        "position": '{"sentinel": "position"}',
        "time": '{"sentinel": "time"}',
    }
    for key, body in sentinels.items():
        isolated[key].write_text(body)
    write_previous(isolated, ["Trend: UP"])

    truth = make_truth(losing_trades(12))
    monkeypatch.setattr(evolution, "load_truth", lambda: truth)
    monkeypatch.setattr(learning, "load_trades", lambda: list(truth["trades"]))

    results = evolution.run_evolution(verbose=False)

    assert results["interlock_refused"] is True
    for key, body in sentinels.items():
        assert isolated[key].read_text() == body, \
            f"{key} must not be touched on a refusal"
    assert read(isolated["features"])["disabled"] == ["Trend: UP"]


def test_the_run_log_records_the_refusal(monkeypatch, isolated, universe):
    """The refusal survives in evolution.json after the run log is saved."""
    write_previous(isolated, ["Trend: UP"])
    truth = make_truth(losing_trades(12))
    monkeypatch.setattr(evolution, "load_truth", lambda: truth)
    monkeypatch.setattr(learning, "load_trades", lambda: list(truth["trades"]))

    evolution.run_evolution(verbose=False)

    log = read(isolated["log"])
    refusals = [t for t in log.get("tunings", [])
                if t.get("type") == "feature_gate_interlock_refusal"]
    assert len(refusals) == 1, "the refusal must survive the run-log save"
    assert log["runs"][-1]["interlock_refused"] is True


def test_a_normal_run_still_writes_the_other_three_tuning_files(
        monkeypatch, isolated, universe):
    """Without a refusal the pass is completely unchanged."""
    write_previous(isolated, [])
    truth = make_truth([
        broker_entry("QQQ", ["Trend: SIDEWAYS"], pnl=100.0),
        broker_entry("SLV", ["Trend: SIDEWAYS"], pnl=100.0),
    ])
    monkeypatch.setattr(evolution, "load_truth", lambda: truth)
    monkeypatch.setattr(learning, "load_trades", lambda: list(truth["trades"]))

    results = evolution.run_evolution(verbose=False)

    assert results["interlock_refused"] is False
    assert isolated["confidence"].exists()
    assert isolated["position"].exists()
    assert isolated["time"].exists()


# --------------------------------------------------------------------------
# 6. the score itself: the veto rule and the population
# --------------------------------------------------------------------------
def test_an_entry_survives_only_when_none_of_its_reasons_is_disabled():
    """The exact veto rule of auto_trade.py:2616-2623."""
    entry = {"symbol": "QQQ", "reasons": ["Trend: BULL", "Above VWAP"]}

    assert evolution._entry_survives(entry, ["Trend: UP"]) is True
    assert evolution._entry_survives(entry, ["Above VWAP"]) is False
    assert evolution._entry_survives(entry, ["Trend: BULL"]) is False
    assert evolution._entry_survives(entry, []) is True


def test_the_score_counts_entries_not_exit_orders(monkeypatch):
    """One entry closed by several exit orders is ONE entry."""
    truth = make_truth([
        broker_order("QQQ", ["Trend: BULL"], entry_ts="2026-11-20T15:00:00Z"),
        broker_order("QQQ", ["Trend: BULL"], entry_ts="2026-11-20T15:00:00Z"),
        broker_order("QQQ", ["Trend: BULL"], entry_ts="2026-11-20T15:00:00Z"),
    ])

    entries = evolution._broker_truth_entries(truth)

    assert len(entries) == 1
    assert entries[0]["symbol"] == "QQQ"
    assert entries[0]["reasons"] == ["Trend: BULL"]


def test_entries_without_reasons_are_excluded_not_assumed_to_survive(monkeypatch):
    """An entry with no reasons cannot be scored -> excluded from both sides."""
    truth = make_truth([
        broker_entry("QQQ", ["Trend: SIDEWAYS"]),
        broker_entry("SLV", []),
    ])

    entries = evolution._broker_truth_entries(truth)

    assert len(entries) == 1
    assert entries[0]["symbol"] == "QQQ"


def test_journal_fallback_rows_are_not_scored(monkeypatch):
    """Only the broker's own rows are the population."""
    row = broker_entry("QQQ", ["Trend: BULL"])
    row["source"] = evolution.TRUTH_JOURNAL
    truth = make_truth([row])

    assert evolution._broker_truth_entries(truth) == []


def test_the_score_ignores_symbols_outside_the_live_universe(monkeypatch):
    """A symbol the live path cannot trade is not part of the score."""
    entries = [
        {"symbol": "QQQ", "reasons": ["Trend: BULL"]},
        {"symbol": "TSLA", "reasons": ["Trend: BULL"]},
    ]

    score = evolution.surviving_entry_fraction(
        ["Trend: BULL"], universe=["QQQ", "SLV"], entries=entries)

    assert score["total"] == 1
    assert score["surviving"] == 0
    assert score["zero_survivors"] is True


def test_an_empty_population_cannot_be_scored(monkeypatch):
    """Nothing to score -> fraction None -> the interlock cannot refuse."""
    score = evolution.surviving_entry_fraction(
        ["Trend: BULL"], universe=["QQQ"], entries=[])

    assert score["total"] == 0
    assert score["fraction"] is None
    assert score["zero_survivors"] is False


def test_the_per_symbol_score_names_the_dead_symbols(monkeypatch):
    """The per-symbol breakdown shows WHICH symbols lost every entry."""
    entries = [
        {"symbol": "ABBV", "reasons": ["Trend: BULL"]},
        {"symbol": "SLV", "reasons": ["Trend: BULL"]},
        {"symbol": "QQQ", "reasons": ["Trend: SIDEWAYS"]},
    ]

    score = evolution.surviving_entry_fraction(
        ["Trend: BULL"], universe=["ABBV", "QQQ", "SLV"], entries=entries)

    assert score["per_symbol"]["ABBV"]["surviving"] == 0
    assert score["per_symbol"]["SLV"]["surviving"] == 0
    assert score["per_symbol"]["QQQ"]["surviving"] == 1
    assert score["surviving"] == 1
    assert score["total"] == 3


# --------------------------------------------------------------------------
# 7. the guardrails: the 35% cut and the >= 10 floor are untouched
# --------------------------------------------------------------------------
def test_the_interlock_does_not_change_the_35_percent_cut(monkeypatch, isolated,
                                                           universe):
    """The disable criteria are unchanged: WR < 35% AND n >= 10."""
    trades = []
    for i in range(10):
        trades.append(broker_entry("QQQ", ["Trend: BULL"], pnl=-100.0))
    truth = make_truth(trades)

    candidates = evolution._candidate_disabled_features(truth)

    assert "Trend: BULL" in candidates["disabled"]
    stats = candidates["feature_stats"]["Trend: BULL"]
    assert stats["total"] == 10
    assert stats["wins"] == 0


def test_a_feature_below_the_observation_floor_is_not_disabled(monkeypatch,
                                                               isolated,
                                                               universe):
    """9 observations is not 10 -- the floor is unchanged."""
    trades = [broker_entry("QQQ", ["Trend: BULL"], pnl=-100.0) for _ in range(9)]
    truth = make_truth(trades)

    candidates = evolution._candidate_disabled_features(truth)

    assert candidates["disabled"] == []
    assert "Trend: BULL" not in candidates["feature_stats"]


def test_the_current_disable_list_is_not_changed_by_the_interlock(monkeypatch,
                                                                  isolated,
                                                                  universe):
    """The list on disk stays exactly as the user left it."""
    current = ["Trend: BULL", "Trend: UP", "RSI oversold"]
    write_previous(isolated, current)
    truth = make_truth([
        broker_entry("QQQ", ["Trend: SIDEWAYS"]),
    ])
    candidates = {"disabled": current, "feature_stats": {}}

    out = evolution.detect_disabled_features(truth=truth, candidates=candidates)

    assert out["interlock"]["applied"] is True
    assert read(isolated["features"])["disabled"] == current
