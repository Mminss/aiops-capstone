from common.envelope import parse_card

from tests.cards import metric_prediction


def test_valid_card_passes():
    env, err = parse_card(metric_prediction())
    assert err is None
    assert env.service == "ts-order-service"
    assert env.burn_rate.worst() == {"1h": 1.2, "6h": 0.8, "3d": 0.3}


def test_unknown_field_rejected():
    env, err = parse_card(metric_prediction(severity="high"))
    assert env is None
    assert err["accepted"] is False
    assert err["reply_to"] == "met-20261109-052100-ts-order"
    assert err["msg_id"].startswith("rca-res-")
    assert err["error"]["code"] == "unknown_field"
    assert err["error"]["field"] == "severity"


def test_bad_source_rejected():
    env, err = parse_card(metric_prediction(source="metric-agent"))
    assert env is None
    assert err["error"]["code"] == "invalid_envelope"
    assert err["error"]["field"] == "source"


def test_probability_out_of_range_rejected():
    env, err = parse_card(metric_prediction(probability=1.5))
    assert env is None
    assert err["error"]["code"] == "invalid_envelope"
    assert err["error"]["field"] == "probability"


def test_unknown_field_inside_evidence_rejected():
    card = metric_prediction()
    card["evidence"][0]["severity"] = "high"
    _, err = parse_card(card)
    assert err["error"] == {**err["error"], "code": "unknown_field", "field": "evidence.0.severity"}


def test_burn_rate_takes_worse_of_two():
    card = metric_prediction(burn_rate={"availability": {"1h": 1.0, "6h": 7.0},
                                        "latency": {"1h": 15.0, "6h": 2.0}})
    env, _ = parse_card(card)
    assert env.burn_rate.worst() == {"1h": 15.0, "6h": 7.0}
