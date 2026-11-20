import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from trace_agent import demo
from trace_agent.agent import TraceAgent
from trace_agent.baseline import load_baseline_settings
from trace_agent.store import SQLiteEvidenceStore


NOW = datetime(2026, 11, 12, 0, 3, 30, 123456, tzinfo=timezone.utc)


def config_file(tmp_path, persistence=2, samples=5):
    path = tmp_path / "baseline.yaml"
    data = {
        "version": "demo-test-v1",
        "policy": {"min_sample_count": samples, "p95_ratio_threshold": 2.0,
                   "persistence_windows": persistence},
        "baselines": [{
            "caller": caller, "callee": callee, "baseline_ready": True,
            "p95_ms": 100, "p99_ms": 150, "median_ms": 50, "mad_ms": 5,
        } for caller, callee in [(demo.ORDER, demo.PAYMENT), (demo.PAYMENT, demo.DATABASE)]],
    }
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_complete_demo_publishes_saved_ev12_and_recovery(tmp_path):
    manifest = demo.run_demo(tmp_path / "data", config_file(tmp_path), now=NOW)
    assert manifest["mode"] == "synthetic_replay"
    assert [w["new_cards"] for w in manifest["windows"]] == [0, 2, 0]
    assert manifest["windows"][-1]["events"] == ["latency_recovered"]
    assert all(w["sample_counts"] == [5, 5] for w in manifest["windows"])
    assert manifest["query_from"] == "2026-11-12T00:00:00.000Z"
    assert manifest["query_to"] == "2026-11-12T00:03:00.000Z"
    store = SQLiteEvidenceStore(manifest["database_path"])
    items = store.get_evidence(demo.ORDER, manifest["query_from"], manifest["query_to"])
    assert len(items) == 1
    assert items[0]["ev_code"] == "EV-12"
    assert items[0]["data"]["error_span_count"] == 0
    latest = json.loads((tmp_path / "data" / "latest.json").read_text(encoding="utf-8"))
    assert latest == manifest


def test_repeated_runs_are_isolated_and_ids_continue(tmp_path):
    config = config_file(tmp_path)
    first = demo.run_demo(tmp_path / "data", config, now=NOW)
    second = demo.run_demo(tmp_path / "data", config, now=NOW)
    assert first["run_id"] != second["run_id"]
    assert first["database_path"] != second["database_path"]
    assert set(first["msg_ids"]).isdisjoint(second["msg_ids"])
    first_ids, second_ids = [], []
    for manifest, ids in [(first, first_ids), (second, second_ids)]:
        store = SQLiteEvidenceStore(manifest["database_path"])
        for msg_id in manifest["msg_ids"]:
            ids.append(store.get_card(msg_id)["evidence"][0]["id"])
    assert first_ids == ["tr-ev-1", "tr-ev-2"]
    assert second_ids == ["tr-ev-3", "tr-ev-4"]


def test_demo_adapts_to_confirmation_and_sample_settings(tmp_path):
    config = config_file(tmp_path, persistence=1, samples=2)
    manifest = demo.run_demo(tmp_path / "data", config, now=NOW)
    assert [w["new_cards"] for w in manifest["windows"]] == [2, 0]
    assert all(w["sample_counts"] == [2, 2] for w in manifest["windows"])


def test_failed_run_does_not_replace_latest_manifest(tmp_path, monkeypatch):
    config = config_file(tmp_path)
    demo.run_demo(tmp_path / "data", config, now=NOW)
    latest = tmp_path / "data" / "latest.json"
    original = latest.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("simulated analysis failure")

    monkeypatch.setattr(TraceAgent, "process_window", fail)
    with pytest.raises(OSError):
        demo.run_demo(tmp_path / "data", config, now=NOW)
    assert latest.read_bytes() == original


def test_naive_demo_time_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="시간대"):
        demo.run_demo(tmp_path / "data", config_file(tmp_path), now=NOW.replace(tzinfo=None))


def test_configuration_snapshot_survives_original_file_changes(tmp_path):
    config = config_file(tmp_path)
    manifest = demo.run_demo(tmp_path / "data", config, now=NOW)
    config.write_text("invalid", encoding="utf-8")
    snapshot = load_baseline_settings(manifest["baseline_path"])
    assert snapshot.version == "demo-test-v1"


def test_cli_prints_summary_and_json_cards(tmp_path, monkeypatch, capsys):
    config = config_file(tmp_path)
    monkeypatch.setattr(demo, "now_utc", lambda: NOW)
    demo.main(["--baseline", str(config), "--data-dir", str(tmp_path / "data"), "--show-cards"])
    output = capsys.readouterr().out
    assert "가상 데이터" in output
    assert "총 생성 카드: 2개" in output
    assert '"ev_code": "EV-12"' in output
    assert (tmp_path / "data" / "latest.json").exists()