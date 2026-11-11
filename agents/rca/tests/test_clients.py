"""서버 없이 확인할 수 있는 것만: 상대가 없으면 None, 죽지 않음."""
from rca import clients


def test_url_from_env(monkeypatch):
    assert clients.url_for("trace") == "http://localhost:8103/mcp"
    monkeypatch.setenv("TRACE_MCP_URL", "http://10.0.0.3:8103/mcp")
    assert clients.url_for("trace") == "http://10.0.0.3:8103/mcp"


def test_unreachable_agent_returns_none(monkeypatch, capsys):
    monkeypatch.setenv("METRIC_MCP_URL", "http://127.0.0.1:1/mcp")   # 아무도 안 듣는 포트
    assert clients.call("metric", "get_burn_rate", timeout_s=2, service="ts-order-service") is None
    assert "[rca] metric.get_burn_rate 확인 불가" in capsys.readouterr().out
