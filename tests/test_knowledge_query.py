"""Knowledge Query Understanding: RCA query(증거 detail 이어 붙임) → 증거 코드 · 원인 비중 · 검색어."""
import pytest
from aiops_common.envelope import IdGen

from knowledge_agent.agent import KnowledgeAgent, word_weights
from knowledge_agent.query import RULES, cause_score, cause_shares, fragment_codes, fragments, parse, search_words
from knowledge_agent.store import KnowledgeStore

T = "2026-11-25T10:05:12.000Z"


@pytest.fixture
def store(tmp_path):
    store = KnowledgeStore(f"sqlite:///{tmp_path / 'k.db'}")
    store.seed()
    return store


# ---------- 조각 → 증거 코드 (에이전트 detail 형식 그대로) ----------

@pytest.mark.parametrize("fragment, code", [
    ("지연 1h 소진율 15.2배 (경계 14.4)", "EV-01"),                                  # Metric 소진율
    ("가용성 1h 소진율 18.0배 (경계 14.4)", "EV-02"),
    ("rps 150rps → 1400rps, 20분간 우상향", "EV-03"),                                # Metric 시계열
    ("cpu_cores 1코어 → 2코어, 20분간 우상향", "EV-04"),
    ("mem_mib 412MiB → 810MiB, 20분간 우상향", "EV-05"),
    ("재시작 20분간 3회", "EV-06"),
    (f"ts-order-service-7c9f-x2k OOMKilled 2회 (처음 {T})", "EV-06"),               # Log K8s reasons
    ('T0042 "HikariPool-1 - Connection is not available, request timed out after 30000ms" 10분 52회 (평소 3회)', "EV-07"),
    (f"ts-route-service-5d8c-q7m Evicted 4회 (처음 {T})", "EV-08"),
    ('T0901 "NullPointerException at AuthController.login <*>" 10분 85회 (평소 0회)', "EV-09"),
    ('T0057 "Read timed out <*>" 5분 40회 (평소 1회)', "EV-10"),                    # Log 템플릿
    ('T0121 "APPLICATION FAILED TO START <*>" 5분 8회 (평소 0회)', "EV-11"),
    ("ts-auth-service 이미지 v2.3.1 → v2.4.0 롤아웃 (장애 4분 전)", "EV-14"),
    ("10분 안 SLO 위반 예측 (확률 0.81)", "EV-17"),
    ('T0712 "rate limit exceeded client=203.0.113.7 <*>" 10분 950회 (평소 4회)', "EV-18"),
])
def test_agent_detail_formats_map_to_evidence_codes(fragment, code):
    assert code in fragment_codes(fragment, "ts-order-service")


def test_trace_segment_splits_self_bottleneck_from_downstream():
    seg = "{} -> {} p95 1900ms (baseline 220ms, 8.64배)"
    assert "EV-12s" in fragment_codes(seg.format("ts-ui-dashboard", "ts-travel-service"), "ts-travel-service")
    assert "EV-12d" in fragment_codes(seg.format("ts-payment-service", "ts-inside-payment-service"), "ts-payment-service")
    assert "EV-12d" in fragment_codes("payment 호출 구간에서만 하위 서비스가 느림", "ts-order-service")


# ---------- 증상이 아닌 조각 (11/25 통합 테스트에서 받은 query) ----------

@pytest.mark.parametrize("fragment", [
    'T0070 "[otel.javaagent <TIME>:<NUM> +<NUM>] [OkHttp http://otel-collector-opentelemetry" 23분 1회 (평소 0회)',
    'T0072 "at <*>" 20분 162회 (평소 0회)',
    'T0074 "... <NUM> more" 20분 12회 (평소 0회)',
    'T0073 "Caused by: java.io.IOException: Canceled" 23분 1회 (평소 0회)',
    "cpu_cores 0코어 → 0코어, 20분간 우상향",
    "mem_mib 810MiB → 412MiB, 20분간 우상향",
])
def test_noise_fragments_are_dropped(fragment):
    parsed = parse(f"{fragment} · p99_ms 25ms → 740ms, 20분간 우상향", "ts-route-service")
    assert parsed.noise == (fragment,)
    assert parsed.fragments == ("p99_ms 25ms → 740ms, 20분간 우상향",)
    assert parsed.ev_codes == {"EV-01"}


def test_rising_trend_and_real_exceptions_are_kept():
    for fragment in ("cpu_cores 1코어 → 2코어, 20분간 우상향", "rps 3rps → 5rps, 20분간 우상향",
                     'T0901 "NullPointerException at AuthController.login <*>" 10분 85회 (평소 0회)'):
        assert parse(fragment).noise == ()


def test_all_noise_query_gives_no_cause():
    parsed = parse('cpu_cores 0코어 → 0코어, 20분간 우상향 · T0072 "at <*>" 23분 13회 (평소 0회)')
    assert parsed.fragments == () and parsed.causes == {} and parsed.words == frozenset()


def test_memory_pressure_is_node_not_memory_leak():
    codes = fragment_codes("node-3 MemoryPressure 1회", "ts-order-service")
    assert "EV-08" in codes and "EV-05" not in codes


# ---------- 원인 비중 (rca/rules/cause_rules.yaml) ----------

def test_mixed_evidence_majority_wins():
    """11/24 로컬 RCA 대본에서 실제로 받은 query: 메모리 증거 셋 + 커넥션 풀 하나 → memory_leak."""
    query = ('OutOfMemory 경고 증가 (전조 패턴) · 10분 안 SLO 위반 예측 (확률 0.78) · mem_mib 412MiB → 810MiB, 20분간 우상향'
             ' · T0042 "Connection pool exhausted <*>" 10분 52회 (평소 3회) · T0311 "OOMKilled container <*>" 10분 1회 (평소 0회)')
    parsed = parse(query, "ts-order-service")
    assert parsed.share("memory_leak") == 1.0
    assert parsed.share("connection_pool_exhaustion") < 1.0
    assert len(parsed.fragments) == 5


def test_two_required_codes_need_both_for_full_score():
    assert cause_shares({"EV-11", "EV-06"})["config_error"] == 1.0
    only_restart = cause_shares({"EV-06", "EV-08"})
    assert only_restart["node_issue"] == 1.0 and only_restart["config_error"] < 1.0   # 재시작만으로 설정 오류 아님


def test_request_surge_refutes_memory_leak():
    parsed = parse("요청이 평소의 두 배로 늘면서 메모리와 CPU가 함께 오름")
    assert parsed.share("memory_leak") < 1.0                      # EV-03 반박으로 깎인다
    assert parsed.share("memory_leak") <= parsed.share("abnormal_traffic")
    assert parsed.share("resource_shortage") == 0.0              # 필수(p99 · 자기 구간 병목)가 없다


# ---------- 반례: 필수 증거가 하나도 없으면 후보가 아니다 (리뷰 1번) ----------

@pytest.mark.parametrize("codes, not_candidates", [
    ({"EV-02"}, {"deploy_regression", "abnormal_traffic"}),     # 에러율만: 둘 다 보강일 뿐
    ({"EV-06"}, {"memory_leak"}),                               # 재시작만: 메모리 누수 필수(EV-05) 없음
    ({"EV-01"}, {"connection_pool_exhaustion"}),                # p99 만: 커넥션 풀 필수(EV-07 · EV-10) 없음
    ({"EV-16", "EV-17"}, {"memory_leak", "deploy_regression"}),  # 전조 · 예측만
    ({"EV-04", "EV-03"}, {"resource_shortage"}),                 # CPU · 요청 증가만: 자원 부족 필수(EV-01 · EV-12) 없음
])
def test_cause_without_any_required_evidence_scores_zero(codes, not_candidates):
    shares = cause_shares(codes)
    assert not (set(shares) & not_candidates), shares


def test_partial_required_is_half_and_weak_evidence_is_not_inflated():
    assert cause_score("connection_pool_exhaustion", {"EV-07", "EV-10"}) == 1.0
    assert cause_score("connection_pool_exhaustion", {"EV-07"}) == 0.5
    assert cause_score("config_error", {"EV-06"}) == 0.5
    assert cause_shares({"EV-06"}) == {"config_error": 0.5}       # 약한 증거 하나가 1.0 으로 부풀지 않는다
    assert cause_shares({"EV-05"}) == {"memory_leak": 1.0}
    assert cause_score("memory_leak", {"EV-05", "EV-03"}) == 0.5  # 반박은 후보일 때만 깎는다
    assert cause_score("memory_leak", {"EV-03"}) == 0.0
    # 필수 전부가 필수 일부 + 보강보다 위 (하위 의존성 vs 자원 부족 · 커넥션 풀)
    codes = {"EV-01", "EV-04", "EV-10", "EV-12d"}
    assert cause_score("downstream_dependency", codes) > cause_score("resource_shortage", codes)
    assert cause_score("downstream_dependency", codes) > cause_score("connection_pool_exhaustion", codes)


# ---------- 반례: 같은 증거 조각이 반복돼도 점수가 늘지 않는다 (리뷰 2번) ----------

def test_repeated_fragments_are_counted_once(store, tmp_path):
    one = f"T0042 \"Connection pool exhausted <*>\" 10분 52회 (평소 3회)"
    again = f"T0042 \"Connection pool exhausted <*>\" 10분 61회 (평소 3회)"
    memory = "mem_mib 412MiB → 810MiB, 20분간 우상향 · OOMKilled container 1회"
    assert fragments(f"{one} · {again} · {one}") == (one,)
    agent = KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids.json"))
    base = agent.search_cases("ts-order-service", f"{memory} · {one}")
    flooded = agent.search_cases("ts-order-service", f"{memory} · " + " · ".join([one, again] * 10))
    assert base["evidence"][0]["data"]["cause"] == flooded["evidence"][0]["data"]["cause"] == "memory_leak"


def test_word_score_has_a_total_cap(store, tmp_path):
    many = " · ".join(f"distinct{n} hikari pool exhausted timeouts mysql connection" for n in "abcdefghij")
    agent = KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids.json"))
    parsed = parse(many + " · mem_mib 412MiB → 810MiB, 20분간 우상향", "ts-payment-service")
    scores = {inc.cause: score for score, inc, _ in agent.rank_cases("ts-payment-service", parsed)}
    from knowledge_agent.agent import TOTAL_WORD_CAP
    pool_only_words = scores["connection_pool_exhaustion"] - agent.weights.cause * parsed.share("connection_pool_exhaustion")
    assert pool_only_words <= TOTAL_WORD_CAP * 3 + 2 + 0.5   # 단어(상한) + validated + 여유


def test_cause_name_in_text_counts_and_unknown_text_gives_nothing():
    assert cause_shares(set(), "memory_leak 사례 찾기") == {"memory_leak": 1.0}
    assert parse("아무 관련 없는 문장").causes == {}
    assert set(RULES) == {"resource_shortage", "memory_leak", "deploy_regression", "downstream_dependency",
                          "connection_pool_exhaustion", "node_issue", "abnormal_traffic", "config_error"}


# ---------- 검색어 ----------

def test_search_words_drop_numbers_boilerplate_and_k8s_names():
    words = search_words(f"ts-order-service-7c9f-x2k OOMKilled 2회 (처음 {T}) · mem_mib 412MiB → 810MiB, 20분간 우상향")
    assert words == {"oomkilled", "mem_mib"}
    assert fragments("a · b\nc") == ("a", "b", "c")


def test_word_weights_favor_rare_words():
    texts = ["증가 oomkilled", "증가 hikari", "증가 evicted"]
    weights = word_weights({"증가", "oomkilled", "없는말"}, texts)
    assert weights["oomkilled"] == pytest.approx(1.0) and weights["증가"] < 0.6 and weights["없는말"] == 0.0


# ---------- 사례 순위에 연결 ----------

@pytest.mark.parametrize("service, query, cause", [
    ("ts-order-service",                                                  # 같은 서비스에 커넥션 풀 사례가 있어도
     'OutOfMemory 경고 증가 (전조 패턴) · T0042 "Connection pool exhausted <*>" 10분 52회 (평소 3회)'
     ' · T0311 "OOMKilled container <*>" 10분 1회 (평소 0회) · mem_mib 412MiB → 810MiB, 20분간 우상향', "memory_leak"),
    ("ts-order-service",                                                  # 다른 서비스에만 있는 원인
     f"가용성 1h 소진율 18.0배 (경계 14.4) · ts-order-service-7c9f-x2k Evicted 2회 (처음 {T}) · 재시작 20분간 2회", "node_issue"),
    ("ts-auth-service",
     "지연 1h 소진율 15.2배 (경계 14.4) · cpu_cores 2코어 → 4코어, 20분간 우상향"
     " · ts-ui-dashboard -> ts-auth-service p95 1500ms (baseline 180ms, 8.33배)", "resource_shortage"),
    ("ts-route-service",
     "ts-route-service -> ts-station-service p95 2600ms (baseline 140ms, 18.57배) · T0057 \"Read timed out <*>\" 5분 33회 (평소 1회)",
     "downstream_dependency"),
])
def test_rca_queries_rank_right_cause_first(store, tmp_path, service, query, cause):
    agent = KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids.json"))
    card = agent.search_cases(service, query)
    assert card["evidence"][0]["data"]["cause"] == cause
