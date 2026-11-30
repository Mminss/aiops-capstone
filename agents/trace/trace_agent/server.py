"""저장된 데모 Evidence를 제공하는 Trace MCP 조회 서버."""

import argparse
import asyncio
import inspect
import json
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from aiops_common.envelope import make_card, now_utc
from aiops_common.mcp_util import from_alias
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from .adapter import MockTraceAdapter
from .lookup import TraceIdLookup, validate_lookup_args
from .store import SQLiteEvidenceStore
from .summary import summarize_incident, validate_summary_args


class TraceQueryService:
    def __init__(self, manifest_path: str | Path):
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
        if not isinstance(manifest, dict) or manifest.get("mode") != "synthetic_replay":
            raise ValueError("완료된 Trace 데모 실행 정보가 필요합니다")
        if not isinstance(manifest.get("database_path"), str) or not manifest["database_path"]:
            raise ValueError("데모 DB 경로가 필요합니다")
        database = Path(manifest["database_path"])
        if not database.is_file():
            raise FileNotFoundError(f"데모 DB가 없습니다: {database}")
        if not isinstance(manifest.get("run_id"), str) or not manifest["run_id"]:
            raise ValueError("데모 run_id가 필요합니다")
        self.run_id = manifest["run_id"]
        self.store = SQLiteEvidenceStore(database)
        self._source_path = manifest.get("source_path")
        self._msg_ids = manifest.get("msg_ids")
        self._lookup = None
        self._spans = None
        self._span_window = {"from": manifest.get("query_from"), "to": manifest.get("query_to")}

    def _load_spans(self):
        if self._spans is None:
            if not isinstance(self._source_path, str) or not self._source_path:
                raise ValueError("Selected run has no Span snapshot")
            self._spans = MockTraceAdapter(self._source_path).load_spans()
        return self._spans

    def get_incident_summary(self, incident_id, service, from_ts, to_ts, *, msg_id=None):
        validate_summary_args(incident_id, service, from_ts, to_ts)
        records = self.store.get_summary_records(service, from_ts, to_ts, incident_id)
        try:
            spans = self._load_spans()
        except (OSError, ValueError):
            spans = None
        status, data = summarize_incident(spans, records, incident_id, service, from_ts, to_ts)
        return make_card(
            msg_id=f"tr-res-{uuid4().hex}", reply_to=msg_id,
            type="none", source="trace", service=service,
            incident_id=incident_id, observed_at=now_utc(),
            context={
                "status": status, "data_mode": "synthetic_replay", "run_id": self.run_id,
                "scope": "selected_run_service_window", "available_span_window": dict(self._span_window),
                "span_filter": "requested_service_start", "path_scope": "full_observed_trace",
                "data": data,
            }, evidence=[],
        )

    def check_trace_ids(self, trace_ids, service, *, msg_id=None, incident_id=None):
        validate_lookup_args(trace_ids, service)
        if self._lookup is None:
            if (not isinstance(self._msg_ids, list)
                    or any(not isinstance(value, str) or not value for value in self._msg_ids)):
                raise ValueError("Selected run has no valid card references")
            spans = self._load_spans()
            evidence = []
            for value in self._msg_ids:
                card = self.store.get_card(value)
                if card is None:
                    raise ValueError("Selected run references a missing card")
                evidence.extend(card["evidence"])
            self._lookup = TraceIdLookup(spans, evidence)
        return make_card(
            msg_id=f"tr-res-{uuid4().hex}", reply_to=msg_id,
            type="none", source="trace", service=service,
            incident_id=incident_id, observed_at=now_utc(),
            context={
                "status": "trace_lookup", "data_mode": "synthetic_replay",
                "run_id": self.run_id, "scope": "selected_run_snapshot",
                "span_status_scope": "requested_service",
                "anomaly_scope": "stored_ev12_windows",
                "results": self._lookup.check_trace_ids(trace_ids, service),
            }, evidence=[],
        )

    def get_evidence(
        self, service: str, from_ts: str, to_ts: str,
        *, incident_id: str | None = None, top_n: int = 5,
        msg_id: str | None = None,
    ) -> dict[str, Any]:
        items = self.store.get_evidence(
            service, from_ts, to_ts, incident_id=incident_id, top_n=top_n,
        )
        return make_card(
            msg_id=f"tr-res-{uuid4().hex}", reply_to=msg_id,
            type="none", source="trace", service=service,
            incident_id=incident_id, observed_at=now_utc(),
            context={
                "status": "evidence_available" if items else "no_evidence",
                "data_mode": "synthetic_replay", "run_id": self.run_id,
                "window_filter": "overlap",
            },
            evidence=items,
        )


def build_server(query: TraceQueryService, host="127.0.0.1", port=8103) -> FastMCP:
    mcp = FastMCP("trace", host=host, port=port, stateless_http=True,
                  instructions="저장된 EV-12, Trace ID, 사건 요약 조회. 조회는 분석 상태를 변경하지 않는다.")

    async def invoke(method, *args, **kwargs):
        if inspect.iscoroutinefunction(method):
            return await method(*args, **kwargs)
        value = await asyncio.to_thread(method, *args, **kwargs)
        return await value if inspect.isawaitable(value) else value

    @mcp.tool(name="get_incident_summary", description="서비스/구간 요약. 사건 확정 근거와 미연결 근거를 구분한다.")
    @from_alias
    async def get_incident_summary(
        incident_id: Annotated[str, Field(strict=True, pattern=r"^INC-\d{8}-\d{3}$")],
        service: Annotated[str, Field(strict=True, min_length=1, pattern=r"^\S+$")],
        from_: Annotated[str, Field(alias="from")],
        to: str,
        msg_id: Annotated[str | None, Field(strict=True, min_length=1, pattern=r"^\S+$")] = None,
    ) -> dict[str, Any]:
        return await invoke(query.get_incident_summary, incident_id, service, from_, to, msg_id=msg_id)

    @mcp.tool(name="check_trace_ids", description="Trace ID 최대 20개 조회. 미조회는 정상 판정이 아니다.")
    async def check_trace_ids(
        trace_ids: Annotated[list[Annotated[str, Field(strict=True, min_length=1, pattern=r"^\S+$")]],
                             Field(strict=True, min_length=1, max_length=20)],
        service: Annotated[str, Field(strict=True, min_length=1, pattern=r"^\S+$")],
        msg_id: Annotated[str | None, Field(strict=True, min_length=1, pattern=r"^\S+$")] = None,
        incident_id: Annotated[str | None, Field(pattern=r"^INC-\d{8}-\d{3}$")] = None,
    ) -> dict[str, Any]:
        return await invoke(query.check_trace_ids, trace_ids, service, msg_id=msg_id, incident_id=incident_id)

    @mcp.tool(name="get_evidence", description="저장된 EV-12 상위 N개. 각 Evidence의 원래 window를 보존한다.")
    @from_alias
    async def get_evidence(
        service: Annotated[str, Field(min_length=1)],
        from_: Annotated[str, Field(alias="from")],
        to: str,
        incident_id: Annotated[str | None, Field(pattern=r"^INC-\d{8}-\d{3}$")] = None,
        top_n: Annotated[int, Field(ge=1, strict=True)] = 5,
        msg_id: str | None = None,
    ) -> dict[str, Any]:
        return await invoke(query.get_evidence,
            service, from_, to, incident_id=incident_id, top_n=top_n, msg_id=msg_id,
        )

    return mcp


def main(argv=None):
    parser = argparse.ArgumentParser(description="Trace MCP 데모 조회 서버")
    parser.add_argument("--manifest", type=Path, default=Path("data/trace-demo/latest.json"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8103)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port는 1~65535 범위여야 합니다")  
    try:
        query = TraceQueryService(args.manifest)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Trace 서버 시작 실패: {exc}\n먼저 python -m trace_agent.demo를 실행하세요.\n")
    print(f"Trace MCP: http://{args.host}:{args.port}/mcp", flush=True)
    print(f"데모 run_id: {query.run_id}", flush=True)
    print("시작 시 선택한 데모 DB를 조회합니다. 종료: Ctrl+C", flush=True)
    build_server(query, host=args.host, port=args.port).run(transport="streamable-http")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nTrace 서버를 종료했습니다.")
