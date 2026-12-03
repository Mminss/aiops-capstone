"""Metric 에이전트 본체: 소진율 → detection 카드, 예측 카드, 조회 도구, 조치 검증.

1차 범위 (통합 연동 명세 v1 8절): 소진율 detection · get_burn_rate · get_series · get_job_type ·
검증 sprt(매초, 조기 판정) · fixed(30 · 60 · 120초). prediction 은 고정 확률 (mock).
"""
from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from aiops_common.envelope import IdGen, evidence, from_iso, make_card, now_utc, response, to_iso
from aiops_common.policy import Policy
from aiops_common.rca_client import RcaClient

from .source import SERIES_METRICS, MetricSource

log = logging.getLogger(__name__)

WINDOWS = {"1h": 3600, "6h": 6 * 3600, "3d": 3 * 86400}
LEVEL_BY_WINDOW = {"1h": 3, "6h": 2, "3d": 1}
MAX_SERIES_S = 3600
RESTART_WINDOW_S = 120
STRONG_PRED = 0.7  # mem_mib 예측은 이 확률 이상이면 한 분만이어도 카드를 보냄 (RCA cause_rules strong_prediction 과 같은 값). p99 는 늘 2분 연속  # 재시작 탐지 창 (kube-state-metrics 수집 간격보다 넉넉히)
PRED_WATCH = timedelta(minutes=30)  # 조치 검증: 이 안에 보낸 예측 카드가 있으면 그 지표 확률로 판정 (verify forecast)
# 같은 서비스·지표 예측 카드 중복 억제 (Log 와 같은 규칙: 5분 안엔 확률이 0.1 넘게 올라야 다시).
# RCA escalated_close_s(600초)보다 짧아야 한다: 11/29 route 는 10분이라 장애가 이어지는데 다음 카드(20:28:21)가
# RCA 가 INC-007 을 닫은 시각(20:28:19)보다 2초 늦어 INC-008 로 쪼개졌다
QUIET = timedelta(minutes=5)
RESTART_QUIET = timedelta(minutes=10)  # 재시작 탐지 카드는 서비스별 10분에 한 장
NORMAL = "normal"


def _percentile(values: list[float], q: float) -> float | None:
    """선형 보간 백분위수. 값이 없으면 None."""
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * q / 100
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return round(s[lo] + (s[hi] - s[lo]) * (k - lo), 4)


@dataclass
class Prediction:
    horizon_min: int
    probability: float
    model_ver: str = "fixed-v0"
    metric: str = "p99_ms"          # 기준을 넘을 것으로 본 지표 (p99_ms · mem_mib)
    recovering: bool = False        # 문맥 안에서 기준을 넘었다가 지금은 내려와 오르지 않는 중 → 카드 안 보냄


RECOVER_TAIL = 10   # 회복 판정: 최근 10칸과 그 앞 10칸 평균 비교 (worker01 30초 칸 = 5분씩)


def recovering(values: list[float], thr: float) -> bool:
    """장애가 지나간 뒤인가. 문맥 안에서 기준을 넘은 적이 있고, 지금은 기준 아래이며, 최근 평균이 앞보다 기준의 20% 넘게 오르지 않음.
    11/25: 장애 제거 뒤에도 문맥 30분에 장애 구간이 남아 확률이 0.3 위 (auth 0.94 → 0.56) → RCA 장애가 닫히고 다시 열림.
    11/29 route: 장애 뒤 평소값(50ms 안팎)끼리 비교하니 10% 흔들림에 판정이 꺼졌다 켜졌다 → 20:45 카드 → INC-009.
    최근 값이 모두 기준의 절반 아래면 조금 오르더라도 회복 중으로 본다.
    12/02 auth(#69): 장애 뒤 p99 가 470ms 근처(기준 778ms 의 0.6)에 머물러 10% 흔들림에 판정이 꺼졌다 켜졌다 → INC-003.
    그래서 "다시 오름"은 비율이 아니라 5분 평균이 기준의 20% 넘게 오를 때만 본다.
    ponytail: 회복 중 30분 안에 같은 지표가 기준 절반 아래에서 다시 오르거나, 5분에 기준의 20% 미만씩 천천히 오르면 못 봄 — 그땐 탐지 카드가 맡음."""
    if len(values) < 2 * RECOVER_TAIL or max(values) < thr or values[-1] >= thr:
        return False
    tail, before = values[-RECOVER_TAIL:], values[-2 * RECOVER_TAIL:-RECOVER_TAIL]
    return max(tail) < 0.5 * thr or (sum(tail) - sum(before)) / RECOVER_TAIL <= 0.2 * thr


class FixedPredictor:
    """1차 mock: 서비스별 고정 확률. 'ts-order-service:10:0.78,ts-route-service:20:0.4'"""

    def __init__(self, spec: str = ""):
        self.table: dict[str, list[Prediction]] = {}
        for item in filter(None, (s.strip() for s in spec.split(","))):
            service, horizon, prob = item.split(":")
            self.table.setdefault(service, []).append(Prediction(int(horizon), float(prob)))

    async def predict(self, service: str, at: datetime) -> list[Prediction]:
        return self.table.get(service, [])


class MetricAgent:
    def __init__(
        self,
        source: MetricSource,
        rca: RcaClient,
        policy: Policy | None = None,
        ids: IdGen | None = None,
        predictor: FixedPredictor | None = None,
        clock: Callable[[], datetime] = now_utc,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ):
        self.source = source
        self.rca = rca
        self.policy = policy or Policy()
        self.ids = ids or IdGen("metric")
        self.predictor = predictor or FixedPredictor()
        self.clock = clock
        self.sleep = sleep
        self._level: dict[str, int] = {}  # 서비스별 마지막으로 알린 소진율 단계
        self._last_restart: dict[str, datetime] = {}  # 서비스별 마지막 재시작 탐지 카드 시각
        self._prev_prob: dict[tuple[str, str, int], float] = {}  # (서비스, 지표, 몇 분 앞) → 직전 1분 예측 확률
        self._last_pred: dict[tuple[str, str], tuple[datetime, float]] = {}  # (서비스, 지표) → 마지막 예측 카드 (시각, 확률)
        self._verifications: set[asyncio.Task] = set()

    # ------------------------------------------------------------ 소진율

    async def burn_rate(self, service: str, at: datetime | None = None) -> dict[str, dict[str, float | None]]:
        """{availability: {1h, 6h, 3d}, latency: {...}} — 배수 (1 = 오류 예산을 딱 맞게 씀)."""
        at = at or self.clock()
        slo = self.policy["slo"]
        budgets = {"availability": 1 - slo["availability_target"], "latency": 1 - slo["latency_target"]}
        kinds = {"availability": "error", "latency": "slow"}
        out: dict[str, dict[str, float | None]] = {}
        for name, kind in kinds.items():
            out[name] = {}
            for w, sec in WINDOWS.items():
                r = await self.source.ratio(service, kind, sec, at)
                out[name][w] = None if r is None else round(r / budgets[name], 2)
        return out

    def level_of(self, burn: dict[str, dict[str, float | None]]) -> tuple[int, list[tuple[str, str, float, float]]]:
        """넘은 경계 중 가장 높은 단계와, 넘은 (벌, 창, 값, 경계) 목록."""
        bounds = self.policy["burn_rate_levels"]
        crossed = []
        for name, by_window in burn.items():
            for w, v in by_window.items():
                if v is not None and v >= bounds[w]:
                    crossed.append((name, w, v, bounds[w]))
        level = max((LEVEL_BY_WINDOW[w] for _, w, _, _ in crossed), default=0)
        return level, crossed

    async def detect(self, service: str) -> dict | None:
        """10초마다 부른다. 경계를 처음 넘거나 더 높은 경계로 올라갈 때, 또는 방금 재시작(OOMKilled 등)이 났을 때 카드를 보낸다.
        재시작: 11/25 order OOM 은 소진율이 경계를 안 넘어 EV-06 이 RCA 에 갈 카드가 없었다 → 10분에 한 장."""
        at = self.clock()
        burn = await self.burn_rate(service, at)
        level, crossed = self.level_of(burn)
        # 켜고 첫 판정: 3d(L1)는 이미 알린 것으로 친다. 단계는 메모리에만 있어서 재시작하면 지난 테스트가 남긴 3d 소진율로
        # 바로 L1 카드가 갔다 (12/02 1203 INC-005 · 12/03 1203b INC-002·003, 1h·6h 는 0~0.08). 켤 때 1h·6h 를 넘고 있으면 보낸다
        prev = self._level.get(service, min(level, LEVEL_BY_WINDOW["3d"]))
        self._level[service] = level  # 내려가면 기억도 내려서 다시 오를 때 보낸다
        last = self._last_restart.get(service)
        restarted = not (last and at - last < RESTART_QUIET) and bool(
            await self.source.instant(service, "restarts", RESTART_WINDOW_S, at))
        if level <= prev and not restarted:
            return None
        if restarted:
            self._last_restart[service] = at
        ev = []
        for name, w, v, bound in sorted(crossed, key=lambda c: -LEVEL_BY_WINDOW[c[1]]):
            label = "가용성" if name == "availability" else "지연"
            ev.append(evidence(
                self.ids.evidence_id(),
                f"{label} {w} 소진율 {v}배 (경계 {bound})",
                {"metric": f"burn_rate_{name}_{w}", "value": v, "baseline": bound},
                ev_code="EV-02" if name == "availability" else "EV-01",  # 에러율 상승 / p99 지연 급증
            ))
        ev += await self.trend_evidence(service, at)
        card = make_card(
            msg_id=self.ids.msg_id(service, at), type="detection", source="metric", service=service,
            observed_at=at, basis="trend", burn_rate=burn, evidence=ev,
        )
        await self.rca.report_evidence(card)
        return card

    # ------------------------------------------------------------ 예측

    async def trend_evidence(self, service: str, at: datetime) -> list[dict]:
        """최근 20분 동안 눈에 띄게 오른 지표를 증거로 붙인다 (RCA 원인 규칙이 ev_code 로 셈)."""
        out = []
        restarts = await self.source.instant(service, "restarts", 1200, at)
        if restarts:
            out.append(evidence(
                self.ids.evidence_id(), f"재시작 20분간 {restarts:.0f}회",
                {"metric": "restarts", "value": restarts, "baseline": 0}, ev_code="EV-06",
            ))
        # ponytail: 20분 전 대비 고정 배수, 계절성 기준선(푸리에 피처) 들어오면 교체
        # 배수 + 최소 증가폭: 부하가 낮을 때 0→0코어, 3→5rps 같은 흔들림에 증거가 붙지 않게
        for metric, unit, code, factor, min_delta in (
            ("mem_mib", "MiB", "EV-05", 1.2, 30), ("cpu_cores", "코어", "EV-04", 1.2, 0.1), ("p99_ms", "ms", "EV-01", 1.2, 50),
            ("rps", "rps", "EV-03", 1.5, 5),  # 요청 수 급증 — memory_leak 반증이라 조금 높게
        ):
            now_v = await self.source.instant(service, metric, 60, at)
            if metric == "rps":
                # 11/26 INC-001: 평소 사인파 부하(30분 주기)가 오르는 구간에서 4→12rps 가 EV-03 → memory_leak 기각.
                # 60~20분 전 40분 구간의 최고값과 비교: 한 주기가 들어 있어 평소 고점은 넘지 않고, 진짜 급증만 넘는다
                past = await self.source.series(service, metric, at - timedelta(minutes=60), at - timedelta(minutes=20), 60)
                before = max((v for v in past if v is not None), default=None)
            else:
                before = await self.source.instant(service, metric, 60, at - timedelta(minutes=20))
            if now_v is None or not before or now_v < before * factor or now_v - before < min_delta:
                continue
            out.append(evidence(
                self.ids.evidence_id(),
                f"{metric} {before:.0f}{unit} → {now_v:.0f}{unit}, "
                + ("60~20분 전 최고 대비 급증" if metric == "rps" else "20분간 우상향"),
                {"metric": metric, "value": round(now_v, 2), "baseline": round(before, 2)},
                ev_code=code,
            ))
        return out

    async def predict(self, service: str) -> list[dict]:
        """1분마다 부른다. 확률이 전송 하한(0.3) 이상인 것만 보낸다. 2분 연속일 때만 — mem_mib 만 0.7 이상이면 한 분에 바로.
        중복 억제: 같은 지표는 5분 안에 다시 안 보냄, 단 확률이 0.1 넘게 오르면 보냄."""
        at = self.clock()
        floor = self.policy["send_floor"]["metric_prediction"]
        cards = []
        preds = []
        for p in await self.predictor.predict(service, at):
            # 하한 아래도 남긴다: 평소 모델이 도는지 로그로 확인 (서비스·지표마다 1분에 한 줄)
            log.info("예측 %s %s %d분 확률 %.3f (하한 %.2f) %s%s", service, p.metric, p.horizon_min, p.probability, floor,
                     p.model_ver, " 회복 중 → 카드 안 보냄" if p.recovering else "")
            last = self._last_pred.get((service, p.metric))
            prev = self._prev_prob.get((service, p.metric, p.horizon_min), 0.0)
            # 회복 중인 분은 "직전 분"으로 치지 않는다 (12/03 1203b INC-006: auth 장애 뒤 0.6~0.7 이 14분 회복 중이다가
            # 18:06 한 분만 회복 판정이 풀려 직전 0.617 과 2분 연속으로 보고 카드 → 오경보). 회복이 풀린 뒤 2분 연속이어야 보냄
            self._prev_prob[(service, p.metric, p.horizon_min)] = 0.0 if p.recovering else p.probability
            # 11/26 INC-006: 요청이 적은 auth 에서 확률이 한 분만 0.406·0.616 으로 튐 → 오탐.
            # 0.7 (RCA strong_prediction) 미만은 2분 연속 하한 이상일 때만 보낸다
            # 12/02 1203 INC-008·010: 다른 서비스 장애 중 auth 0.708·route 0.916 이 한 분만 튀고 바로 0.03 → 오경보.
            # 실제 지연 장애는 0.787→0.803, 0.707→0.999 로 이어져 p99 는 0.7 이상도 2분 연속만 (탐지 1분 늦어짐).
            # mem 은 그대로: 12/02 order 0.997 한 분 뒤 A3 로 한도가 올라 다음 분이 0 — 2분을 기다리면 조치가 늦다.
            steady = prev >= floor or (p.metric == "mem_mib" and p.probability >= STRONG_PRED)
            if p.probability >= floor and steady and not p.recovering and not (last and at - last[0] < QUIET and p.probability <= last[1] + 0.1):
                preds.append(p)
        if not preds:
            return cards
        burn = await self.burn_rate(service, at)
        ev = await self.trend_evidence(service, at)
        for p in preds:
            self._last_pred[(service, p.metric)] = (at, p.probability)
            card = make_card(
                msg_id=self.ids.msg_id(service, at), type="prediction", source="metric", service=service,
                observed_at=at, basis="pattern", burn_rate=burn, context={"model_ver": p.model_ver, "metric": p.metric},
                evidence=ev + await self._prediction_evidence(service, at, p, ev),
                horizon_min=p.horizon_min, probability=p.probability,
            )
            await self.rca.report_evidence(card)
            cards.append(card)
        return cards

    async def _prediction_evidence(self, service: str, at: datetime, p: Prediction, trend: list[dict]) -> list[dict]:
        """예측 자체를 증거로: EV-17 (SLO 위반 예측). mem 예측이고 20분 전보다 메모리가 올랐으면 EV-05 (메모리 우상향) —
        trend_evidence 의 1.2배 규칙은 누수 초반엔 못 넘어서 (11/25 통합 테스트: 첫 예측 카드에 EV-05 없음 → 원인 불명)."""
        out = [evidence(
            self.ids.evidence_id(), f"{p.metric} {p.horizon_min}분 안 기준 초과 확률 {p.probability:.2f}",
            {"metric": p.metric, "value": p.probability, "horizon_min": p.horizon_min, "model_ver": p.model_ver},
            ev_code="EV-17",
        )]
        if p.metric == "mem_mib" and not any(e["ev_code"] == "EV-05" for e in trend):
            now_v = await self.source.instant(service, "mem_mib", 60, at)
            before = await self.source.instant(service, "mem_mib", 60, at - timedelta(minutes=20))
            if now_v is not None and before and now_v > before:
                out.append(evidence(
                    self.ids.evidence_id(), f"mem_mib {before:.0f}MiB → {now_v:.0f}MiB, 상승 중 + 기준 초과 예측",
                    {"metric": "mem_mib", "value": round(now_v, 2), "baseline": round(before, 2)}, ev_code="EV-05",
                ))
        return out

    # ------------------------------------------------------------ 조회 도구

    async def get_burn_rate(self, service: str, msg_id: str | None = None) -> dict:
        at = self.clock()
        return response(
            msg_id=self.ids.msg_id(service, at), reply_to=msg_id, source="metric", service=service,
            observed_at=to_iso(at), **await self.burn_rate(service, at),  # availability · latency 최상위 (RCA mock 모양)
        )

    async def get_series(
        self, service: str, metrics: list[str], from_: str, to: str, step_s: int = 5, msg_id: str | None = None,
    ) -> dict:
        start, end = from_iso(from_), from_iso(to)
        if end <= start:
            raise ValueError("to 는 from 보다 뒤여야 함")
        start = max(start, end - timedelta(seconds=MAX_SERIES_S))  # 최대 1시간: 넘으면 최근 1시간만 (context.start 로 알림)
        bad = [m for m in metrics if m not in SERIES_METRICS]
        if bad:
            raise ValueError(f"모르는 지표 {bad}. 가능: {list(SERIES_METRICS)}")
        n = int((end - start).total_seconds() // step_s)
        context: dict = {"step_s": step_s, "start": to_iso(start)}
        missing: set[int] = set()
        for m in metrics:
            values = (await self.source.series(service, m, start, end, step_s))[:n]
            context[m] = [None if v is None else round(v, 4) for v in values]
            missing.update(i for i, v in enumerate(values) if v is None)
        context["missing"] = sorted(missing)  # 어느 지표든 값이 빈 칸 번호
        return response(
            msg_id=self.ids.msg_id(service), reply_to=msg_id, source="metric", service=service, context=context,
        )

    async def get_baseline(self, service: str, at: str, incident_id: str | None = None, msg_id: str | None = None) -> dict:
        """지표별 평소 p50 · p95 와, at 직전에 p95 를 처음 넘은 지표(전조). Knowledge 사건 정리용.

        기준 기간 = [at − lead − window, at − lead), 전조 구간 = [at − lead, at). 값은 모두 클수록 나쁜 쪽으로 본다.
        """
        cfg = self.policy["baseline"]
        at_dt = from_iso(at)
        lead, window, step = timedelta(minutes=cfg["lead_min"]), timedelta(minutes=cfg["window_min"]), cfg["step_s"]
        base_start, base_end = at_dt - lead - window, at_dt - lead
        metrics, precursors = [], []
        for m in SERIES_METRICS:
            base = [v for v in await self.source.series(service, m, base_start, base_end, step) if v is not None]
            p50, p95 = _percentile(base, 50), _percentile(base, 95)
            metrics.append({"metric": m, "p50": p50, "p95": p95})
            if p95 is None:
                continue
            recent = await self.source.series(service, m, base_end, at_dt, step)
            for i, v in enumerate(recent):
                if v is not None and v > p95:
                    precursors.append({"metric": m, "value": round(v, 4), "threshold": p95,
                                       "observed_at": to_iso(base_end + timedelta(seconds=step * i))})
                    break
        precursors.sort(key=lambda p: p["observed_at"])
        return response(
            msg_id=self.ids.msg_id(service), reply_to=msg_id, source="metric", service=service, incident_id=incident_id,
            context={
                "baseline_window": {"from": to_iso(base_start), "to": to_iso(base_end)},
                "metrics": metrics, "precursors": precursors,
            },
        )

    async def get_job_type(self, service: str | None = None, pod: str | None = None, msg_id: str | None = None) -> dict:
        if not service and not pod:
            raise ValueError("service 또는 pod 중 하나는 필요")
        labels = await self.source.pod_labels(service, pod)
        pods = {p: lab.get("job_type", "service") for p, lab in labels.items()}
        return response(msg_id=self.ids.msg_id(service or pod), reply_to=msg_id, source="metric", pods=pods)

    # ------------------------------------------------------------ 조치 검증 (fixed)

    async def snapshot(self, service: str, at: datetime) -> dict[str, float | None]:
        w = self.policy["normal"]["window_s"]
        err = await self.source.instant(service, "error_rate", w, at)
        p99 = await self.source.instant(service, "p99_ms", w, at)
        return {"error_rate": err, "p99_ms": p99}

    def is_normal(self, snap: dict[str, float | None]) -> bool:
        n = self.policy["normal"]
        return (snap["error_rate"] is not None and snap["error_rate"] <= n["max_error_rate"]
                and snap["p99_ms"] is not None and snap["p99_ms"] <= n["max_p99_ms"])

    @staticmethod
    def is_worse(before: dict, after: dict) -> bool:
        def up(k, slack):
            return before[k] is not None and after[k] is not None and after[k] > before[k] * 1.2 + slack
        return up("error_rate", 0.001) or up("p99_ms", 50)

    def start_verification(
        self, incident_id: str, service: str, action_id: str, target: str, parameters: dict,
        t0: str, affected_services: list[str], level: int, action_started_at: str | None = None,
    ) -> dict:
        if action_started_at:
            from_iso(action_started_at)     # 잘못된 시각은 뒤에서 조용히 죽지 말고 호출한 쪽에 바로 오류로
        task = asyncio.create_task(self.verify(
            incident_id, service, action_id, target, parameters, t0, affected_services, level, action_started_at))
        self._verifications.add(task)
        task.add_done_callback(self._verifications.discard)
        log.info("검증 시작 incident=%s action=%s t0=%s action_started_at=%s", incident_id, action_id, t0, action_started_at)
        return {"accepted": True, "max_wait_s": self.policy["verification"]["max_wait_s"]}

    async def verify(
        self, incident_id: str, service: str, action_id: str, target: str, parameters: dict,
        t0: str, affected_services: list[str], level: int, action_started_at: str | None = None,
    ) -> list[dict]:
        """조치 검증. policy verification.method 로 고른다.
        t0 = 관찰 시작(롤아웃 완료), action_started_at = 실행 직전 (없으면 t0). 조치 전 값과 예측 카드 30분은 실행 직전 기준 (#62):
        12/01 INC-001 은 실행 1분 만에 +1 인데 새 파드는 4분 뒤 Ready. t0 만 뒤로 밀면 롤아웃으로 튄 값을 "조치 전"으로 읽는다.
        forecast: 30분 안에 이 서비스 예측 카드를 보냈으면 (예측으로 연 장애), 에러율·p99 정상에 더해 그 지표의 예측 확률이
               하한 아래로 내려가야 정상. 체크포인트는 fixed 와 같음 (모델 칸이 30초라 매초 볼 필요 없음).
               11/29 INC-001·002: 에러율·p99 만 보니 메모리가 오르는 중인데도 dry-run 10초 만에 +1.
               12/01 INC-002: 조치 직전 p99 가 높아(카드 732ms) forecast 를 건너뛰고 sprt 로 10초 만에 +1
               → 조치 전 상태와 상관없이 예측 카드가 있으면 forecast.
        fixed: t0 기준 30 · 60 · 120초에 확인, 연속 2회 정상이면 +1.
        sprt : 매초 확인. "정상인가"를 베르누이로 보고 누적 로그우도비가 경계를 넘으면 +1 (조기 판정).
               조치 전보다 나쁜 게 worse_streak 초 이어지면 바로 -1.
        공통: 판정이 안 나면 max_wait_s 에 악화 -1 / 그대로 0. +1 뒤에도 끝까지 보고, 마지막에 나쁘면 revised: true 로 정정."""
        v = self.policy["verification"]
        method = v.get("method", "fixed")
        if method == "sprt":
            s = v["sprt"]
            checkpoints = list(range(1, v["max_wait_s"] + 1))
            up = math.log(s["p1"] / s["p0"])
            down = math.log((1 - s["p1"]) / (1 - s["p0"]))
            accept = math.log((1 - s["beta"]) / s["alpha"])
            early_conf = round(1 - s["alpha"], 3)
        else:
            checkpoints = v["checkpoints_s"]
        t0_dt = from_iso(t0)
        started = from_iso(action_started_at) if action_started_at else t0_dt
        before = await self.snapshot(service, started - timedelta(seconds=1))
        watch = {m for (s, m), (ts, _) in self._last_pred.items() if s == service and started - ts <= PRED_WATCH}
        if watch:
            method, checkpoints = "forecast", v["checkpoints_s"]
        normals: list[bool] = []
        sent: list[dict] = []
        decided = None
        after = before
        llr, worse_run = 0.0, 0
        send = lambda outcome, off, conf, revised: self._send_verification(  # noqa: E731
            incident_id, service, action_id, t0, outcome, off, conf, before, after, affected_services, revised, method)
        for off in checkpoints:
            wait = (t0_dt + timedelta(seconds=off) - self.clock()).total_seconds()
            if wait > 0:
                await self.sleep(wait)
            at = t0_dt + timedelta(seconds=off)
            after = await self.snapshot(service, at)
            normals.append(self.is_normal(after) and (method != "forecast" or await self._risk_gone(service, at, watch)))
            if decided is not None:
                continue
            if method == "sprt":
                # ponytail: 30초 창 값을 매초 보니 표본이 독립이 아님 → 실제 오판율은 alpha 보다 높을 수 있음.
                # 공용 서버에서 1초 창 지표가 되면 window_s 를 줄이거나, 오판율을 재서 p1·alpha 를 조정.
                llr = max(0.0, llr + (up if normals[-1] else down))   # 0 아래로는 안 내림: 조치 직후 아직 안 나은 건 정상
                worse_run = worse_run + 1 if self.is_worse(before, after) else 0
                if worse_run >= s["worse_streak"]:
                    sent.append(await send(-1, off, early_conf, False))
                    return sent                                   # 악화 확정 — RCA 가 롤백
                if len(normals) >= s["min_samples"] and llr >= accept:
                    decided = 1
                    sent.append(await send(1, off, early_conf, False))
            elif len(normals) >= 2 and normals[-1] and normals[-2]:
                decided = 1
                sent.append(await send(1, off, 0.9, False))
        last_off = checkpoints[-1]
        if decided is None:
            sent.append(await send(-1 if self.is_worse(before, after) else 0, last_off, 0.7, False))
        elif not normals[-1]:
            sent.append(await send(-1 if self.is_worse(before, after) else 0, last_off, 0.7, True))
        return sent

    async def _risk_gone(self, service: str, at: datetime, watch: set[str]) -> bool:
        floor = self.policy["send_floor"]["metric_prediction"]
        return all(p.probability < floor for p in await self.predictor.predict(service, at) if p.metric in watch)

    async def _send_verification(
        self, incident_id, service, action_id, t0, outcome, decided_at_s, confidence, before, after,
        affected_services, revised, method="fixed",
    ) -> dict:
        at = from_iso(t0) + timedelta(seconds=decided_at_s)
        side = []
        for other in affected_services:
            if other != service and not self.is_normal(await self.snapshot(other, at)):
                side.append(other)
        card = make_card(
            msg_id=self.ids.msg_id(service), type="verification", source="metric", service=service,
            incident_id=incident_id, observed_at=at,
            context={
                "action_id": action_id, "t0": t0, "outcome": outcome, "decided_at_s": decided_at_s,
                "confidence": confidence, "method": method, "revised": revised,
                "before": before, "after": after, "side_effect": side,
            },
        )
        log.info("검증 결과 incident=%s action=%s outcome=%+d revised=%s", incident_id, action_id, outcome, revised)
        await self.rca.report_verification(card)
        return card
