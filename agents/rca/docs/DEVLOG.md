# 개발 기록

## 2026-11-06 (금) — 11/9 통합용 배관

### 시킨 것
`docs/PROMPT.md`의 6단계, 단계마다 pytest 통과 후 커밋.
1. `rca/envelope.py` 봉투 모델 + `parse_card` (extra="forbid", 거절 응답)
2. `rca/incidents.py` IncidentStore (INC-YYYYMMDD-NNN, 같은 서비스 묶기, msg_id 중복 제거)
3. `rca/server.py` RCA MCP 서버 :8105, 도구 3개 + `tests/smoke_client.py`
4. `mocks/mock_server.py` 공통 mock + `mocks/fixtures/` (SPEC 3절 도구마다 하나)
5. `rca/clients.py` 다른 에이전트 호출 (5초, 실패 시 None)
6. `README.md`

하지 말 것: LLM 호출, DB, observed_at 형식 검증, 쿠버네티스 호출, level.py 수정 — 지킴.

### 결과
CLAUDE.md 완료 기준 4개 모두 직접 실행해서 확인.

| 완료 기준 | 결과 |
|---|---|
| 1. pytest | 통과 (이후 수정까지 30개) |
| 2. 서버 + smoke_client | `INC-20261106-001` 받음, 같은 카드 다시 보내면 `attached: true` |
| 3. mock 4개 + `clients.call("metric","get_burn_rate",…)` | fixture JSON 받음, mock 콘솔에 받은 인자 출력 |
| 4. metric mock 끄고 같은 호출 | 약 5.4초 뒤 None + "[rca] metric.get_burn_rate 확인 불가", 서버 정상 |

- fixture 11개 중 Metric·Log·Knowledge 샘플은 명세 PDF에서 그대로 옮김.
  PDF에 샘플이 없어 모양을 만든 것(**샘플 확인 필요**): `metric/get_burn_rate`, `metric/start_verification`,
  `log/get_templates`, `log/get_k8s_reasons`, `trace/get_evidence`, `trace/report_feedback`, `knowledge/store_evaluation`.
- 도중에 생긴 문제: `.venv`에 mcp 2.3.0이 깔려 있었는데 2.x에는 FastMCP가 없음 → `mcp>=1.10,<2`로 고정
  (CLAUDE.md 규칙 줄, `requirements.txt`).
- mock은 `from`(파이썬 예약어) 인자를 함수 시그니처로 못 받아서 FastMCP의 `list_tools`/`call_tool`을 덮어써서 아무 인자나 받게 함.

### 부족했던 점 — SPEC.md와 다른 팀 명세 PDF 불일치 5개
SPEC.md를 기준으로 코드를 짰는데, fixture를 채우려고 Metric·Log·Knowledge 명세 PDF를 읽어 보니 다음이 달랐다.

| # | 어디 | SPEC.md | 상대 명세 PDF |
|---|---|---|---|
| 1 | RCA 도구 이름 | `report_evidence`, `report_verification` | Metric·Log: `rca.submit_card`, `rca.submit_verification` |
| 2 | Knowledge 증거 구조화 값 | `evidence[].data` | `evidence[].case` → 봉투 규칙(extra="forbid")이면 `unknown_field` |
| 3 | Log `get_evidence` 응답 | `evidence[].data = {template_id, count, baseline}` | `template_id`, `text`, `count`, `baseline`이 증거 항목 최상위 |
| 4 | `metric.get_series` 입력 | `service, metric, from, to` | `service, metrics[], from, to, step_s` |
| 5 | `metric.start_verification` 입력 | `incident_id, service, action_id, target, parameters, t0, affected_services, level` | `incident_id, action_id, service, t0` |

### 고친 방법
| # | 방법 | 커밋 |
|---|---|---|
| 1 | `submit_card`, `submit_verification` 별칭 도구 추가 — 각각 `report_evidence`, `report_verification`을 그대로 호출. SPEC 2절에 별칭 명시 | 별칭 도구 추가 |
| 2·3 | `rca/adapters.py` 추가. 응답은 extra="ignore"로 너그럽게 읽고, `evidence_data(item)`이 data → case → Log 최상위 키 순서로 구조화 값을 꺼냄. 세 모양에서 같은 dict가 나오는지 테스트 | adapters 추가 |
| 4 | SPEC 3절을 Metric 명세대로 `service, metrics[], from, to, step_s`로 수정, `clients.py` 예시도 맞춤 | SPEC 3절 수정 |
| 5 | SPEC 3절을 Metric 명세의 4개만 남기고, `target, parameters, affected_services, level`은 "[제안] 합의 후"로 표시 | SPEC 3절 수정 |

### 남은 것
- 1번 이름 차이는 별칭으로 둘 다 받지만, 어느 이름으로 통일할지는 팀과 정해야 함.
- 2·3번은 RCA가 읽을 수 있게만 했고, 봉투의 `data` 규격([제안])을 Knowledge·Log가 따를지는 합의 필요.
- 샘플 확인 필요 fixture 7개는 상대 명세가 나오면 교체.

## 2026-11-13 (금) — 원인 추론 1차 (mock 통합 전)

### 시킨 것
`docs/PROMPT_week2.md`의 1·2·3단계 + 최소 연결. 커밋은 하지 않음.
1. Trace fixture 정리: `common/mocks/trace/check_action_impact.json`·`report_feedback.json` 삭제,
   `get_evidence.json`을 SPEC 7절 샘플 ②로 교체, `test_mocks.py` SPEC_TOOLS 맞춤, `tests/cards.py`에 `trace_detection()` + 테스트
2. `rca/evidence.py` — `collect(incident) -> EvidenceSet` (카드 evidence + 도구 5개 차례로 호출)
3. `rca/cause.py` — `infer(evidence_set, incident) -> CauseResult`, 값은 전부 `rules/cause_rules.yaml`
4. server.py `report_evidence`: 장애가 새로 열리거나 단계가 오를 때만 `asyncio.create_task`로
   collect → infer, incident에 `cause, confidence, refuted_causes, silent_agents` 기록, `get_incident`가 돌려줌.
   `actions: []`, status는 `diagnosing` 유지 (planner·게이트는 다음 단계)

### 결과
- pytest 48개 통과 (기존 30 + Trace 2 + evidence 6 + cause 8 + 서버 진단 2)
- mock 4개(:8101~8104) + `python -m rca.server` 띄우고 `log_prediction` → `metric_prediction` 카드를 보낸 뒤
  `python tests/peek.py`:

```
"status": "diagnosing", "level": 2, "cause": "memory_leak", "confidence": 0.9,
"refuted_causes": [resource_shortage: 필수 EV-01, EV-12 없음 / deploy_regression: 필수 EV-14 없음 /
  downstream_dependency: 필수 EV-12 없음 / connection_pool_exhaustion: 필수 EV-07 없음 /
  node_issue: 필수 EV-08 없음 / abnormal_traffic: 필수 EV-03, EV-18 없음 / config_error: 필수 EV-11 없음],
"silent_agents": [], "actions": []
```
RCA 콘솔:
```
[card] source=log ... → accepted level=1 INC-20261113-001 attached=false
[card] source=metric ... → accepted level=2 INC-20261113-001 attached=true
[rca] INC-20261113-001 진단: cause=None confidence=None reason=원인 불명 silent=[] uncoded=1
[rca] INC-20261113-001 진단: cause=memory_leak confidence=0.9 reason=None silent=[] uncoded=1
```
첫 바퀴는 Log 카드(L1)만 보고 돌아 EV-05가 없어 "원인 불명", Metric 카드(L2)가 실행 중에 와서 끝난 뒤 한 번 더 돌아 memory_leak.

**cause_rules.yaml 1차 조정 — memory_leak 필수 완화**: 설계서 원문은 필수 `[EV-05, EV-06]`, 보강 `[EV-14, EV-15]`.
1차엔 필수 `[EV-05]`, 보강 `[EV-06, EV-14, EV-15, EV-17]`로 낮춤. OOMKilled(EV-06)가 나기 *전에*
메모리 우상향(EV-05) + 위반 예측(EV-17)만으로 조치하는 게 프로액티브 전환의 목적이라서.
원문 값은 yaml 주석에 남겨 둠. 이번 시연에서 EV-06은 Log mock(T0311 OOMKilled)에서 와서 보강 1개로 셌다.

**ev_code 없이 온 증거: 진단 한 바퀴당 6개 중 1개.**
| 출처 | 증거 | ev_code |
|---|---|---|
| Log 예측 카드 (`log_prediction`) | `log-ev-77` OutOfMemory 경고 증가 | **없음** → `uncoded`, 원인 판정에 안 셈 |
| Metric 예측 카드 | `met-ev-515` EV-17, `met-ev-516` EV-05 | 있음 |
| log.get_evidence mock | `log-ev-1` EV-10, `log-ev-2` EV-06 | 있음 |
| trace.get_evidence mock (샘플 ②) | 없음 (`evidence: []`, status normal) | — |
| metric.get_burn_rate · get_series mock | evidence 없음 (값만) | — |
| knowledge.search_cases mock | `kn-ev-1` validated → EV-15 | 있음 |

Log 예측 카드가 ev_code를 안 붙이면 Log가 먼저 장애를 열어도 원인 판정엔 기여하지 못한다 → Log 팀에 ev_code(EV-16 전조 패턴 등) 요청 필요.

### 부족했던 점
1. `tests/cards.py`의 `metric_prediction` 증거가 `EV-01 "메모리 사용률 상승"`이었다. EV-01은 p99 지연이라 코드가 틀렸고,
   이대로면 EV-05가 없어 memory_leak이 나올 수 없었다. 실제 Metric 에이전트(`agents/metric/.../agent.py`)는 mem_mib 우상향에 EV-05를 쓴다.
2. deploy_regression의 "10분" 시각 조건이 cause_rules.yaml엔 주석으로만 있었다 (코드에 숫자를 박지 말라는 규칙과 충돌).
3. 장애가 L1로 열리자마자 진단이 시작되는데, 곧바로 Metric 카드로 L2가 되면 "실행 중이면 또 돌리지 않기" 때문에
   두 번째 카드가 진단에 안 들어갔다 (첫 결과 "원인 불명"으로 굳음).
4. PyYAML이 requirements에 없었다 (venv엔 6.0.3 깔려 있었음).
5. PROMPT의 Knowledge 가중 규칙("사례 cause가 후보와 같으면 보강 1개 더")을 그대로 구현하면, memory_leak의 supporting에
   EV-15가 코드로 들어 있어서 **cause가 다른 사례(mock은 connection_pool_exhaustion)도 EV-15로 1개 보강**된다.
   이번 0.9 중 0.1은 이 몫이다. 사례 일치까지 받으면 EV-15가 2개로 셈. → 다음 조정 후보 (아래 남은 것).
6. Trace 카드는 level 0이라 열린 장애에 붙으면 `inc.level = 0`이 들어간다. level.py 히스테리시스(down_confirm 2) 덕에
   한 장은 단계가 유지되지만, Trace 카드 두 장이 연달아 오면 단계가 내려간다.

### 고친 방법
| # | 방법 |
|---|---|
| 1 | `metric_prediction` 증거를 PROMPT 2단계대로 `EV-17`(위반 예측) + `EV-05`(mem_mib 412→810MiB)로 교체 |
| 2 | `cause_rules.yaml` deploy_regression에 `max_deploy_lead_min: 10` 키 추가, cause.py는 이 값만 읽음 |
| 3 | 겹쳐 돌리지는 않고, 실행 중에 단계가 오르면 `rediagnose` 플래그만 세워 끝난 뒤 새 카드까지 넣어 한 번 더 돈다 (테스트로 2바퀴 확인) |
| 4 | `requirements.txt`에 `pyyaml>=6` 추가 |
| 5 | cause.py: EV-15는 supporting에 있어도 코드만으로 세지 않고, Knowledge 사례 `data.cause`가 후보와 같을 때만 보강 1개 (다르면 0). 테스트 `test_case_with_other_cause_does_not_support`. 시연 증거(EV-05·EV-17·EV-06 + connection_pool_exhaustion 사례)면 신뢰도 0.9 → 0.8, min_to_act 경계에서 memory_leak 유지 |
| 6 | server.py: burn_rate·probability 둘 다 없는 카드(Trace detection 등)는 level.py를 부르지 않고 기존 단계 그대로 붙이기만 (열린 장애가 없으면 0 → 보관). 테스트 `test_two_trace_cards_in_a_row_keep_level_2` |

### 남은 것
- 시연 신뢰도가 min_to_act(0.8)와 딱 같다 — silent 에이전트가 하나만 생겨도 "신뢰도 부족". 실험하면서 볼 것.
- `metric.get_series` 인자는 11/6 결정대로 `metrics[], step_s`로 보냄. 조회 구간은 `opened_at − 20분 ~ 지금` (evidence.py 상수).
- 4~7단계(planner·gate·actuator·pipeline)와 `run_scenario.py`.
