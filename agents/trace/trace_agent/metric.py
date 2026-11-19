"""Metric 조회 응답을 검증해 EV-12에 첨부할 자원 Context로 변환한다."""

import argparse
import asyncio
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .mcp_retry import call_with_retry


log = logging.getLogger(__name__)
STEP_S = 5
MAX_CONTEXT_S = 10.0
JOB_TYPES = {"service", "training", "inference"}


def _time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("시간대가 있는 시각이 필요합니다")
    if value.microsecond % 1000:
        raise ValueError("시각은 밀리초 단위여야 합니다")
    return value.astimezone(timezone.utc)


def _iso(value):
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _header(raw, service, request_id, *, require_service):
    if not isinstance(raw, dict) or raw.get("source") != "metric" or raw.get("type") != "none":
        raise ValueError("Metric 조회 응답의 source/type이 올바르지 않습니다")
    if not isinstance(raw.get("msg_id"), str) or not raw["msg_id"].strip():
        raise ValueError("Metric 응답 msg_id가 필요합니다")
    if raw.get("reply_to") != request_id:
        raise ValueError("Metric reply_to가 보낸 요청과 다릅니다")
    if (require_service or "service" in raw) and raw.get("service") != service:
        raise ValueError("Metric 응답 서비스가 보낸 요청과 다릅니다")


def _series(raw, start, end):
    ctx = raw.get("context")
    if not isinstance(ctx, dict) or type(ctx.get("step_s")) is not int or ctx["step_s"] != STEP_S:
        raise ValueError("Metric context.step_s는 5초여야 합니다")
    if _time(ctx.get("start")) != start:
        raise ValueError("Metric 시계열 시작 시각이 요청 구간과 다릅니다")
    count = int((end - start).total_seconds() / STEP_S)
    result = {"start": _iso(start), "step_s": STEP_S}
    actual_missing = set()
    for name in ("cpu_cores", "mem_mib"):
        values = ctx.get(name)
        if not isinstance(values, list) or len(values) != count:
            raise ValueError(f"{name} 배열 길이가 요청 구간과 다릅니다")
        checked = []
        for index, value in enumerate(values):
            if value is None:
                actual_missing.add(index)
                checked.append(None)
            elif (isinstance(value, bool) or not isinstance(value, (int, float))
                  or not math.isfinite(value) or value < 0):
                raise ValueError(f"{name}에 유효하지 않은 값이 있습니다")
            else:
                checked.append(float(value))
        result[name] = checked
    missing = ctx.get("missing")
    if (not isinstance(missing, list)
            or any(type(i) is not int or not 0 <= i < count for i in missing)
            or len(set(missing)) != len(missing) or set(missing) != actual_missing):
        raise ValueError("Metric missing 위치가 실제 결측 값과 다릅니다")
    result["missing"] = sorted(actual_missing)
    return result


def _pods(raw):
    pods = raw.get("pods")
    if isinstance(pods, dict):
        pairs = list(pods.items())
    elif isinstance(pods, list):
        if any(not isinstance(row, dict) for row in pods):
            raise ValueError("Metric pods 배열 형식이 올바르지 않습니다")
        pairs = [(row.get("pod"), row.get("job_type")) for row in pods]
    else:
        raise ValueError("Metric pods가 필요합니다")
    result = {}
    for pod, kind in pairs:
        if (not isinstance(pod, str) or not pod.strip() or pod in result
                or not isinstance(kind, str) or kind not in JOB_TYPES):
            raise ValueError("Metric pod/job_type 형식이 올바르지 않습니다")
        result[pod] = kind
    return result


class MetricMcpTransport:
    def __init__(self, url):
        self.url = url

    async def call(self, tool, arguments):
        async with httpx.AsyncClient(timeout=10) as http:
            async with streamable_http_client(self.url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, arguments)
        text = "".join(part.text for part in result.content if part.type == "text")
        if result.isError:
            raise RuntimeError(f"Metric 도구 오류: {text}")
        return result.structuredContent if result.structuredContent is not None else json.loads(text)


class MetricContextClient:
    def __init__(self, url="http://127.0.0.1:8101/mcp", *, transport=None):
        self.transport = transport if transport is not None else MetricMcpTransport(url)

    async def _request(self, tool, service, arguments, timeout_s):
        request_id = f"tr-metric-{uuid4().hex}"
        payload = json.dumps({**arguments, "service": service, "msg_id": request_id}, allow_nan=False)

        async def request():
            return await self.transport.call(tool, json.loads(payload))

        raw, _ = await call_with_retry(request, timeout_s=timeout_s)
        _header(raw, service, request_id, require_service=tool == "get_series")
        return raw

    async def get_context(self, service, from_ts, to_ts):
        if not isinstance(service, str) or not service.strip():
            raise ValueError("service가 필요합니다")
        start, end = _time(from_ts), _time(to_ts)
        seconds = (end - start).total_seconds()
        if not 0 < seconds <= 3600 or seconds % STEP_S:
            raise ValueError("조회 구간은 5초의 배수이며 1시간 이하여야 합니다")
        deadline = asyncio.get_running_loop().time() + MAX_CONTEXT_S
        try:
            async with asyncio.timeout_at(deadline):
                raw = await self._request("get_series", service, {
                    "metrics": ["cpu_cores", "mem_mib"], "from": _iso(start),
                    "to": _iso(end), "step_s": STEP_S,
                }, 5)
                series = _series(raw, start, end)
        except Exception as exc:
            log.warning("Metric 시계열 확인 불가 service=%s: %s", service, exc)
            return None
        if not any(value is not None for name in ("cpu_cores", "mem_mib") for value in series[name]):
            return None

        pods = {}
        job_status = "unavailable"
        if asyncio.get_running_loop().time() < deadline:
            try:
                async with asyncio.timeout_at(deadline):
                    jobs = await self._request("get_job_type", service, {}, 2)
                    pods = _pods(jobs)
                    job_status = "available" if pods else "no_pods"
            except Exception as exc:
                log.warning("Metric Job Type 확인 불가 service=%s: %s", service, exc)
        kinds = set(pods.values())
        if len(kinds) > 1:
            job_status = "mixed"
        return {
            "service": service,
            "window": {"from": _iso(start), "to": _iso(end)},
            "cpu_cores": series["cpu_cores"][-1], "mem_mib": series["mem_mib"][-1],
            "job_type": next(iter(kinds)) if len(kinds) == 1 else None,
            "job_type_status": job_status, "pods": pods,
            "summary": {"method": "last_sample", "at": _iso(end - timedelta(seconds=STEP_S))},
            "series_status": "partial" if series["missing"] else "complete",
            "series": series,
        }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Metric CPU·Memory·Job Type 수신 확인")
    parser.add_argument("--url", default="http://127.0.0.1:8101/mcp")
    parser.add_argument("--service", default="ts-order-service")
    parser.add_argument("--from", dest="from_ts")
    parser.add_argument("--to", dest="to_ts")
    parser.add_argument("--json", action="store_true", dest="show_json")
    args = parser.parse_args(argv)
    if bool(args.from_ts) != bool(args.to_ts):
        parser.error("from과 to는 함께 지정하세요")
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(minutes=1)
    try:
        context = asyncio.run(MetricContextClient(args.url).get_context(
            args.service, args.from_ts or start, args.to_ts or end,
        ))
    except ValueError as exc:
        parser.exit(1, f"Metric 요청 오류: {exc}\n")
    if context is None:
        parser.exit(1, "Metric 시계열 확인 불가. 연결 상태와 응답을 확인하세요.\n")
    print(f"Metric 수신: {context['service']}")
    print(f"Window: {context['window']['from']} ~ {context['window']['to']}")
    print(f"표본: {len(context['series']['cpu_cores'])}개 / 간격: 5초")
    print(f"CPU: {context['cpu_cores']} cores / Memory: {context['mem_mib']} MiB")
    print(f"Job Type: {context['job_type']} / 상태: {context['job_type_status']}")
    print(f"시계열: {context['series_status']} / 결측 위치: {context['series']['missing']}")
    if args.show_json:
        print(json.dumps(context, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nMetric 조회를 중단했습니다.")