"""로그를 어디서 읽는지. 공용 서버가 생기기 전에는 FakeLogSource 로 개발한다."""
from __future__ import annotations

import bisect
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

    async def lines(self, service, start, end):
        r = await self.http.get("/loki/api/v1/query_range", params={
            "query": self.selector.replace("$service", service),
            "start": int(start.timestamp() * 1e9), "end": int(end.timestamp() * 1e9) - 1,
            "limit": self.limit, "direction": "forward",
        })
        r.raise_for_status()
        out = []
        for stream in r.json()["data"]["result"]:
            for ts, line in stream["values"]:
                out.append((datetime.fromtimestamp(int(ts) / 1e9, timezone.utc), line))
        out.sort()
        return out
