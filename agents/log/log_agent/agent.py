"""Log 에이전트 본체: Loki → Drain3 → 빈도 규칙 → detection 카드, 예측 카드, 조회 도구.

1차 범위 (통합 연동 명세 v1 8절): detection · get_evidence · get_templates. prediction 은 고정 확률 (mock).
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from aiops_common.envelope import IdGen, evidence, from_iso, make_card, now_utc, response, to_iso
from aiops_common.policy import Policy
from aiops_common.rca_client import RcaClient

from .peers import MAX_TRACE_IDS, MetricProbe, TraceChecker, summarize_traces, trace_id_of
from .source import LogSource, parse_k8s_event
from .templates import ERROR_LEVELS, TemplateBook, drop_noise, level_of

log = logging.getLogger(__name__)


@dataclass
class TemplateCount:
    template_id: str
    text: str
    count: int
    baseline: float  # 같은 길이 창으로 환산한 평소 횟수

    @property
    def ratio(self) -> float:
        return (self.count + 1) / (self.baseline + 1)


# common/evidence_codes.yaml 의 Log 코드. 앞에서부터 처음 맞는 것.
# ponytail: 원문 키워드 매칭, 2차 모델(CNN) 들어오면 분류 결과로 교체
EV_KEYWORDS = (
    ("EV-06", ("oomkilled", "outofmemory", "out of memory", "back-off restarting")),
    ("EV-10", ("timeout", "timed out", "connection refused", "connection reset", "unreachable",
               "pool exhausted", "broken pipe")),
    ("EV-11", ("config", "failed to start", "startup", "bean creation", "missing property", "invalid value")),
)


# K8s 이벤트 reason → 증거 코드 (evidence_codes.yaml: EV-06 OOMKilled·재시작, EV-08 노드 압박·Evicted). 그 밖의 reason 은 context 에만
K8S_EV_CODES = {"OOMKilled": "EV-06", "OOMKilling": "EV-06", "BackOff": "EV-06", "CrashLoopBackOff": "EV-06",
                "Evicted": "EV-08", "Preempting": "EV-08", "NodeNotReady": "EV-08"}


def ev_code_for(tc: TemplateCount) -> str | None:
    text = tc.text.lower()
    for code, words in EV_KEYWORDS:
        if any(w in text for w in words):
            return code
    return "EV-09" if tc.baseline == 0 else None  # 평소에 없던 템플릿 = 처음 보는 에러


QUIET = timedelta(minutes=5)   # 같은 서비스 예측 카드 중복 억제 (Metric 과 같은 값, RCA escalated_close_s 600초보다 짧게)
HISTORY_SEQ = 256              # 예측 모델 입력: 최근 템플릿 256개 (model.SEQ 와 같게)
HISTORY_LEN = 4096             # 보관 줄 수 — 최근 60초 로그 양도 여기서 센다 (분당 4천 줄 넘는 서비스면 늘리기)
HISTORY_WIN = timedelta(minutes=10)
RETAIN = timedelta(hours=3)    # 분 단위 횟수 보관 — RCA get_evidence 구간(장애 20분 전~지금) + 평소 60분을 메모리에서 답하려고


class FixedLogPredictor:
    """1차 mock: 서비스별 고정 확률. 'ts-order-service:15:0.82'"""

    def __init__(self, spec: str = ""):
        self.table: dict[str, tuple[int, float]] = {}
        for item in filter(None, (s.strip() for s in spec.split(","))):
            service, horizon, prob = item.split(":")
            self.table[service] = (int(horizon), float(prob))

    async def predict(self, service: str, at: datetime, history=None) -> tuple[int, float] | None:
        return self.table.get(service)


class LogAgent:
    def __init__(
        self,
        source: LogSource,
        rca: RcaClient,
        policy: Policy | None = None,
        ids: IdGen | None = None,
        book: TemplateBook | None = None,
        predictor=None,  # FixedLogPredictor | model.CnnLogPredictor
        clock: Callable[[], datetime] = now_utc,
        k8s_events: LogSource | None = None,
        metric: MetricProbe | None = None,
        trace: TraceChecker | None = None,
    ):
        self.source = source
        self.metric = metric  # 에러가 지표에도 보이는지 (보이면 Metric 카드에 맡김). 없으면 확인 안 함
        self.trace = trace  # 로그에 찍힌 trace_id 를 trace.check_trace_ids 로 확인. 없으면 확인 안 함
        self.k8s_events = k8s_events  # event exporter 가 Loki 에 넣은 K8s 이벤트. 없으면 get_k8s_reasons 는 빈 목록
        self.rca = rca
        self.policy = policy or Policy()
        self.ids = ids or IdGen("log")
        self.book = book or TemplateBook()
        self.predictor = predictor or FixedLogPredictor()
        self.clock = clock
        # 서비스 → 분 단위 시각 → 템플릿별 횟수
        self._counts: dict[str, dict[datetime, Counter]] = defaultdict(lambda: defaultdict(Counter))
        self._levels: dict[str, str] = {}  # 템플릿 → 처음 본 로그 레벨
        self._cursor: dict[str, datetime] = {}
        self._since: dict[str, datetime] = {}  # 서비스 → 횟수를 처음 모은 시각 (이 뒤 구간은 Loki 안 읽고 메모리로 답함)
        self._active: dict[str, set[str]] = defaultdict(set)  # 이미 카드를 보낸, 아직 높은 템플릿
        self._last_pred: dict[str, tuple[datetime, float]] = {}  # 서비스 → 마지막 예측 카드 (시각, 확률)
        self._recent: dict[str, deque] = defaultdict(lambda: deque(maxlen=HISTORY_LEN))  # 서비스 → 최근 (시각, 템플릿) — 예측 모델 입력
        # 서비스 → 템플릿 → 최근 (시각, trace_id). 카드 만들 때 trace.check_trace_ids 로 넘긴다
        self._trace_ids: dict[str, dict[str, deque]] = defaultdict(lambda: defaultdict(lambda: deque(maxlen=50)))

    # ------------------------------------------------------------ 수집

    @staticmethod
    def _minute(t: datetime) -> datetime:
        return t.replace(second=0, microsecond=0)

    def _add(self, service: str, at: datetime, line: str) -> str:
        tid = self.book.add(line)
        lv = level_of(line)
        if lv and tid not in self._levels:
            self._levels[tid] = lv
        self._counts[service][self._minute(at)][tid] += 1
        self._recent[service].append((at, tid))
        if trace_id := trace_id_of(line):
            self._trace_ids[service][tid].append((at, trace_id))
        return tid

    async def ingest(self, service: str) -> int:
        """지난번 이후 새 로그를 읽어 템플릿 횟수에 더한다. 오래된 분은 지운다."""
        now = self.clock()
        rule = self.policy["log_detection"]
        keep = timedelta(minutes=rule["window_min"] + rule["baseline_window_min"] + 1)
        start = self._cursor.get(service, now - keep)
        lines = drop_noise(await self.source.lines(service, start, now))
        for at, line in lines:
            self._add(service, at, line)
        self._cursor[service] = now
        self._since.setdefault(service, start)
        if self._since[service] < now - RETAIN:
            self._since[service] = now - RETAIN
        for minute in [m for m in self._counts[service] if m < self._since[service]]:
            del self._counts[service][minute]
        return len(lines)

    async def _range_counts(self, service: str, start: datetime, end: datetime) -> tuple[Counter, Counter, float, dict]:
        """조회 도구용: ([start, end) 템플릿 횟수, 그 앞 평소 횟수, 평소 → 같은 길이 환산 배수, 템플릿 → 처음 본 시각).

        평소 = start 앞 baseline_window_min 분. 수집해 둔 분 단위 횟수로 답한다 — Loki 를 다시 읽고 Drain3 를 다시 돌리면
        로그가 많은 서비스는 RCA 제한 10초를 넘는다 (11/25 통합 테스트 order). 아직 안 모은 구간이면 Loki 에서 읽는다.
        ponytail: 메모리 쪽은 분 단위·마지막 수집(최대 60초 전)까지만. 초 단위가 필요하면 Loki 경로로.
        """
        bw = timedelta(minutes=self.policy["log_detection"]["baseline_window_min"])
        since = self._since.get(service)
        if since is not None and start >= since + timedelta(minutes=1):
            base_start = max(start - bw, since)
            recent, base, first_seen = Counter(), Counter(), {}
            for minute in sorted(self._counts[service]):
                c = self._counts[service][minute]
                if start <= minute < end:
                    recent.update(c)
                    for tid in c:
                        first_seen.setdefault(tid, minute)
                elif base_start <= minute < start:
                    base.update(c)
            return recent, base, (end - start) / (start - base_start), first_seen
        recent, base, first_seen = Counter(), Counter(), {}
        for at, line in drop_noise(await self.source.lines(service, start, end)):
            tid = self.book.add(line)
            recent[tid] += 1
            first_seen.setdefault(tid, at)
            if (lv := level_of(line)) and tid not in self._levels:
                self._levels[tid] = lv
        for _, line in drop_noise(await self.source.lines(service, start - bw, start)):
            base[self.book.add(line)] += 1
        return recent, base, (end - start) / bw, first_seen

    def _sum(self, service: str, start: datetime, end: datetime) -> Counter:
        total: Counter = Counter()
        for minute, c in self._counts[service].items():
            if start <= minute < end:
                total.update(c)
        return total

    def window_counts(self, service: str, at: datetime) -> list[TemplateCount]:
        """최근 window_min 분 횟수와, 그 앞 baseline_window_min 분을 같은 길이로 환산한 평소 횟수."""
        rule = self.policy["log_detection"]
        w, bw = rule["window_min"], rule["baseline_window_min"]
        end = self._minute(at) + timedelta(minutes=1)
        recent = self._sum(service, end - timedelta(minutes=w), end)
        base = self._sum(service, end - timedelta(minutes=w + bw), end - timedelta(minutes=w))
        return [
            TemplateCount(tid, self.book.text(tid) or "", n, round(base[tid] * w / bw, 2))
            for tid, n in recent.items()
        ]

    # ------------------------------------------------------------ 탐지 · 예측

    def _evidence(self, tc: TemplateCount, window_min: int, ev_code: str | None = None) -> dict:
        return evidence(
            self.ids.evidence_id(),
            f"{tc.template_id} \"{tc.text[:80]}\" {window_min}분 {tc.count}회 (평소 {tc.baseline:g}회)",
            {"template_id": tc.template_id, "count": tc.count, "baseline": tc.baseline},
            ev_code=ev_code or ev_code_for(tc),
        )

    async def detect(self, service: str) -> dict | None:
        """ERROR · FATAL 템플릿 10분 횟수가 평소의 3배 이상이면 detection 카드. 같은 템플릿은 내려갔다 다시 오를 때만."""
        new_lines = await self.ingest(service)
        at = self.clock()
        rule = self.policy["log_detection"]
        hot = []
        still_high = set()
        errors = []
        for tc in self.window_counts(service, at):
            if self._levels.get(tc.template_id) not in ERROR_LEVELS:
                continue
            errors.append(tc)
            if tc.count >= rule["min_count"] and tc.count >= rule["ratio"] * tc.baseline:
                still_high.add(tc.template_id)
                if tc.template_id not in self._active[service]:
                    hot.append(tc)
        self._active[service] = still_high
        # 판단 기록 (서비스마다 1분에 한 줄, Metric "예측 …" 줄과 같은 역할): 11/29 엔 카드가 0장이었는데 기준 미달인지 알 수 없었다
        top = max(errors, key=lambda tc: tc.ratio, default=None)
        log.info("탐지 %s 새 줄 %d · %d분 ERROR·FATAL 템플릿 %d개 · 최고 %s · 기준 %d회 이상·평소 %g배 · 새로 넘음 %d",
                 service, new_lines, rule["window_min"], len(errors),
                 f'{top.template_id} {top.count}회 (평소 {top.baseline:g}회) "{top.text[:60]}"' if top else "없음",
                 rule["min_count"], rule["ratio"], len(hot))
        if not hot:
            return None
        window = timedelta(minutes=rule["window_min"])
        if await self._visible_in_metrics(service, at - window, at):
            return None
        hot.sort(key=lambda tc: -tc.ratio)
        evidence_items = []
        for tc in hot:
            ev = self._evidence(tc, rule["window_min"])
            if (traces := await self._check_traces(service, tc.template_id, at - window)) is not None:
                ev["data"]["trace_check"] = traces
            evidence_items.append(ev)
        card = make_card(
            msg_id=self.ids.msg_id(service, at), type="detection", source="log", service=service,
            observed_at=at, basis="trend", evidence=evidence_items,
        )
        await self.rca.report_evidence(card)
        return card

    async def _visible_in_metrics(self, service: str, start: datetime, end: datetime) -> bool:
        """명세: Log detection 은 지표에 안 보이는 에러만. 같은 구간 에러율이 정상 기준을 넘으면 Metric 카드에 맡긴다.
        Metric 이 없거나 응답이 없으면 False (카드를 보낸다)."""
        if self.metric is None:
            return False
        rate = await self.metric.error_rate(service, start, end)
        if rate is None or rate <= self.policy["normal"]["max_error_rate"]:
            return False
        log.info("%s 로그 에러 급증이 지표에도 보임 (에러율 %.4f) → Log detection 카드 생략", service, rate)
        return True

    async def _check_traces(self, service: str, template_id: str, since: datetime) -> dict | None:
        """그 템플릿 로그에 찍힌 최근 trace_id 를 Trace 에 확인. trace_id 가 없거나 Trace 가 응답하지 않으면 None."""
        if self.trace is None:
            return None
        ids = list(dict.fromkeys(t for at, t in reversed(self._trace_ids[service][template_id]) if at >= since))
        if not ids:
            return None
        results = await self.trace.check(service, ids[:MAX_TRACE_IDS], self.rca.incidents.get(service))
        return None if results is None else summarize_traces(results)

    def history(self, service: str, at: datetime) -> tuple[list[str], float]:
        """예측 모델 입력: (최근 10분 안 템플릿 번호 최대 256개, 로그 양 = 최근 60초 줄 수 / 평소 분당 줄 수).
        평소 = 탐지 기준 기간(baseline_window_min, 최근 10분 앞)에서 기록이 있는 분들의 평균. 기록이 없으면 1.0(평소와 같다고 봄)."""
        tids = [t for a, t in self._recent[service] if at - HISTORY_WIN <= a < at][-HISTORY_SEQ:]
        last60 = sum(1 for a, _ in self._recent[service] if at - timedelta(seconds=60) <= a < at)
        rule = self.policy["log_detection"]
        end = self._minute(at) - timedelta(minutes=rule["window_min"])
        start = end - timedelta(minutes=rule["baseline_window_min"])
        minutes = [sum(c.values()) for m, c in self._counts[service].items() if start <= m < end]
        if not minutes:
            return tids, 1.0
        return tids, last60 / max(sum(minutes) / len(minutes), 1.0)

    async def predict(self, service: str) -> dict | None:
        """1분마다. 확률이 θ(초안 0.5) 이상이면 prediction 카드. 늘고 있는 템플릿을 증거로 붙인다.
        중복 억제 (E, 10/6): 10분 안에는 다시 안 보냄, 단 확률이 0.1 넘게 오르면 보냄."""
        at = self.clock()
        pred = await self.predictor.predict(service, at, self.history(service, at))
        if not pred or pred[1] < self.policy["send_floor"]["log_prediction"]:
            return None
        horizon, prob = pred
        last = self._last_pred.get(service)
        if last and at - last[0] < QUIET and prob <= last[1] + 0.1:
            return None
        self._last_pred[service] = (at, prob)
        rising = sorted((tc for tc in self.window_counts(service, at) if tc.count > tc.baseline), key=lambda tc: -tc.ratio)
        card = make_card(
            msg_id=self.ids.msg_id(service, at), type="prediction", source="log", service=service,
            observed_at=at, basis="pattern", context={"model_ver": getattr(self.predictor, "model_ver", "fixed-v0")},
            evidence=[self._evidence(tc, self.policy["log_detection"]["window_min"], "EV-16") for tc in rising[:3]],
            horizon_min=horizon, probability=prob,
        )
        await self.rca.report_evidence(card)
        return card

    # ------------------------------------------------------------ 조회 도구

    async def get_evidence(
        self, service: str, incident_id: str | None, from_: str, to: str, top_n: int = 5, msg_id: str | None = None,
    ) -> dict:
        """[from, to) 에서 평소보다 늘어난 템플릿 상위 N. 평소 = from 앞 baseline_window_min 분을 같은 길이로 환산."""
        start, end = from_iso(from_), from_iso(to)
        span = end - start
        if span.total_seconds() <= 0:
            raise ValueError("to 는 from 보다 뒤여야 함")
        recent, base, scale, _ = await self._range_counts(service, start, end)
        found = [
            TemplateCount(tid, self.book.text(tid) or "", n, round(base[tid] * scale, 2))
            for tid, n in recent.items() if n > base[tid] * scale
        ]
        found.sort(key=lambda tc: -tc.ratio)
        minutes = max(1, round(span.total_seconds() / 60))
        items = []
        for tc in found[:top_n]:
            ev = self._evidence(tc, minutes)
            ev["data"]["text"] = tc.text
            items.append(ev)
        return response(
            msg_id=self.ids.msg_id(service), reply_to=msg_id, source="log", service=service,
            incident_id=incident_id, evidence=items,
        )

    async def get_weak_precursors(
        self, service: str, incident_id: str | None, from_: str, to: str, top_n: int = 10, msg_id: str | None = None,
    ) -> dict:
        """[from, to) 에서 평소보다 늘었지만 detection 카드 기준에는 못 미친 템플릿 (Knowledge 사건 정리용).

        평소 = from 앞 baseline_window_min 분을 같은 길이로 환산하고, 평소의 weak_ratio 배 이상 는 것만 본다.
        ERROR · FATAL 템플릿이 카드 기준(min_count 이상이고 평소의 ratio 배 이상)을 넘었으면 이미 카드로 갔으므로 뺀다.
        """
        start, end = from_iso(from_), from_iso(to)
        span = end - start
        if span.total_seconds() <= 0:
            raise ValueError("to 는 from 보다 뒤여야 함")
        rule = self.policy["log_detection"]
        recent, base, scale, first_seen = await self._range_counts(service, start, end)
        found = []
        for tid, n in recent.items():
            tc = TemplateCount(tid, self.book.text(tid) or "", n, round(base[tid] * scale, 2))
            if n <= tc.baseline or n < rule["weak_ratio"] * tc.baseline:
                continue  # 평소와 비슷함
            if self._levels.get(tid) in ERROR_LEVELS and n >= rule["min_count"] and n >= rule["ratio"] * tc.baseline:
                continue  # 카드 기준을 넘음 = 약한 전조가 아님
            found.append(tc)
        found.sort(key=lambda tc: -tc.ratio)
        precursors = [
            {"template_id": tc.template_id, "text": tc.text, "count": tc.count, "baseline": tc.baseline,
             "first_seen_at": to_iso(first_seen[tc.template_id])}
            for tc in found[:top_n]
        ]
        return response(
            msg_id=self.ids.msg_id(service), reply_to=msg_id, source="log", service=service,
            incident_id=incident_id, context={"precursors": precursors},
        )

    def get_templates(self, template_ids: list[str]) -> dict:
        """{T0042: "원문"} 사전 그대로 (RCA mock · Knowledge 명세 모양). 모르는 번호는 null."""
        return {tid: self.book.text(tid) for tid in template_ids}

    async def get_k8s_reasons(self, service: str, from_: str, to: str, msg_id: str | None = None) -> dict:
        """[from, to) 의 이 서비스 파드 Warning 이벤트 (OOMKilling · BackOff · Evicted …). (파드, reason) 별 첫 시각과 횟수."""
        start, end = from_iso(from_), from_iso(to)
        seen: dict[tuple[str, str], dict] = {}
        for at, line in await self.k8s_events.lines(service, start, end) if self.k8s_events else []:
            ev = parse_k8s_event(line)
            if not ev or not ev[0].startswith(f"{service}-"):
                continue
            if ev in seen:
                seen[ev]["count"] += 1
            else:
                seen[ev] = {"pod": ev[0], "reason": ev[1], "at": to_iso(at), "count": 1}
        reasons = list(seen.values())
        items = [
            evidence(self.ids.evidence_id(), f"{r['pod']} {r['reason']} {r['count']}회 (처음 {r['at']})",
                     {"pod": r["pod"], "reason": r["reason"], "count": r["count"], "at": r["at"]},
                     ev_code=K8S_EV_CODES[r["reason"]])
            for r in reasons if r["reason"] in K8S_EV_CODES
        ]
        return response(
            msg_id=self.ids.msg_id(service), reply_to=msg_id, source="log", service=service,
            context={"reasons": reasons}, evidence=items,
        )
