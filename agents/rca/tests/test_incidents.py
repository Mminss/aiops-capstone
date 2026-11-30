import re
from datetime import datetime, timedelta, timezone

from common.envelope import Envelope
from rca.incidents import IncidentStore

from tests.cards import log_prediction, metric_prediction

NOW = datetime(2026, 11, 9, 5, 21, tzinfo=timezone.utc)


def test_new_id_format_and_daily_reset():
    s = IncidentStore()
    a, b = s.new_id(NOW), s.new_id(NOW)
    assert re.fullmatch(r"INC-\d{8}-\d{3}", a)
    assert (a, b) == ("INC-20261109-001", "INC-20261109-002")
    assert s.new_id(NOW + timedelta(days=1)) == "INC-20261110-001"


def test_second_card_same_service_is_attached():
    s = IncidentStore()
    inc1, attached1 = s.attach_or_open(Envelope(**log_prediction()), 1, NOW)
    inc2, attached2 = s.attach_or_open(Envelope(**metric_prediction()), 2, NOW)
    assert attached1 is False and attached2 is True
    assert inc1 is inc2
    assert inc2.level == 2 and len(inc2.cards) == 2


def test_level_zero_returns_none_and_is_kept():
    s = IncidentStore()
    assert s.attach_or_open(Envelope(**log_prediction()), 0, NOW) is None
    assert s.incidents == {}
    inc, _ = s.attach_or_open(Envelope(**metric_prediction()), 2, NOW + timedelta(seconds=60))
    assert [c.source for c in inc.cards] == ["log", "metric"]


def test_last_card_at_follows_attached_cards():
    s = IncidentStore()
    inc, _ = s.attach_or_open(Envelope(**log_prediction()), 1, NOW)
    assert inc.last_card_at == inc.opened_at == NOW
    s.attach_or_open(Envelope(**metric_prediction()), 2, NOW + timedelta(seconds=90))
    assert inc.last_card_at == NOW + timedelta(seconds=90) and inc.opened_at == NOW


def test_previous_incident_id_links_incident_closed_within_relink_s():
    """같은 서비스의 직전 장애가 relink_s 안에 닫힌 뒤 새로 열리면 previous_incident_id. 더 오래됐거나 relink_s 가 None 이면 안 잇는다."""
    s = IncidentStore()
    first, _ = s.attach_or_open(Envelope(**log_prediction()), 1, NOW)
    first.close("escalated", "원인 없음", NOW + timedelta(seconds=600))
    second, attached = s.attach_or_open(Envelope(**metric_prediction()), 2, NOW + timedelta(seconds=700), relink_s=600)
    assert attached is False and second.previous_incident_id == first.incident_id
    assert second.view()["previous_incident_id"] == first.incident_id and first.view()["previous_incident_id"] is None
    second.close("expired", "예측 뒤 추가 증거 없음 (1800초)", NOW + timedelta(seconds=1000))
    third, _ = s.attach_or_open(Envelope(**metric_prediction(msg_id="met-3")), 2, NOW + timedelta(seconds=1601), relink_s=600)
    assert third.previous_incident_id is None                                             # 601초 뒤 → 안 잇는다
    third.close("resolved", None, NOW + timedelta(seconds=1700))
    fourth, _ = s.attach_or_open(Envelope(**metric_prediction(msg_id="met-4")), 2, NOW + timedelta(seconds=1710))
    assert fourth.previous_incident_id is None                                            # relink_s 없음 → 안 본다
    assert s.last_closed_for("ts-order-service") is third and s.last_closed_for("ts-payment-service") is None


# ---- (11/30, #51) INC 번호는 data/incident_seq.json 에 남겨 재시작 뒤 이어 간다 — 테스트는 tmp_path 만 (conftest 가 incidents.DATA_DIR 을 바꿈) ----
def test_incident_seq_continues_across_restart(tmp_path, capsys):
    import json
    from rca import incidents
    path = incidents.DATA_DIR / incidents.SEQ_FILE
    assert str(path).startswith(str(tmp_path))                                          # data/ 가 아니라 tmp_path
    first = IncidentStore()
    assert [first.new_id(NOW), first.new_id(NOW)] == ["INC-20261109-001", "INC-20261109-002"]
    assert json.loads(path.read_text(encoding="utf-8")) == {"day": "20261109", "seq": 2}
    restarted = IncidentStore()                                                         # 서버 재시작 = 새 store
    assert restarted.new_id(NOW + timedelta(minutes=5)) == "INC-20261109-003"
    assert "INC 번호 이어 감: incident_seq.json 마지막 INC-20261109-002" in capsys.readouterr().out
    assert restarted.new_id(NOW + timedelta(days=1)) == "INC-20261110-001"               # 날짜가 바뀌면 001 부터
    assert json.loads(path.read_text(encoding="utf-8")) == {"day": "20261110", "seq": 1}
    assert IncidentStore().new_id(NOW + timedelta(days=1)) == "INC-20261110-002"


def test_incident_seq_missing_or_broken_file_starts_from_one(tmp_path, capsys):
    import json
    assert IncidentStore(seq_path=tmp_path / "none" / "seq.json").new_id(NOW) == "INC-20261109-001"   # 없음 → 001, 폴더도 만든다
    assert json.loads((tmp_path / "none" / "seq.json").read_text(encoding="utf-8")) == {"day": "20261109", "seq": 1}
    for n, bad in enumerate(("not json", '{"day": "20261109"}', '{"day": "2026-11-09", "seq": 3}', '{"day": "20261109", "seq": "3"}',
                             '{"day": "20261109", "seq": -1}', '[1, 2]')):
        p = tmp_path / f"bad{n}.json"
        p.write_text(bad, encoding="utf-8")
        assert IncidentStore(seq_path=p).new_id(NOW) == "INC-20261109-001", bad
        assert json.loads(p.read_text(encoding="utf-8")) == {"day": "20261109", "seq": 1}            # 깨진 파일은 새 값으로 덮인다
    out = capsys.readouterr().out
    assert out.count("읽기 실패") == 6 and "INC 번호는 001 부터" in out


def test_incident_seq_write_failure_does_not_break_ids(tmp_path, capsys):
    p = tmp_path / "dir_as_file"
    p.mkdir()                                                                           # 파일 자리에 폴더 → write_text 가 OSError
    s = IncidentStore(seq_path=p)
    assert [s.new_id(NOW), s.new_id(NOW)] == ["INC-20261109-001", "INC-20261109-002"]
    assert "쓰기 실패" in capsys.readouterr().out


def test_card_received_times_and_previous_reference():
    """(11/29) 카드마다 받은 시각(card_received[msg_id]) — 보관됐던 Level 0 카드는 보관 시각. 직전 장애는 previous 로 객체 참조도 건다."""
    s = IncidentStore()
    assert s.attach_or_open(Envelope(**log_prediction()), 0, NOW) is None
    inc, _ = s.attach_or_open(Envelope(**metric_prediction()), 2, NOW + timedelta(seconds=60))
    s.attach_or_open(Envelope(**metric_prediction(msg_id="met-2")), 2, NOW + timedelta(seconds=90))
    assert inc.card_received == {"log-20261109-052000-ts-order": NOW, "met-20261109-052100-ts-order": NOW + timedelta(seconds=60),
                                 "met-2": NOW + timedelta(seconds=90)}
    assert inc.previous is None
    inc.close("escalated", "원인 없음", NOW + timedelta(seconds=100))
    nxt, _ = s.attach_or_open(Envelope(**metric_prediction(msg_id="met-3")), 2, NOW + timedelta(seconds=200), relink_s=600)
    assert nxt.previous is inc and nxt.previous_incident_id == inc.incident_id
    assert "previous" not in nxt.view() and "card_received" not in nxt.view() and "evidence_cache" not in nxt.view()
