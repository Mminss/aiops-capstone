"""테스트용 카드 샘플."""


def metric_prediction(msg_id="met-20261109-052100-ts-order", **over):
    card = {
        "msg_id": msg_id,
        "reply_to": None,
        "type": "prediction",
        "source": "metric",
        "incident_id": None,
        "service": "ts-order-service",
        "observed_at": "2026-11-09T05:21:00.000Z",
        "basis": "pattern",
        "horizon_min": 10,
        "probability": 0.78,
        "burn_rate": {"availability": {"1h": 1.2, "6h": 0.8, "3d": 0.3}},
        "context": {},
        "evidence": [
            {"id": "met-ev-516", "ev_code": "EV-01", "detail": "메모리 사용률 상승",
             "data": {"metric": "memory_usage", "value": 0.91, "baseline": 0.6}},
        ],
        "hypothesis": None,
        "recommendation": None,
    }
    card.update(over)
    return card


def log_prediction(msg_id="log-20261109-052000-ts-order", **over):
    card = {
        "msg_id": msg_id,
        "type": "prediction",
        "source": "log",
        "service": "ts-order-service",
        "observed_at": "2026-11-09T05:20:00.000Z",
        "basis": "pattern",
        "horizon_min": 15,
        "probability": 0.7,
        "evidence": [
            {"id": "log-ev-77", "detail": "OutOfMemory 경고 증가",
             "data": {"template_id": "T0042", "count": 31, "baseline": 2}},
        ],
    }
    card.update(over)
    return card
