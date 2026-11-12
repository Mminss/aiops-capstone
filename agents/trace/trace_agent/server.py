"""저장된 데모 Evidence를 제공하는 Trace MCP 조회 서버."""

import argparse
import json
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from aiops_common.envelope import make_card, now_utc
from aiops_common.mcp_util import from_alias
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from .store import SQLiteEvidenceStore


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
                  instructions="저장된 EV-12 조회. 분석 구간이 겹치는 Evidence를 p95 비율순으로 반환.")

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
        return query.get_evidence(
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