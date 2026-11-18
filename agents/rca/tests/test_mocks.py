import asyncio
import json

import pytest

from common.mocks.mock_server import FIXTURES, MockServer

# SPEC.md 3절 표의 도구
SPEC_TOOLS = {
    "metric": {"get_burn_rate", "get_series", "start_verification"},
    "log": {"get_evidence", "get_templates", "get_k8s_reasons"},
    "trace": {"get_evidence"},      # check_action_impact·report_feedback은 Trace 명세에 없음 (SPEC 3절)
    "knowledge": {"search_cases", "store_evaluation"},
}


@pytest.mark.parametrize("agent", SPEC_TOOLS)
def test_every_spec_tool_has_fixture(agent):
    tools = asyncio.run(MockServer(agent, 0).list_tools())
    assert {t.name for t in tools} == SPEC_TOOLS[agent]


def test_call_returns_fixture_and_prints_args(capsys):
    server = MockServer("log", 0)
    args = {"service": "ts-order-service", "from": "2026-11-09T05:05:00.000Z", "to": "2026-11-09T05:25:00.000Z"}
    res = asyncio.run(server.call_tool("get_evidence", args))
    expected = json.loads((FIXTURES / "log" / "get_evidence.json").read_text(encoding="utf-8"))
    assert res == expected
    assert '"from": "2026-11-09T05:05:00.000Z"' in capsys.readouterr().out
