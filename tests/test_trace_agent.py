import json
from datetime import datetime, timedelta, timezone

import pytest

from aiops_common.envelope import IdGen, to_iso
from trace_agent.adapter import MockTraceAdapter
from trace_agent.agent import TraceAgent
from trace_agent.baseline import BaselineSettings
from trace_agent.detector import LatencyTracker
from trace_agent.evidence import TraceCardBuilder
from trace_agent.store import SQLiteEvidenceStore


START = datetime(2026, 11, 12, tzinfo=timezone.utc)
ORDER = "ts-order-service"
PAYMENT = "ts-payment-service"
DATABASE = "ts-payment-mysql"


def make_settings():
    return BaselineSettings.model_validate({
        "version": "agent-test-v1",
        "policy": {
            "min_sample_count": 5, "p95_ratio_threshold": 2.0,
            "persistence_windows": 2,
        },
        "baselines": [{
            "caller": caller, "callee": callee, "baseline_ready": True,
            "p95_ms": 100, "p99_ms": 150, "median_ms": 50, "mad_ms": 5,
        } for caller, callee in [(ORDER, PAYMENT), (PAYMENT, DATABASE)]],
    })


def write_source(path):
    rows = []
    for window in range(3):
        for request in range(5):
            start = START + timedelta(minutes=window, seconds=request)
            trace_id = f"{window * 5 + request + 1:032x}"
            for number, service, duration, offset in [
                (1, ORDER, 900, 0), (2, PAYMENT, 620 + request * 5, 20),
                (3, DATABASE, 510 + request * 5, 40),
            ]:
                rows.append({
                    "trace_id": trace_id, "span_id": f"{number:016x}",
                    "parent_span_id": None if number == 1 else f"{number - 1:016x}",
                    "service_name": service, "operation": "test",
                    "start_time": to_iso(start + timedelta(milliseconds=offset)),
                    "duration_ms": duration, "status": "OK", "attributes": {},
                })
    path.write_text(json.dumps(rows), encoding="utf-8")


class CountingSource:
    def __init__(self, path):
        self.adapter = MockTraceAdapter(path)
        self.calls = 0

    def load_spans(self):
        self.calls += 1
        return self.adapter.load_spans()


def setup_agent(tmp_path, store=None):
    path = tmp_path / "spans.json"
    write_source(path)
    source = CountingSource(path)
    builder = TraceCardBuilder(IdGen("trace", tmp_path / "ids.json"),
                               clock=lambda: START + timedelta(minutes=10))
    if store is None:
        store = SQLiteEvidenceStore(tmp_path / "evidence.sqlite3")
    agent = TraceAgent(source, make_settings(), builder, store)
    return agent, source, builder, store


def run_window(agent, number):
    start = START + timedelta(minutes=number)
    return agent.process_window(start, start + timedelta(minutes=1))


def test_full_pipeline_stores_confirmed_ev12(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    first = run_window(agent, 0)
    assert [s.sample_count for s in first.stats] == [5, 5]
    assert first.cards == ()
    second = run_window(agent, 1)
    assert len(second.cards) == 2
    assert all(r.event == "latency_started" for r in second.detections)
    assert all(card["evidence"][0]["ev_code"] == "EV-12" for card in second.cards)
    assert len(store.get_evidence(ORDER, START, START + timedelta(minutes=2))) == 1
    assert len(store.get_evidence(PAYMENT, START, START + timedelta(minutes=2))) == 1
    assert run_window(agent, 2).cards == ()


def test_completed_window_replay_emits_nothing_and_does_not_read_source(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    run_window(agent, 1)
    calls = source.calls
    replay = run_window(agent, 1)
    assert replay.duplicate_window is True
    assert replay.cards == replay.detections == ()
    assert source.calls == calls
    assert run_window(agent, 2).cards == ()


def test_source_failure_does_not_consume_confirmation_state(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    path = source.adapter.path
    original = path.read_text(encoding="utf-8")
    path.write_text("invalid json", encoding="utf-8")
    with pytest.raises(ValueError):
        run_window(agent, 1)
    path.write_text(original, encoding="utf-8")
    assert len(run_window(agent, 1).cards) == 2


def test_builder_failure_does_not_commit_tracker_or_partial_cards(tmp_path, monkeypatch):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    original = builder.build_detection
    calls = 0

    def fail_second(detection):
        nonlocal calls
        if detection.event == "latency_started":
            calls += 1
            if calls == 2:
                raise ValueError("temporary builder failure")
        return original(detection)

    monkeypatch.setattr(builder, "build_detection", fail_second)
    with pytest.raises(ValueError, match="builder"):
        run_window(agent, 1)
    assert store.get_evidence(ORDER, START, START + timedelta(minutes=2)) == []
    monkeypatch.setattr(builder, "build_detection", original)
    assert len(run_window(agent, 1).cards) == 2


class FailOnceStore(SQLiteEvidenceStore):
    def __init__(self, path):
        super().__init__(path)
        self.calls = 0

    def save_card(self, card):
        self.calls += 1
        result = super().save_card(card)
        if self.calls == 2:
            raise OSError("simulated failure after commit")
        return result


def test_partial_save_retry_reuses_cards_and_commits_state_once(tmp_path):
    store = FailOnceStore(tmp_path / "evidence.sqlite3")
    agent, source, builder, store = setup_agent(tmp_path, store=store)
    run_window(agent, 0)
    with pytest.raises(OSError):
        run_window(agent, 1)
    with pytest.raises(RuntimeError, match="먼저"):
        run_window(agent, 2)
    calls = source.calls
    recovered = run_window(agent, 1)
    assert source.calls == calls
    assert [card["evidence"][0]["id"] for card in recovered.cards] == ["tr-ev-1", "tr-ev-2"]
    assert len(store.get_evidence(ORDER, START, START + timedelta(minutes=3))) == 1
    assert len(store.get_evidence(PAYMENT, START, START + timedelta(minutes=3))) == 1
    assert run_window(agent, 2).cards == ()


def test_empty_window_does_not_count_as_confirmation(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    path = source.adapter.path
    original = path.read_text(encoding="utf-8")
    path.write_text("[]", encoding="utf-8")
    empty = run_window(agent, 1)
    assert empty.stats == empty.detections == empty.cards == ()
    path.write_text(original, encoding="utf-8")
    third = run_window(agent, 2)
    assert third.cards == ()
    assert all(r.consecutive_windows == 1 for r in third.detections)


@pytest.mark.parametrize("case", ["past", "overlap", "width", "naive", "submillisecond"])
def test_invalid_window_does_not_affect_next_valid_window(tmp_path, case):
    agent, source, builder, store = setup_agent(tmp_path)
    run_window(agent, 0)
    invalid = {
        "past": (START - timedelta(minutes=1), START),
        "overlap": (START + timedelta(seconds=30), START + timedelta(seconds=90)),
        "width": (START + timedelta(seconds=60), START + timedelta(seconds=90)),
        "naive": (START.replace(tzinfo=None), START + timedelta(minutes=1)),
        "submillisecond": (START + timedelta(microseconds=1), START + timedelta(minutes=1)),
    }[case]
    with pytest.raises(ValueError):
        agent.process_window(*invalid)
    assert len(run_window(agent, 1).cards) == 2


def test_fork_does_not_change_original_tracker(tmp_path):
    agent, source, builder, store = setup_agent(tmp_path)
    first = run_window(agent, 0).stats[0]
    second = run_window(agent, 1).stats[0]
    tracker = LatencyTracker(make_settings())
    tracker.update(first)
    copied = tracker.fork()
    assert copied.update(second).event == "latency_started"
    assert tracker.update(second).event == "latency_started"