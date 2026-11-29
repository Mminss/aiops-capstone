"""Query Understanding: RCA query → 증거 조각 · 증거 종류(EV) · 검색어. 원인은 추측하지 않는다.

RCA 는 search_cases query 를 짧은 질문이 아니라 받은 증거 detail 을 " · " 로 이어 붙여 보낸다
(agents/rca/rca/evidence.py collect). 예:
  "지연 1h 소진율 15.2배 (경계 14.4) · mem_mib 412MiB → 810MiB, 20분간 우상향 · T0042 \"Connection pool exhausted <*>\" 10분 52회 (평소 3회)"
증거가 섞여 오고, 에이전트 문장 틀(20분간 · 우상향 · 평소 · 숫자)이 모든 조각에 들어간다.

Knowledge 는 원인을 판단하지 않는다. RCA 는 Knowledge validated 사례(EV-15)를 "과거에 증상이 닮은 일이 있었다"는
보강 증거로 쓴다(agents/rca/rca/cause.py: 사례 원인과 같은 후보에 보강 1개 +0.1). 여기서 RCA 원인 규칙으로 원인을 추측해
그 원인 사례를 고르면 검색 결과가 RCA 의 원인 가설에 끌려가 독립된 증거가 아니게 된다.
그래서 query 를 사실로만 나누고, 과거 사례도 같은 방법으로 나눠 사실끼리 비교한다.
1. 조각으로 나누고 같은 증거가 반복되면 한 번만 남긴다. 증상이 아닌 조각(잡음)은 뺀다.
2. 조각마다 증거 종류(EV 코드)를 알아본다. "이 문장은 메모리 추세다"처럼 문장의 종류를 나누는 것이지 원인 판단이 아니다.
   형식은 각 에이전트 코드 기준:
   Metric (metric_agent/agent.py, 11/27 main 기준) "{metric} a → b, 20분간 우상향" · "rps a → b, 60~20분 전 최고 대비 급증" ·
     "재시작 20분간 N회" · "가용성/지연 {w} 소진율 N배" (Metric 도 EV-02/EV-01 로 보낸다) ·
     "{metric} N분 안 기준 초과 확률 p" (EV-17. 지표 이름이 있어도 메모리 · 지연으로 세지 않는다),
   Log "{template_id} \"{text}\" N분 M회 (평소 B회)" · K8s "{pod} {reason} N회 (처음 t)",
   Trace "{caller} -> {callee} p95 …" (callee 가 요청 서비스면 자기 구간 EV-12s, 다른 서비스면 하위 구간 EV-12d).
   사람이 쓴 짧은 질문도 같은 표로 나눈다. 과거 사례 증상 문장도 같은 표로 나눠 evidence_overlap 으로 비교한다.
3. 검색어(words)에서 숫자가 든 말과 에이전트 문장 틀 말을 뺀다. 어느 조각에나 들어가서 사례 점수를 부풀리기 때문이다.
RCA 가 search_cases 에 ev_codes(증거를 보낸 에이전트가 붙인 코드)를 같이 주면 2번의 query 쪽 짐작 대신 그것을 쓴다 (given_codes).
과거 사례 증상 문장에는 코드가 없으므로 사례 쪽은 계속 2번 표로 나눈다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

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
    "EV-17": re.compile(r"slo 위반 예측|위반 예측"),   # 사람이 쓴 질문 · 평가셋 표현. Metric 실제 형식은 PREDICTION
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
# Metric 예측 증거 "{metric} N분 안 기준 초과 확률 p" (Metric 이 EV-17 로 보냄, #38). 이 조각은 EV-17 하나로만 센다:
# 지표 이름(mem_mib · p99_ms)이 들어 있어 메모리(EV-05) · 지연(EV-01) 추세로 잘못 세면 안 된다.
# 같은 카드의 "mem_mib a → b, 상승 중 + 기준 초과 예측"은 Metric 이 EV-05 로 보내므로 여기 걸리지 않는다 ("확률" 없음).
PREDICTION = re.compile(r"\d+분 안 기준 초과 확률")

# RCA 가 보내는 증거 코드(ev_codes) 모양. EV-12s/EV-12d 로 나눠 보내도 받는다.
GIVEN_CODE = re.compile(r"EV-\d{2}|EV-12[SD]")
SEGMENT_CODES = {"EV-12s", "EV-12d"}
SEGMENT_SPELLING = {"EV-12S": "EV-12s", "EV-12D": "EV-12d"}


@dataclass(frozen=True)
class ParsedQuery:
    text: str
    fragments: tuple[str, ...]
    ev_codes: frozenset[str]                      # 조각들에서 알아본 증거 코드 (EV-12 는 EV-12s/EV-12d)
    words: frozenset[str] = frozenset()           # 검색어 (숫자 · 문장 틀 말 뺌)
    fragment_words: tuple[frozenset[str], ...] = ()
    fragment_codes: tuple[frozenset[str], ...] = ()   # 조각마다 증거 코드 (임베딩 가중치에 씀)
    noise: tuple[str, ...] = ()                   # 증상이 아니라서 뺀 조각 (is_noise)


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
    if PREDICTION.search(text):
        return {"EV-17"}
    codes = {code for code, pattern in EV_PATTERNS.items() if pattern.search(text)}
    segment = TRACE_SEGMENT.search(text)
    if segment and segment.group("callee") != segment.group("caller"):
        callee_is_self = bool(service) and segment.group("callee") == service.lower()
        codes.add("EV-12s" if callee_is_self else "EV-12d")
    elif DOWNSTREAM_WORDS.search(text):
        codes.add("EV-12d")
    return codes


def text_codes(text: str, service: str | None) -> set[str]:
    """여러 조각이 이어진 글(과거 사례 증상 · 정리 자료)의 증거 코드: 조각마다 나눠 합친다.

    RCA 가 저장한 사례 증상은 query 전체라 예측 조각이 섞여 있다. 글 전체를 한 조각으로 보면
    예측 조각 하나 때문에 사례 전체가 EV-17 하나로 덮인다. 잡음 조각(is_noise)은 query 와 같게 뺀다.
    """
    parts = [part for part in fragments(text) if not is_noise(part)]
    return set().union(*(fragment_codes(part, service) for part in parts))


def evidence_overlap(query_codes: set[str] | frozenset[str], case_codes: set[str] | frozenset[str]) -> float:
    """과거 사례 증거 종류 중 지금 query 에도 있는 비율 0~1. 사례 쪽 종류가 없으면 0.

    "과거 그 장애에서 보였던 증거가 지금도 보이나"를 센다. 어떤 종류가 어떤 원인을 뜻하는지는 보지 않는다.
    """
    return len(query_codes & case_codes) / len(case_codes) if case_codes else 0.0


def given_codes(ev_codes: list[str], found: frozenset[str]) -> frozenset[str]:
    """RCA 가 보낸 증거 코드 목록 → query 증거 종류. 글에서 짐작하지 않고 증거를 보낸 에이전트가 붙인 코드를 쓴다.

    EV-NN 모양이 아닌 값은 버린다. EV-12 는 과거 사례 쪽 표기(EV-12s 자기 구간 / EV-12d 하위 구간)에 맞춘다:
    글의 Trace 조각에서 찾은 구간을 쓰고, 못 찾으면 EV-12d. RCA 도 callee 가 없는 EV-12 를 하위 구간으로 본다
    (agents/rca/rca/cause.py ev12_segments). 어느 구간인지는 누가 누구를 불렀나라는 사실이라 원인 추측이 아니다.
    """
    codes = {code.strip().upper() for code in ev_codes if isinstance(code, str)}
    codes = {SEGMENT_SPELLING.get(code, code) for code in codes if GIVEN_CODE.fullmatch(code)}
    if "EV-12" in codes:
        codes.discard("EV-12")
        codes |= {code for code in found if code in SEGMENT_CODES} or {"EV-12d"}
    return frozenset(codes)


def parse(query: str, service: str | None = None, ev_codes: list[str] | None = None) -> ParsedQuery:
    """조각으로 나누고, 증상이 아닌 조각은 빼고(noise 에 남김), 남은 조각으로 증거 종류 · 검색어를 만든다.
    조각이 전부 잡음이면 증거 종류 · 검색어가 비고, 사례 점수는 서비스 · 버전 · 의미 유사도로만 정해진다.
    ev_codes(RCA 가 보낸 증거 코드)가 오면 query 증거 종류는 그것으로 정한다. 안 오면(None) 조각에서 알아본다.
    검색어 · 조각별 코드(임베딩 가중치)는 어느 쪽이든 글에서 만든다."""
    every = fragments(query) or (query,)
    noise = tuple(part for part in every if is_noise(part))
    parts = tuple(part for part in every if part not in noise)
    per_part = tuple(frozenset(fragment_codes(part, service)) for part in parts)
    codes = frozenset().union(*per_part)
    if ev_codes is not None:
        codes = given_codes(ev_codes, codes)
    kept = " · ".join(parts)
    return ParsedQuery(
        text=query, fragments=parts, ev_codes=codes,
        words=search_words(kept), fragment_words=tuple(search_words(part) for part in parts),
        fragment_codes=per_part, noise=noise,
    )
