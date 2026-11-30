"""Knowledge Query Understanding: RCA query(증거 detail 이어 붙임) → 증거 종류 · 검색어. 원인은 추측하지 않는다."""
import pytest
from aiops_common.envelope import IdGen

from knowledge_agent.agent import KnowledgeAgent, word_weights
from knowledge_agent.query import ParsedQuery, evidence_overlap, fragment_codes, fragments, parse, search_words, text_codes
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
    ("mem_mib 15분 안 기준 초과 확률 1.00", "EV-17"),                                # Metric 예측 실제 형식 (#38)
    ("rps 4rps → 20rps, 60~20분 전 최고 대비 급증", "EV-03"),                        # Metric rps (#42)
    ('T0712 "rate limit exceeded client=203.0.113.7 <*>" 10분 950회 (평소 4회)', "EV-18"),
])
def test_agent_detail_formats_map_to_evidence_codes(fragment, code):
    assert code in fragment_codes(fragment, "ts-order-service")


def test_metric_prediction_is_ev17_only_not_memory_or_latency():
    """Metric 이 EV-17 로 보내는 예측 조각은 지표 이름이 있어도 메모리(EV-05) · 지연(EV-01) 추세로 세지 않는다."""
    assert fragment_codes("mem_mib 15분 안 기준 초과 확률 1.00", "ts-order-service") == {"EV-17"}
    assert fragment_codes("p99_ms 10분 안 기준 초과 확률 0.81", "ts-auth-service") == {"EV-17"}
    # 같은 카드의 메모리 상승 조각은 Metric 이 EV-05 로 보낸다 ("확률" 없음)
    assert fragment_codes("mem_mib 412MiB → 810MiB, 상승 중 + 기준 초과 예측", "ts-order-service") == {"EV-05"}


def test_burn_rate_fragments_match_metric_codes():
    """Metric 은 소진율을 지연 → EV-01, 가용성 → EV-02 로 보낸다 (metric_agent/agent.py). 같게 읽는다."""
    assert fragment_codes("지연 1h 소진율 15.2배 (경계 14.4)", "ts-auth-service") == {"EV-01"}
    assert fragment_codes("가용성 1h 소진율 18.0배 (경계 14.4)", "ts-auth-service") == {"EV-02"}


def test_case_text_codes_are_split_by_fragment_and_skip_noise():
    """RCA 가 저장한 사례 증상은 query 전체다. 예측 조각이 있어도 다른 조각의 종류가 살아 있고, 잡음은 빠진다."""
    symptom = ("mem_mib 15분 안 기준 초과 확률 1.00 · mem_mib 412MiB → 810MiB, 20분간 우상향"
               ' · T0311 "OOMKilled container <*>" 10분 1회 (평소 0회)'
               ' · T0071 "[otel.javaagent <TIME>] timeout" 23분 1회 (평소 0회)')
    assert text_codes(symptom, "ts-order-service") == {"EV-17", "EV-05", "EV-06", "EV-09"}
    assert text_codes("", "ts-order-service") == set()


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


def test_all_noise_query_gives_no_evidence():
    parsed = parse('cpu_cores 0코어 → 0코어, 20분간 우상향 · T0072 "at <*>" 23분 13회 (평소 0회)')
    assert parsed.fragments == () and parsed.ev_codes == frozenset() and parsed.words == frozenset()


def test_memory_pressure_is_node_not_memory_leak():
    codes = fragment_codes("node-3 MemoryPressure 1회", "ts-order-service")
    assert "EV-08" in codes and "EV-05" not in codes


# ---------- 원인을 추측하지 않는다 (사실 ↔ 사실 비교만) ----------

def test_query_has_no_cause_guess():
    """RCA 는 사례(EV-15)를 독립 증거로 센다. Knowledge 가 원인을 추측하면 RCA 가 같은 증거를 두 번 센다."""
    assert not any("cause" in name for name in ParsedQuery.__dataclass_fields__)
    import knowledge_agent.query as query
    assert not hasattr(query, "RULES") and not hasattr(query, "cause_shares")


def test_case_score_does_not_depend_on_past_cause(store, tmp_path):
    """과거 사례의 원인 이름을 바꿔도 점수 · 순위가 그대로다: 증상 · 증거 종류 · 서비스로만 비교한다."""
    query = ('OutOfMemory 경고 증가 (전조 패턴) · mem_mib 412MiB → 810MiB, 20분간 우상향'
             ' · T0042 "Connection pool exhausted <*>" 10분 52회 (평소 3회) · T0311 "OOMKilled container <*>" 10분 1회 (평소 0회)')
    agent = KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids.json"))
    parsed = parse(query, "ts-order-service")
    before = [(round(score, 6), inc.incident_id) for score, inc, _ in agent.rank_cases("ts-order-service", parsed)]
    cases = store.list_cases()
    for incident, _ in cases:
        incident.cause = "node_issue"

    class Relabeled:
        def list_cases(self):
            return cases

    agent.store = Relabeled()
    after = [(round(score, 6), inc.incident_id) for score, inc, _ in agent.rank_cases("ts-order-service", parsed)]
    assert before == after


def test_evidence_overlap_counts_past_case_kinds_seen_now():
    assert evidence_overlap({"EV-05", "EV-06", "EV-07"}, {"EV-05", "EV-06"}) == 1.0
    assert evidence_overlap({"EV-05"}, {"EV-05", "EV-06"}) == 0.5
    assert evidence_overlap({"EV-05"}, {"EV-08"}) == 0.0
    assert evidence_overlap({"EV-05"}, set()) == 0.0          # 사례 쪽 종류를 못 나누면 0 (단어 · 의미로만)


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
    # 다른 서비스 사례: 단어(상한) + 증거 종류(최대 evidence) + validated + 여유
    assert scores["connection_pool_exhaustion"] <= TOTAL_WORD_CAP * 3 + agent.weights.evidence + 2 + 0.5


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


# ---------- RCA 가 증거 코드 목록(ev_codes)을 같이 보낼 때 (#43 리뷰 합의) ----------

MEMORY_QUERY = "mem_mib 412MiB → 810MiB, 20분간 우상향 · T0311 \"OOMKilled container <*>\" 10분 1회 (평소 0회)"


def test_given_ev_codes_replace_guessing_from_text():
    """ev_codes 가 오면 글에서 짐작한 코드 대신 그것을 쓴다. 검색어 · 조각은 그대로 글에서 만든다."""
    guessed = parse(MEMORY_QUERY, "ts-order-service")
    given = parse(MEMORY_QUERY, "ts-order-service", ["EV-07", "EV-10"])
    assert "EV-05" in guessed.ev_codes and given.ev_codes == {"EV-07", "EV-10"}
    assert given.words == guessed.words and given.fragments == guessed.fragments
    assert given.fragment_codes == guessed.fragment_codes      # 임베딩 조각 가중치는 글 기준 그대로


def test_without_ev_codes_parse_is_unchanged_and_empty_list_means_no_codes():
    assert parse(MEMORY_QUERY, "ts-order-service", None) == parse(MEMORY_QUERY, "ts-order-service")
    assert parse(MEMORY_QUERY, "ts-order-service", []).ev_codes == frozenset()


def test_given_ev12_takes_segment_from_trace_fragment_else_downstream():
    """사례는 EV-12 를 자기 구간(EV-12s) / 하위 구간(EV-12d)으로 나눠 저장돼 있어 RCA 의 EV-12 를 거기에 맞춘다."""
    own = "ts-gateway-service -> ts-route-service p95 1900ms (baseline 220ms, 8.64배)"
    down = "ts-route-service -> ts-station-service p95 2600ms (baseline 140ms, 18.57배)"
    assert parse(own, "ts-route-service", ["EV-12"]).ev_codes == {"EV-12s"}
    assert parse(down, "ts-route-service", ["EV-12"]).ev_codes == {"EV-12d"}
    assert parse(f"{own} · {down}", "ts-route-service", ["EV-12"]).ev_codes == {"EV-12s", "EV-12d"}
    assert parse("지연 급증", "ts-route-service", ["EV-12", "EV-01"]).ev_codes == {"EV-12d", "EV-01"}   # 구간을 모르면 하위 (RCA 와 같음)
    assert parse(down, "ts-route-service", ["ev-12S"]).ev_codes == {"EV-12s"}                         # 나눠 보내면 그대로


def test_given_ev_codes_drop_values_that_are_not_codes():
    assert parse(MEMORY_QUERY, "ts-order-service", ["EV-05", "oom", "", 5, "EV-5", " ev-06 "]).ev_codes == {"EV-05", "EV-06"}


def test_given_ev_codes_change_case_ranking_through_kinds_only(store, tmp_path):
    """글에서 짐작한 것과 같은 코드를 주면 결과가 같고, 다른 코드를 주면 증거 종류 겹침만 바뀐다."""
    agent = KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids.json"))
    guessed = parse(MEMORY_QUERY, "ts-order-service")
    same = agent.search_cases("ts-order-service", MEMORY_QUERY, ev_codes=sorted(guessed.ev_codes))
    plain = agent.search_cases("ts-order-service", MEMORY_QUERY)
    assert [e["data"]["knowledge_id"] for e in same["evidence"]] == [e["data"]["knowledge_id"] for e in plain["evidence"]]
    assert plain["evidence"][0]["data"]["cause"] == "memory_leak"


async def test_mcp_search_cases_accepts_ev_codes(store, tmp_path):
    from knowledge_agent.server import build_server
    from mcp.shared.memory import create_connected_server_and_client_session as Client
    import json
    agent = KnowledgeAgent(store, IdGen("knowledge", tmp_path / "ids.json"))
    async with Client(build_server(agent)) as client:
        res = await client.call_tool("search_cases", {
            "service": "ts-order-service", "query": MEMORY_QUERY, "ev_codes": ["EV-05", "EV-06"], "msg_id": "rca-req-7"})
    body = json.loads(res.content[0].text)
    assert not res.isError and body["reply_to"] == "rca-req-7" and 1 <= len(body["evidence"]) <= 3
