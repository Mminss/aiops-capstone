from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from aiops_common.envelope import evidence, make_card, to_iso
from trace_agent.store import SQLiteEvidenceStore


START = datetime(2026, 11, 12, tzinfo=timezone.utc)
END = START + timedelta(minutes=1)
INC1 = "INC-20261112-001"
INC2 = "INC-20261112-002"


def detection(number=1, ratio=2, service="A"):
    item = evidence(f"tr-ev-{number}", "test", {
        "caller": service, "callee": "B", "p95_ms": 100 * ratio,
        "p99_ms": 100 * ratio + 50, "error_span_count": 0, "sample_count": 5,
        "baseline": {"p95_ms": 100, "p99_ms": 150, "median_ms": 50,
                     "mad_ms": 5, "source": "static_config"},
        "window": {"from": to_iso(START), "to": to_iso(END)},
        "representative_trace_id": f"trace-{number}", "metric_context": None,
    }, ev_code="EV-12")
    return make_card(
        msg_id=f"tr-msg-{number}", type="detection", source="trace",
        service=service, observed_at=END, basis="trend", evidence=[item],
        context={"p95_ratio": ratio},
    )


@pytest.fixture
def store(tmp_path):
    return SQLiteEvidenceStore(tmp_path / "trace.sqlite3")


def test_saved_card_and_evidence_survive_reopening(tmp_path):
    path = tmp_path / "trace.sqlite3"
    original = detection()
    assert SQLiteEvidenceStore(path).save_card(original) is True
    reopened = SQLiteEvidenceStore(path)
    assert reopened.get_card(original["msg_id"]) == original
    assert reopened.get_evidence("A", START, END) == original["evidence"]


def test_identical_message_is_saved_once(store):
    card = detection()
    assert store.save_card(card) is True
    reordered = dict(reversed(list(card.items())))
    assert store.save_card(reordered) is False
    assert len(store.get_evidence("A", START, END)) == 1


def test_concurrent_duplicate_saves_insert_one_record(store):
    card = detection()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(store.save_card, [card, card]))
    assert sorted(results) == [False, True]
    assert len(store.get_evidence("A", START, END)) == 1


def test_changed_payload_cannot_overwrite_same_message(store):
    store.save_card(detection())
    with pytest.raises(ValueError, match="충돌"):
        store.save_card(detection(ratio=3))
    assert store.get_card("tr-msg-1")["evidence"][0]["data"]["p95_ms"] == 200


def test_same_evidence_id_cannot_be_reused_by_another_message(store):
    store.save_card(detection(1))
    other = detection(2)
    other["evidence"][0]["id"] = "tr-ev-1"
    with pytest.raises(ValueError, match="충돌"):
        store.save_card(other)
    assert store.get_card("tr-msg-2") is None


def test_input_and_returned_objects_cannot_mutate_saved_data(store):
    card = detection()
    store.save_card(card)
    card["evidence"][0]["data"]["p95_ms"] = 999
    result = store.get_evidence("A", START, END)
    assert result[0]["data"]["p95_ms"] == 200
    result[0]["data"]["p95_ms"] = 888
    saved_card = store.get_card("tr-msg-1")
    saved_card["evidence"][0]["data"]["p95_ms"] = 777
    assert store.get_evidence("A", START, END)[0]["data"]["p95_ms"] == 200


def test_ranking_uses_observed_ratio_and_applies_top_n(store):
    store.save_card(detection(1, ratio=2))
    highest = detection(2, ratio=4)
    highest["context"]["p95_ratio"] = 0
    store.save_card(highest)
    store.save_card(detection(3, ratio=3))
    result = store.get_evidence("A", START, END, top_n=2)
    assert [item["id"] for item in result] == ["tr-ev-2", "tr-ev-3"]


def test_service_scope_is_respected(store):
    store.save_card(detection(1, service="A"))
    store.save_card(detection(2, service="X"))
    assert [item["id"] for item in store.get_evidence("A", START, END)] == ["tr-ev-1"]


@pytest.mark.parametrize("start, end, count", [
    (END, END + timedelta(minutes=1), 0),
    (START - timedelta(minutes=1), START, 0),
    (START + timedelta(seconds=30), START + timedelta(seconds=31), 1),
])
def test_overlap_query_preserves_original_window(store, start, end, count):
    store.save_card(detection())
    result = store.get_evidence("A", start, end)
    assert len(result) == count
    if result:
        assert result[0]["data"]["window"] == {"from": to_iso(START), "to": to_iso(END)}


def test_equivalent_timezone_query_returns_same_evidence(store):
    store.save_card(detection())
    korea = timezone(timedelta(hours=9))
    assert store.get_evidence("A", START, END) == store.get_evidence(
        "A", START.astimezone(korea), END.astimezone(korea),
    )


def test_incident_query_includes_unbound_but_excludes_other_incidents(store):
    for number in (1, 2, 3):
        store.save_card(detection(number))
    store.bind_incident("tr-msg-2", INC1)
    store.bind_incident("tr-msg-3", INC2)
    result = store.get_evidence("A", START, END, incident_id=INC1)
    assert {item["id"] for item in result} == {"tr-ev-1", "tr-ev-2"}


def test_incident_binding_does_not_change_original_card(store):
    card = detection()
    store.save_card(card)
    store.bind_incident(card["msg_id"], INC1)
    store.bind_incident(card["msg_id"], INC1)
    assert store.save_card(card) is False
    assert store.get_card(card["msg_id"]) == card
    assert store.get_evidence("A", START, END, incident_id=INC2) == []
    with pytest.raises(ValueError, match="다른 incident"):
        store.bind_incident(card["msg_id"], INC2)


def test_binding_unknown_message_is_rejected(store):
    with pytest.raises(KeyError):
        store.bind_incident("unknown", INC1)


@pytest.mark.parametrize("top_n", [0, -1, True, 1.5])
def test_invalid_top_n_is_rejected(store, top_n):
    with pytest.raises(ValueError):
        store.get_evidence("A", START, END, top_n=top_n)


@pytest.mark.parametrize("start, end", [
    (END, START), (START, START),
    (START.replace(tzinfo=None), END),
    (START, END + timedelta(microseconds=1)),
])
def test_invalid_query_window_is_rejected(store, start, end):
    with pytest.raises(ValueError):
        store.get_evidence("A", start, end)


@pytest.mark.parametrize("case", ["source", "response", "code", "empty", "multiple"])
def test_unsupported_card_profile_is_rejected(store, case):
    card = detection()
    if case == "source":
        card["source"] = "metric"
    elif case == "response":
        card["type"] = "none"
    elif case == "code":
        card["evidence"][0]["ev_code"] = "EV-13"
    elif case == "empty":
        card["evidence"] = []
    else:
        card["evidence"].append(detection(2)["evidence"][0])
    with pytest.raises(ValueError):
        store.save_card(card)
    assert store.get_evidence("A", START, END) == []


@pytest.mark.parametrize("baseline", [0, "100", float("nan")])
def test_invalid_ranking_data_is_not_saved(store, baseline):
    card = detection()
    card["evidence"][0]["data"]["baseline"]["p95_ms"] = baseline
    with pytest.raises(ValueError):
        store.save_card(card)
    assert store.get_card(card["msg_id"]) is None