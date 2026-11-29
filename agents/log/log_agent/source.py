"""로그를 어디서 읽는지. 공용 서버가 생기기 전에는 FakeLogSource 로 개발한다."""
from __future__ import annotations

import bisect
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

import httpx

LogLine = tuple[datetime, str]


class LogSource(Protocol):
    async def lines(self, service: str, start: datetime, end: datetime) -> list[LogLine]:
        """[start, end) 안의 로그를 시각 순으로."""


@dataclass
class FakeLogSource:
    by_service: dict[str, list[LogLine]] = field(default_factory=dict)

    def add(self, service: str, at: datetime, line: str) -> None:
        bisect.insort(self.by_service.setdefault(service, []), (at, line))

    async def lines(self, service, start, end):
        return [(t, l) for t, l in self.by_service.get(service, []) if start <= t < end]


class LokiLogSource:
    """Loki query_range. 선택자 기본값 {app="$service"} 는 공용 서버의 라벨을 보고 고친다."""

    def __init__(self, base_url: str, selector: str = '{app="$service"}', limit: int = 5000, timeout_s: float = 5):
        self.selector = selector
        self.limit = limit
        self.http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s)

    async def lines(self, service, start, end, max_pages: int = 50):
        """[start, end) 전부. Loki 는 한 번에 limit 줄까지만 주므로, 꽉 차면 받은 마지막 시각 다음부터 이어 받는다."""
        s, end_ns, out = int(start.timestamp() * 1e9), int(end.timestamp() * 1e9), []
        for _ in range(max_pages):  # ponytail: 같은 나노초에 limit 넘게 몰리면 그 경계 몇 줄은 빠질 수 있음
            r = await self.http.get("/loki/api/v1/query_range", params={
                "query": self.selector.replace("$service", service),
                "start": s, "end": end_ns - 1, "limit": self.limit, "direction": "forward",
            })
            r.raise_for_status()
            page = [(int(ts), line) for stream in r.json()["data"]["result"] for ts, line in stream["values"]]
            out += page
            if len(page) < self.limit:
                break
            s = max(ts for ts, _ in page) + 1
        out.sort(key=lambda x: x[0])  # 시각만으로 (안정 정렬): 같은 시각이면 Loki 순서 그대로 — 예외 머리 줄과 이어지는 줄 순서를 지킨다
        return [(datetime.fromtimestamp(ts / 1e9, timezone.utc), line) for ts, line in out]


def parse_k8s_event(line: str) -> tuple[str, str] | None:
    """event exporter 한 줄 → (파드, reason). Pod 의 Warning 이벤트만.

    JSON (kubernetes-event-exporter: involvedObject.name · reason · type) 과
    logfmt (Grafana eventhandler: name= kind= reason= type=) 둘 다 읽는다.
    """
    try:
        e = json.loads(line)
        obj = e.get("involvedObject") or {}
        kind, name = obj.get("kind"), obj.get("name")
    except (ValueError, AttributeError):
        e = {k: v.strip('"') for k, v in re.findall(r'(\w+)=("[^"]*"|\S+)', line)}
        kind, name = e.get("kind"), e.get("name")
    if not name or not e.get("reason") or kind not in (None, "Pod"):
        return None
    if e.get("type", "Warning") != "Warning":
        return None
    return name, e["reason"]
