import json
from datetime import timedelta
from pathlib import Path

import pytest

from trace_agent.adapter import MockTraceAdapter


FIXTURE = Path(__file__).parent / "fixtures" / "trace_spans.json"


def write_sample(tmp_path, payload, encoding="utf-8"):
    path = tmp_path / "spans.json"
    path.write_text(json.dumps(payload), encoding=encoding)
    return path


def test_sample_fields_and_parent_links_are_preserved():
    root, payment, database = MockTraceAdapter(FIXTURE).load_spans()
    assert root.service == "ts-order-service"
    assert payment.service == "ts-payment-service"
    assert database.service == "ts-payment-mysql"
    assert root.parent_span_id is None
    assert payment.parent_span_id == root.span_id
    assert database.parent_span_id == payment.span_id
    assert root.trace_id == payment.trace_id == database.trace_id
    assert root.start_ts.hour == 0
    assert payment.start_ts - root.start_ts == timedelta(milliseconds=20)
    assert database.duration_ms == 510


def test_utf8_bom_file_can_be_loaded(tmp_path):
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    path = write_sample(tmp_path, payload, encoding="utf-8-sig")
    assert len(MockTraceAdapter(path).load_spans()) == 3


def test_invalid_second_span_is_reported(tmp_path):
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    payload[1]["duration_ms"] = -1
    path = write_sample(tmp_path, payload)
    with pytest.raises(ValueError, match="2번째 Span 입력 오류"):
        MockTraceAdapter(path).load_spans()


def test_top_level_must_be_array(tmp_path):
    path = write_sample(tmp_path, {"spans": []})
    with pytest.raises(ValueError, match="배열"):
        MockTraceAdapter(path).load_spans()


@pytest.mark.parametrize("field", ["service", "start_ts"])
def test_internal_fields_cannot_silently_override_source_fields(tmp_path, field):
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    payload[0][field] = "unexpected"
    path = write_sample(tmp_path, payload)
    with pytest.raises(ValueError, match="service_name/start_time"):
        MockTraceAdapter(path).load_spans()


def test_empty_array_returns_no_spans(tmp_path):
    path = write_sample(tmp_path, [])
    assert MockTraceAdapter(path).load_spans() == []


def test_array_items_must_be_objects(tmp_path):
    path = write_sample(tmp_path, ["invalid"])
    with pytest.raises(ValueError, match="1번째 Span은 객체"):
        MockTraceAdapter(path).load_spans()