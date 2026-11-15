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
            {"id": "met-ev-515", "ev_code": "EV-17", "detail": "10분 안 SLO 위반 예측 (확률 0.78)",
             "data": {"metric": "slo_violation_probability", "value": 0.78, "baseline": 0.6}},
            {"id": "met-ev-516", "ev_code": "EV-05", "detail": "mem_mib 412MiB → 810MiB, 20분간 우상향",
             "data": {"metric": "mem_mib", "value": 810, "baseline": 412}},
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
            {"id": "log-ev-77", "ev_code": "EV-16", "detail": "OutOfMemory 경고 증가 (전조 패턴)",
             "data": {"template_id": "T0042", "count": 31, "baseline": 2}},
        ],
    }
    card.update(over)
    return card


def log_detection(msg_id="log-20261109-052130-ts-order", **over):
    card = {
        "msg_id": msg_id,
        "type": "detection",
        "source": "log",
        "service": "ts-order-service",
        "observed_at": "2026-11-09T05:21:30.000Z",
        "evidence": [
            {"id": "log-ev-78", "ev_code": "EV-10", "detail": "T0057 \"Read timed out <*>\" 5분 40회 (평소 1회)",
             "data": {"template_id": "T0057", "count": 40, "baseline": 1}},
        ],
    }
    card.update(over)
    return card


def trace_detection(msg_id="tr-20261106-052001-ts-order", **over):
    """SPEC 7절 EV-12 evidence. burn_rate·probability 없음 → level.py는 0."""
    card = {
        "msg_id": msg_id,
        "reply_to": None,
        "type": "detection",
        "source": "trace",
        "incident_id": None,
        "service": "ts-order-service",
        "observed_at": "2026-11-06T05:20:01.120Z",
        "basis": None,
        "context": {},
        "evidence": [
            {"id": "tr-ev-17", "ev_code": "EV-12",
             "detail": "ts-order-service -> ts-payment-service p95 latency 증가",
             "data": {"caller": "ts-order-service", "callee": "ts-payment-service",
                      "p95_ms": 620, "p99_ms": 870, "error_span_count": 3, "sample_count": 134,
                      "baseline": {"p95_ms": 85, "p99_ms": 130, "median_ms": 52, "mad_ms": 11,
                                   "source": "static_config"},
                      "window": {"from": "2026-11-06T05:19:00.000Z", "to": "2026-11-06T05:20:00.000Z"},
                      "representative_trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
                      "metric_context": {"cpu_cores": 1.72, "mem_mib": 810, "job_type": "service"}}},
        ],
        "hypothesis": None,
        "recommendation": None,
    }
    card.update(over)
    return card
