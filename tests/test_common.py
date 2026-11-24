from __future__ import annotations

import pytest

from aiops_common.envelope import IdGen, from_iso, make_card, to_iso, validate_card
from conftest import T0


def test_time_format_is_utc_millis():
    assert to_iso(T0) == "2026-11-09T05:20:00.000Z"
    assert from_iso("2026-11-09T05:20:00.000Z") == T0


def test_evidence_id_keeps_increasing_across_restart(tmp_path):
    path = tmp_path / "ids.json"
    a = IdGen("metric", path)
    assert [a.evidence_id(), a.evidence_id()] == ["met-ev-1", "met-ev-2"]
    b = IdGen("metric", path)
    assert b.evidence_id() == "met-ev-3"


def test_msg_ids_are_unique_in_same_second():
    ids = IdGen("log")
    assert ids.msg_id("ts-order-service", T0) != ids.msg_id("ts-order-service", T0)
    assert ids.msg_id("ts-order-service", T0).startswith("log-20261109-052000-ts-order-")


def test_spec_sample_prediction_card_is_valid():
    card = make_card(
        msg_id="met-20261109-052100-ts-order", type="prediction", source="metric", service="ts-order-service",
        observed_at="2026-11-09T05:21:00.000Z", basis="pattern",
        burn_rate={"availability": {"1h": 1.4, "6h": 0.6, "3d": 0.3}, "latency": {"1h": 2.1, "6h": 0.9, "3d": 0.4}},
        context={"model_ver": "tempo-v1"},
        evidence=[{"id": "met-ev-516", "ev_code": "EV-05", "detail": "메모리 1.4GiB/2GiB, 20분간 우상향",
                   "data": {"metric": "mem_mib", "value": 1434, "baseline": 640}}],
        horizon_min=10, probability=0.78,
    )
    assert card["hypothesis"] is None and card["reply_to"] is None


def test_unknown_field_is_rejected():
    with pytest.raises(ValueError, match="unknown_field: severity"):
        make_card(msg_id="x", type="detection", source="metric", service="s", observed_at=T0, severity="high")
    # 검사는 RCA 의 common/envelope.py 와 같다
    card = make_card(msg_id="x", type="detection", source="log", service="s", observed_at=T0)
    assert validate_card(card) == []
    assert validate_card({**card, "incident_id": "INC-1"})[0].startswith("invalid_envelope: incident_id")


async def test_rca_client_retries_once_with_same_msg_id(rca, rca_transport):
    rca_transport.fail_times = 1
    card = make_card(msg_id="met-1", type="detection", source="metric", service="s", observed_at=T0)
    res = await rca.report_evidence(card)
    assert res["accepted"]
    assert [c["msg_id"] for c in rca_transport.cards()] == ["met-1", "met-1"]


async def test_rca_client_gives_up_after_retry(rca, rca_transport):
    rca_transport.fail_times = 5
    card = make_card(msg_id="met-1", type="detection", source="metric", service="s", observed_at=T0)
    assert await rca.report_evidence(card) is None
    assert len(rca_transport.calls) == 2


async def test_incident_id_is_filled_in_next_card(rca, rca_transport):
    first = make_card(msg_id="a", type="detection", source="metric", service="s", observed_at=T0)
    second = make_card(msg_id="b", type="detection", source="metric", service="s", observed_at=T0)
    await rca.report_evidence(first)
    await rca.report_evidence(second)
    assert rca_transport.cards()[1]["incident_id"] == "INC-20261109-001"


async def test_slow_rca_is_cut_at_tool_timeout(rca_transport):
    import asyncio
    from aiops_common.rca_client import RcaClient

    async def slow(tool, card):
        rca_transport.calls.append((tool, card))
        await asyncio.sleep(5)

    rca_transport.call = slow
    client = RcaClient(rca_transport, timeouts_s={"report_evidence": 0.05})
    card = make_card(msg_id="met-1", type="detection", source="metric", service="s", observed_at=T0)
    assert await client.report_evidence(card) is None  # 확인 불가로 기록하고 진행
    assert len(rca_transport.calls) == 2


def test_tool_timeout_is_capped_at_10s():
    from aiops_common.rca_client import RcaClient
    assert RcaClient(None).timeouts_s["report_evidence"] == 1
    assert RcaClient(None, timeouts_s={"report_evidence": 30}).timeouts_s["report_evidence"] == 30  # 실제 호출은 10초로 자름


async def test_report_evidence_logs_one_line_per_card(rca, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="aiops_common.rca_client")
    card = make_card(msg_id="met-x", type="prediction", source="metric", service="ts-order-service",
                     observed_at=T0, basis="pattern", horizon_min=15, probability=0.7, context={"metric": "mem_mib"})
    await rca.report_evidence(card)
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("카드")]
    assert "metric prediction ts-order-service msg_id=met-x horizon=15 prob=0.7 metric=mem_mib" in line
