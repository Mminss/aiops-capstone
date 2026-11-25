"""지표를 어디서 읽는지. 공용 서버가 생기기 전에는 FakeMetricSource 로 개발한다.

PromQL 은 promql.yaml 에 있다 (worker01 실측 지표 이름: OTel http_server_request_duration_seconds_* · cAdvisor · kube-state-metrics).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

import httpx
import yaml

SERIES_METRICS = ("rps", "error_rate", "p99_ms", "cpu_cores", "mem_mib")
RatioKind = Literal["error", "slow"]


class MetricSource(Protocol):
    async def ratio(self, service: str, kind: RatioKind, window_s: int, at: datetime) -> float | None:
        """창 안의 나쁜 요청 비율. error = 5xx, slow = 지연 기준 초과."""

    async def instant(self, service: str, metric: str, window_s: int, at: datetime) -> float | None:
        """창 하나로 요약한 값 (error_rate · p99_ms 등)."""

    async def series(self, service: str, metric: str, start: datetime, end: datetime, step_s: int) -> list[float | None]:
        """[start, end) 를 step_s 간격으로. 값이 없으면 None."""

    async def pod_labels(self, service: str | None, pod: str | None) -> dict[str, dict[str, str]]:
        """파드 이름 → 라벨."""


# ---------------------------------------------------------------- 가짜 (개발 · 테스트용)

@dataclass
class Scenario:
    kind: Literal["memory_leak", "error_spike", "latency_spike", "traffic_spike"]
    start: datetime
    strength: float = 1.0


@dataclass
class FakeMetricSource:
    """평소 값은 고정, 장애 시나리오를 주입하면 그 시각부터 값이 바뀐다."""

    base: dict[str, float] = field(default_factory=lambda: {
        "rps": 120.0, "error_rate": 0.0002, "p99_ms": 180.0, "cpu_cores": 0.4, "mem_mib": 640.0, "restarts": 0.0,
    })
    scenarios: dict[str, list[Scenario]] = field(default_factory=dict)
    pods_per_service: int = 2

    def inject(self, service: str, kind: str, start: datetime, strength: float = 1.0) -> None:
        self.scenarios.setdefault(service, []).append(Scenario(kind, start, strength))

    def clear(self, service: str) -> None:
        self.scenarios.pop(service, None)

    def value(self, service: str, metric: str, at: datetime) -> float:
        v = self.base[metric]
        for sc in self.scenarios.get(service, []):
            if at < sc.start:
                continue
            minutes = (at - sc.start).total_seconds() / 60
            if sc.kind == "memory_leak" and metric == "mem_mib":
                v += 40 * sc.strength * minutes  # 분당 40MiB
            elif sc.kind == "memory_leak" and metric == "error_rate" and minutes > 20:
                v = 0.05 * sc.strength  # 한도 근처에서 OOM → 에러
            elif sc.kind == "memory_leak" and metric == "restarts" and minutes > 20:
                v = 1.0  # OOMKilled 로 한 번 재시작
            elif sc.kind == "traffic_spike" and metric == "rps":
                v *= 1 + sc.strength
            elif sc.kind == "error_spike" and metric == "error_rate":
                v = 0.02 * sc.strength
            elif sc.kind == "latency_spike" and metric == "p99_ms":
                v = 900 * sc.strength
        return v

    async def ratio(self, service, kind, window_s, at):
        # 창 안 1분 간격 평균. 3일 창이면 최대 4320점이라 그대로 계산한다.
        n = max(1, min(window_s // 60, 4320))
        step = window_s / n
        total = 0.0
        for i in range(n):
            t = at - timedelta(seconds=step * i)
            if kind == "error":
                total += self.value(service, "error_rate", t)
            else:
                total += 0.3 if self.value(service, "p99_ms", t) > 500 else 0.001
        return total / n

    async def instant(self, service, metric, window_s, at):
        return self.value(service, metric, at)

    async def series(self, service, metric, start, end, step_s):
        n = math.ceil((end - start).total_seconds() / step_s)
        return [self.value(service, metric, start + timedelta(seconds=step_s * i)) for i in range(n)]

    async def pod_labels(self, service, pod):
        names = [f"{service}-{i}" for i in range(self.pods_per_service)] if service else [pod]
        return {p: {"app": service or p.rsplit("-", 1)[0]} for p in names}


# ---------------------------------------------------------------- Prometheus

class PrometheusMetricSource:
    def __init__(self, base_url: str, queries_path: str | Path | None = None, timeout_s: float = 5):
        path = Path(queries_path or Path(__file__).with_name("promql.yaml"))
        self.q = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s)

    def _render(self, name: str, service: str, window_s: int) -> str:
        return self.q[name].replace("$service", service).replace("$window", f"{window_s}s")

    async def _instant(self, query: str, at: datetime) -> float | None:
        r = await self.http.get("/api/v1/query", params={"query": query, "time": at.timestamp()})
        r.raise_for_status()
        result = r.json()["data"]["result"]
        if not result:
            return None
        v = float(result[0]["value"][1])
        return None if math.isnan(v) else v

    async def ratio(self, service, kind, window_s, at):
        return await self._instant(self._render(f"{kind}_ratio", service, window_s), at)

    async def instant(self, service, metric, window_s, at):
        return await self._instant(self._render(metric, service, window_s), at)

    async def series(self, service, metric, start, end, step_s):
        # rate · increase 창은 최소 60초: 긁는 간격(5초)과 같은 창이면 샘플이 하나뿐이라 빈 값 (11/25: cpu_cores 5초 칸이 전부 None
        # → RCA 게이트 2 cpu_ratio=None 보류). mem_mib 같은 게이지는 $window 가 없어 영향 없음
        query = self._render(metric, service, max(step_s, 60))
        r = await self.http.get("/api/v1/query_range", params={
            "query": query, "start": start.timestamp(), "end": (end - timedelta(seconds=step_s)).timestamp(), "step": step_s,
        })
        r.raise_for_status()
        result = r.json()["data"]["result"]
        n = math.ceil((end - start).total_seconds() / step_s)
        out: list[float | None] = [None] * n
        if result:
            for ts, v in result[0]["values"]:
                i = round((float(ts) - start.timestamp()) / step_s)
                if 0 <= i < n and not math.isnan(float(v)):
                    out[i] = float(v)
        return out

    async def pod_labels(self, service, pod):
        selector = f'pod=~"{service}-.*"' if service else f'pod="{pod}"'
        r = await self.http.get("/api/v1/query", params={"query": f"kube_pod_labels{{{selector}}}"})
        r.raise_for_status()
        out = {}
        for item in r.json()["data"]["result"]:
            m = item["metric"]
            out[m["pod"]] = {k.removeprefix("label_"): v for k, v in m.items() if k.startswith("label_")}
        return out
