"""Trace MCP 조회 클라이언트. 완료된 데모의 저장 Evidence를 조회한다."""

import argparse
import asyncio
import json
import math
from pathlib import Path
from uuid import uuid4

import httpx
from common.envelope import parse_card
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


class TraceClientError(RuntimeError):
    pass


def _decode(result):
    text = "".join(part.text for part in result.content if part.type == "text")
    if result.isError:
        raise TraceClientError(f"get_evidence 요청 오류: {text}")
    if result.structuredContent is not None:
        return result.structuredContent
    try:
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise TraceClientError("Trace 응답이 JSON 객체가 아닙니다") from exc


def _reason(exc):
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return str(exc) or type(exc).__name__


class TraceMcpClient:
    def __init__(self, url="http://127.0.0.1:8103/mcp", *, timeout_s=5.0):
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("timeout_s는 양의 유한한 숫자여야 합니다")
        self.url = url
        self.timeout_s = timeout_s

    async def get_evidence(
        self, service, from_ts, to_ts, *, incident_id=None,
        top_n=5, expected_run_id=None,
    ):
        request_id = f"tr-query-{uuid4().hex}"
        arguments = {
            "service": service, "from": from_ts, "to": to_ts,
            "incident_id": incident_id, "top_n": top_n, "msg_id": request_id,
        }
        try:
            async with asyncio.timeout(self.timeout_s):
                async with httpx.AsyncClient(timeout=self.timeout_s) as http:
                    async with streamable_http_client(
                        self.url, http_client=http,
                    ) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            result = await session.call_tool("get_evidence", arguments)
        except TimeoutError as exc:
            raise TraceClientError(
                f"Trace MCP 응답 시간 초과 ({self.timeout_s:g}초): {self.url}"
            ) from exc
        except Exception as exc:
            raise TraceClientError(
                f"Trace MCP 호출 실패: {self.url} / {_reason(exc)}\n"
                "별도 터미널에서 trace_agent.server가 실행 중인지 확인하세요."
            ) from exc

        raw = _decode(result)
        card, rejected = parse_card(raw)
        if rejected is not None:
            raise TraceClientError(f"공통 봉투 규격 오류: {rejected['error']}")
        if card.source != "trace" or card.type != "none":
            raise TraceClientError("Trace 조회 응답의 source/type이 올바르지 않습니다")
        if (card.reply_to != request_id or card.service != service
                or card.incident_id != incident_id):
            raise TraceClientError("Trace 응답이 보낸 요청과 일치하지 않습니다")
        status = "evidence_available" if card.evidence else "no_evidence"
        if card.context.get("status") != status:
            raise TraceClientError("Trace 응답의 상태와 Evidence 목록이 일치하지 않습니다")
        if expected_run_id is not None and (
            card.context.get("data_mode") != "synthetic_replay"
            or card.context.get("run_id") != expected_run_id
        ):
            raise TraceClientError(
                "서버와 클라이언트가 선택한 데모 실행이 다릅니다. "
                "서버를 Ctrl+C로 종료하고 같은 manifest로 다시 시작하세요."
            )
        return raw


async def query_demo(manifest_path, *, url="http://127.0.0.1:8103/mcp",
                     service="ts-order-service", top_n=5, timeout_s=5.0):
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("mode") != "synthetic_replay":
        raise ValueError("완료된 Trace 데모 실행 정보가 필요합니다")
    for field in ("run_id", "query_from", "query_to"):
        if not isinstance(manifest.get(field), str) or not manifest[field]:
            raise ValueError(f"데모 실행 정보에 {field}가 필요합니다")
    client = TraceMcpClient(url, timeout_s=timeout_s)
    return await client.get_evidence(
        service, manifest["query_from"], manifest["query_to"],
        top_n=top_n, expected_run_id=manifest["run_id"],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="Trace MCP 데모 Evidence 조회")
    parser.add_argument("--manifest", type=Path, default=Path("data/trace-demo/latest.json"))
    parser.add_argument("--url", default="http://127.0.0.1:8103/mcp")
    parser.add_argument("--service", default="ts-order-service")
    parser.add_argument("--top-n", type=int, default=5)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--json", action="store_true", dest="show_json")
    args = parser.parse_args(argv)
    if args.top_n < 1:
        parser.error("top-n은 1 이상이어야 합니다")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout은 양의 유한한 숫자여야 합니다")
    try:
        card = asyncio.run(query_demo(
            args.manifest, url=args.url, service=args.service,
            top_n=args.top_n, timeout_s=args.timeout,
        ))
    except (OSError, ValueError, TraceClientError) as exc:
        parser.exit(1, f"Trace 조회 실패: {exc}\n")
    print("Trace MCP 조회 (가상 데이터)")
    print(f"데모 run_id: {card['context']['run_id']}")
    print(f"서비스: {card['service']} / Evidence: {len(card['evidence'])}건")
    for item in card["evidence"]:
        data = item["data"]
        print(f"  {item['id']} ({item['ev_code']}): "
              f"p95={data['p95_ms']:g}ms, baseline={data['baseline']['p95_ms']:g}ms")
    if not card["evidence"]:
        print("조회 범위에 저장된 Evidence가 없습니다.")
    print(f"요청 연결 reply_to: {card['reply_to']}")
    if args.show_json:
        print(json.dumps(card, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nTrace 조회를 중단했습니다.")