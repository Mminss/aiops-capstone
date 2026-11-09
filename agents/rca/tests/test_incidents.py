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
