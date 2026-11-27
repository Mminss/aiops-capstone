"""Query Understanding: RCA query → 증거 조각 · 증거 코드 · 원인 비중 · 검색어.

RCA 는 search_cases query 를 짧은 질문이 아니라 받은 증거 detail 을 " · " 로 이어 붙여 보낸다
(agents/rca/rca/evidence.py collect). 예:
  "지연 1h 소진율 15.2배 (경계 14.4) · mem_mib 412MiB → 810MiB, 20분간 우상향 · T0042 \"Connection pool exhausted <*>\" 10분 52회 (평소 3회)"
조각마다 가리키는 원인이 다르고(증거가 섞임), 에이전트 문장 틀(20분간 · 우상향 · 평소 · 숫자)이 모든 조각에 들어간다.
그래서 "원인 단어가 있나/없나"로 점수를 매기면 섞인 증거에서 엉뚱한 원인이 1위가 된다.

여기서는 RCA 가 원인을 판단하는 방식을 따라간다.
1. 조각마다 증거 코드(EV)를 알아본다. 형식은 각 에이전트 코드 기준:
   Metric "{metric} a → b, 20분간 우상향" · "재시작 20분간 N회" · "가용성/지연 {w} 소진율" · "N분 안 SLO 위반 예측",
   Log "{template_id} \"{text}\" N분 M회 (평소 B회)" · K8s "{pod} {reason} N회 (처음 t)",
   Trace "{caller} -> {callee} p95 …" (callee 가 요청 서비스면 자기 구간 병목 = 자원 부족 쪽, 다른 서비스면 하위 의존성 쪽).
   사람이 쓴 짧은 질문("메모리 누수 같은데 …")도 같은 표로 알아본다.
2. 원인 규칙(rca/rules/cause_rules.yaml 2026-11-09)대로 증거 코드마다 원인에 점수를 준다:
   필수 1.0 · 보강 0.5 · 반박 -0.5. 같은 증거 코드는 여러 조각에 있어도 한 번만 센다 (RCA 도 있음/없음으로 본다).
   필수 증거가 둘인 원인(예: 설정 오류 = 설정 로그 + 재시작)은 둘 다 있어야 필수 점수를 다 받고, 일부만 있으면 절반이다.
   (재시작 하나만으로 설정 오류가 노드 문제와 같은 점수가 되지 않게. RCA 는 필수가 모자라면 아예 후보에서 뺀다)
3. 원인 비중 = 점수 / 가장 높은 점수 (0~1). 가장 많이 가리킨 원인이 1.0 이다.
4. 검색어(words)에서 숫자가 든 말과 에이전트 문장 틀 말을 뺀다. 어느 조각에나 들어가서 사례 점수를 부풀리기 때문이다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

K8S_NAME = re.compile(r"\b[a-z0-9]+(?:-[a-z0-9]+){2,}\b")   # ts-order-service, ts-order-service-7c9f-x2k
TOKEN = re.compile(r"\w+")   # 유니코드: 한국어 2글자 핵심어("고갈", "지연")가 많아 2글자부터 쓴다
SEPARATOR = re.compile(r"\s+·\s+|\n+")
DIGITS = re.compile(r"\d+(?:\.\d+)?")

# 에이전트 문장 틀에 늘 들어가는 말 (Metric · Log · K8s · Trace detail 형식). 증상을 구분하지 못한다.
BOILERPLATE = {
    "분간", "우상향", "평소", "처음", "경계", "소진율", "baseline", "위반", "예측", "확률", "가용성",
    "p95", "p99", "p99_ms", "ms", "회", "배", "안", "slo", "전조", "패턴", "고정", "mock", "샘플",
}

# 조각 → 증거 코드. 패턴은 소문자 조각에 적용한다. (형식 출처는 모듈 설명)
EV_PATTERNS: dict[str, re.Pattern] = {
    "EV-01": re.compile(r"p99|지연|latency|느려|slow|응답 시간"),
    "EV-02": re.compile(r"에러율|오류율|오류 증가|5xx|error rate|errors? after|가용성 \S+ 소진율"),
    "EV-03": re.compile(r"\brps\b|요청 수|요청이? .{0,14}(늘|증가|급증|몰리)|요청 급증|트래픽|traffic|request rate|부하"),
    "EV-04": re.compile(r"cpu|스로틀|throttl|자원 부족|리소스 부족"),
    "EV-05": re.compile(r"메모리|mem_mib|memory(?!\s*pressure)|heap|outofmemory|out of memory|\boom|누수|leak|gc overhead"),
    "EV-06": re.compile(r"oomkill|재시작|restart|backoff|crashloop|crash loop"),
    "EV-07": re.compile(r"connection pool|커넥션 ?풀|연결 ?풀|풀 고갈|hikari|jdbc connection|connection is not available"
                        r"|\bpool\b|db 연결|pending connection|active.{0,6}max"),
    "EV-08": re.compile(r"노드|\bnode|notready|evict|preempt|diskpressure|memorypressure|kubelet"),
    "EV-09": re.compile(r"\(평소 0회\)|처음 보는|exception|nosuchmethod|nullpointer|classcast|stack ?trace"),
    "EV-10": re.compile(r"time(d)? ?out|타임아웃|refused|connection reset|unreachable|i/o error|연결 실패|연결을 기다"),
    "EV-11": re.compile(r"설정|config|환경 ?변수|env var|property|properties|bean|failed to (start|bind)|기동 실패|startup"),
    "EV-13": re.compile(r"전파|propagat|연쇄"),
    "EV-14": re.compile(r"배포|롤아웃|rollout|deploy|이미지 v|새 버전|버전 변경|업데이트 직후"),
    "EV-16": re.compile(r"전조"),
    "EV-17": re.compile(r"slo 위반 예측|위반 예측"),
    "EV-18": re.compile(r"특정 (ip|출처|클라이언트|엔드포인트)|client=|from \d{1,3}\.\d{1,3}\.|\bip\b|ip 대역|rate limit"
                        r"|too many|\b429\b|봇|\bbot|크롤|crawl|ddos|트래픽 (집중|폭증)|출처"),
}
# 증상이 아닌 조각 (11/25 통합 테스트에서 실제로 받은 query 기준).
# - OTel 자바 에이전트가 collector 로 트레이스를 보내다 난 로그: "timeout" · "exception" 이 들어 있어 EV-10 · EV-09 로 잘못 읽힌다
# - 스택 트레이스 줄("at <*>", "... <NUM> more", "Caused by: …"): Log 가 여러 줄 예외를 줄마다 템플릿으로 나눠 따로 온다
# - 값이 안 오른 시계열("cpu_cores 0코어 → 0코어, 20분간 우상향"): 반올림으로 생긴 조각이라 증가 증거가 아니다
OTEL_NOISE = re.compile(r"otel\.javaagent|otel-collector|opentelemetry")
STACK_LINE = re.compile(r'"\s*(?:at\s|\.\.\.\s*(?:<num>|\d+)\s*more|caused by:)')
TREND = re.compile(r"(\d+(?:\.\d+)?)\s*[^\d\s→]*\s*→\s*(\d+(?:\.\d+)?)\s*[^\d\s,]*\s*,?\s*\d+분간 우상향")
TRACE_SEGMENT = re.compile(r"(?P<caller>[\w.-]+)\s*->\s*(?P<callee>[\w.-]+)")
DOWNSTREAM_WORDS = re.compile(r"하위|downstream|dependency|의존|호출 구간|upstream timeout")

# 원인 규칙 (agents/rca/rules/cause_rules.yaml version 2026-11-09). 필수 1.0 · 보강 0.5 · 반박 -0.5.
# EV-12 는 Trace 구간 지연인데 caller -> callee 의 callee 로 둘로 나눈다: 자기 구간(EV-12s) / 하위 구간(EV-12d).
RULES: dict[str, dict[str, float]] = {
    "resource_shortage":          {"EV-01": 1.0, "EV-12s": 1.0, "EV-04": 0.5, "EV-03": 0.5},
    "memory_leak":                {"EV-05": 1.0, "EV-06": 0.5, "EV-14": 0.5, "EV-16": 0.5, "EV-17": 0.5, "EV-03": -0.5},
    "deploy_regression":          {"EV-14": 1.0, "EV-09": 0.5, "EV-02": 0.5, "EV-16": 0.5},
    "downstream_dependency":      {"EV-12d": 1.0, "EV-10": 1.0, "EV-13": 0.5},
    "connection_pool_exhaustion": {"EV-07": 1.0, "EV-10": 1.0, "EV-01": 0.5},
    "node_issue":                 {"EV-08": 1.0},
    "abnormal_traffic":           {"EV-03": 1.0, "EV-18": 1.0, "EV-02": 0.5},
    "config_error":               {"EV-11": 1.0, "EV-06": 1.0, "EV-14": 0.5},
}
CAUSES = set(RULES)


@dataclass(frozen=True)
class ParsedQuery:
    text: str
    fragments: tuple[str, ...]
    ev_codes: frozenset[str]                      # 조각들에서 알아본 증거 코드 (EV-12 는 EV-12s/EV-12d)
    causes: dict[str, float] = field(default_factory=dict)   # 원인 → 비중 0~1 (0 보다 큰 것만)
    words: frozenset[str] = frozenset()           # 검색어 (숫자 · 문장 틀 말 뺌)
    fragment_words: tuple[frozenset[str], ...] = ()
    fragment_codes: tuple[frozenset[str], ...] = ()   # 조각마다 증거 코드 (임베딩 가중치에 씀)
    noise: tuple[str, ...] = ()                   # 증상이 아니라서 뺀 조각 (is_noise)

    def share(self, cause: str) -> float:
        return self.causes.get(cause, 0.0)

    def dominant(self, threshold: float = 0.75) -> set[str]:
        """비중이 threshold 이상인 원인 (런북 원인 가점 대상)."""
        return {cause for cause, share in self.causes.items() if share >= threshold}


def fragments(query: str) -> tuple[str, ...]:
    """증거 조각. 같은 증거가 여러 번 오면(재수집 · 여러 에이전트) 한 번만 남긴다.

    같음의 기준은 소문자 · 숫자를 # 로 · 공백 정리 뒤 같은 글. "OOMKilled 2회"와 "OOMKilled 3회"는 같은 증거다.
    """
    seen: set[str] = set()
    out = []
    for part in SEPARATOR.split(query):
        part = part.strip()
        key = " ".join(DIGITS.sub("#", part.lower()).split())
        if part and key not in seen:
            seen.add(key)
            out.append(part)
    return tuple(out)


def search_words(text: str) -> frozenset[str]:
    """2글자 이상 단어. 숫자가 든 말(412mib, 20분간, t0042) · 문장 틀 말 · 서비스·파드 이름은 뺀다.

    서비스·파드 이름(ts-order-service-7c9f-x2k)은 ts · service 처럼 모든 사례에 겹치는 말을 만들고,
    서비스 일치는 사례 점수의 서비스 가점이 따로 본다.
    """
    text = K8S_NAME.sub(" ", text.lower())
    words = {word for word in TOKEN.findall(text) if len(word) >= 2}
    return frozenset(w for w in words if not any(ch.isdigit() for ch in w) and w not in BOILERPLATE)


def is_noise(fragment: str) -> bool:
    """증상이 아닌 조각인지 (OTEL_NOISE · STACK_LINE · 값이 안 오른 시계열)."""
    text = fragment.lower()
    if OTEL_NOISE.search(text) or STACK_LINE.search(text):
        return True
    trend = TREND.search(text)
    return bool(trend) and float(trend.group(2)) <= float(trend.group(1))


def fragment_codes(fragment: str, service: str | None) -> set[str]:
    """조각 하나의 증거 코드."""
    text = fragment.lower()
    codes = {code for code, pattern in EV_PATTERNS.items() if pattern.search(text)}
    segment = TRACE_SEGMENT.search(text)
    if segment and segment.group("callee") != segment.group("caller"):
        callee_is_self = bool(service) and segment.group("callee") == service.lower()
        codes.add("EV-12s" if callee_is_self else "EV-12d")
    elif DOWNSTREAM_WORDS.search(text):
        codes.add("EV-12d")
    return codes


def cause_score(cause: str, codes: set[str] | frozenset[str], named: bool = False) -> float:
    """원인 하나의 점수.

    - 필수 증거가 하나도 없으면 0 (보강 · 반박도 보지 않는다). RCA 도 필수가 없으면 후보에서 뺀다.
    - 필수가 다 있으면 필수 점수 1.0, 일부만 있으면 0.5.
      RCA 는 일부만 있어도 빼지만 Knowledge 는 판단이 아니라 검색이라 부분 점수를 준다:
      사람이 쓴 짧은 질문("커넥션 풀 고갈")은 필수 증거 둘(풀 포화 + 타임아웃 로그)을 다 말하지 않는 일이 많다.
    - 그 위에 보강 +0.5 씩, 반박 -0.5 씩. 보강 · 반박은 필수가 갖춰진 만큼(1.0 또는 0.5)만 곱해서 준다.
      그래야 "필수 전부"(1.0)가 "필수 일부 + 보강"(0.5 + 0.25)보다 항상 위다. 0 아래로는 내려가지 않는다.
    - 원인 이름(memory_leak 등)이 글에 그대로 있으면 필수가 다 있는 것으로 본다.
    """
    rule = RULES[cause]
    required = [code for code, weight in rule.items() if weight == 1.0]
    found = sum(code in codes for code in required)
    if named:
        found = len(required)
    if not found:
        return 0.0
    base = 1.0 if found == len(required) else 0.5
    extra = sum(weight for code, weight in rule.items() if weight != 1.0 and code in codes)
    return max(base + base * extra, 0.0)


def cause_shares(codes: set[str] | frozenset[str], text: str = "") -> dict[str, float]:
    """증거 코드 → 원인 비중 0~1.

    비중 = (원인 점수 / 가장 높은 점수) × min(가장 높은 점수, 1).
    뒤쪽 곱은 증거가 약할 때 1.0 으로 부풀리지 않으려는 것이다. 예: 재시작(EV-06)만 있으면 설정 오류는
    필수 일부(0.5)뿐이라 비중 0.5, 메모리 누수는 필수(EV-05)가 없어 0.
    """
    lowered = text.lower()
    scores = {cause: cause_score(cause, codes, cause in lowered) for cause in RULES}
    top = max(scores.values(), default=0.0)
    if top <= 0:
        return {}
    strength = min(top, 1.0)
    return {cause: round(score / top * strength, 4) for cause, score in scores.items() if score > 0}


def parse(query: str, service: str | None = None) -> ParsedQuery:
    """조각으로 나누고, 증상이 아닌 조각은 빼고(noise 에 남김), 남은 조각으로 증거 코드 · 원인 비중 · 검색어를 만든다.
    조각이 전부 잡음이면 원인 비중 · 검색어가 비고, 사례 점수는 서비스 · 버전 · 의미 유사도로만 정해진다."""
    every = fragments(query) or (query,)
    noise = tuple(part for part in every if is_noise(part))
    parts = tuple(part for part in every if part not in noise)
    per_part = tuple(frozenset(fragment_codes(part, service)) for part in parts)
    codes = frozenset().union(*per_part)
    kept = " · ".join(parts)
    return ParsedQuery(
        text=query, fragments=parts, ev_codes=codes, causes=cause_shares(codes, kept),
        words=search_words(kept), fragment_words=tuple(search_words(part) for part in parts),
        fragment_codes=per_part, noise=noise,
    )
