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

## 2026-11-15 (일) — 조치 후보 · 안전 게이트 · dry-run · 파이프라인 (PROMPT_week2 4~7단계)

### 시킨 것
작은 것 4개 뒤에 4·5·6·7단계. 단계마다 pytest 통과, 커밋은 하지 않음.
- ① Log detection 카드(burn_rate·probability 없음)는 열린 장애가 없으면 L1로 새로 연다. Trace는 붙기만.
- ② `evidence.py`에 `log.get_k8s_reasons(service, from, to)` 추가 — `context.reasons[]`의 reason을 EV-06/EV-08로.
- ③ `FastMCP(..., stateless_http=True)`, `streamablehttp_client(..., terminate_on_close=False)`.
- ④ `cause_rules.yaml` memory_leak·deploy_regression supporting에 EV-16. `tests/cards.py` Log 예측 카드에 ev_code EV-16.
- 4 `rca/planner.py` 점수표 + `rules/policy.yaml` · 5 `rca/gate.py` · 6 `rca/actuator.py` · 7 `rca/pipeline.py` + `tests/run_scenario.py`

### 결과
- pytest **97개 통과** (11/13 48 → 이번 +49: 서버 9 · evidence 6 · cause 1 · planner 10 · actuator 8 · gate 11 · pipeline 7, 기존 3개 수정).
- mock 4개 + `python -m rca.server` + `python tests/run_scenario.py` (HTTP, Windows):

```
── T+1m Log 예측 카드      → accepted level=1 INC-20261115-001 attached=false
── T+2m Metric 예측 카드   → accepted level=2 INC-20261115-001 attached=true
── 파이프라인 끝 — get_incident
  "status": "verifying", "level": 2, "cause": "memory_leak", "confidence": 0.9, "silent_agents": [], "note": null
   조치 후보(action_plan):
     A11  score 1.0
     A3   score 0.6
     A7   제외 — levels [3, 4]에 2 없음
   게이트 판정(gate_decisions):
     A11  require_approval  @5 policy   auto_if 불만족: schema_changed=False
          1 level pass · 2 impact pass (replicas 2 ≥ 2, cpu_ratio 0.35 < 0.6) · 3 dry_run pass (경고로 통과: kubectl 없음)
          4 repeat pass (10분 안 1번째 < 3) · 5 policy require_approval
     A3   auto              @5 policy   auto_if 전부 만족: reversible=True, min_confidence=0.8
   actions:
     A3 raise_memory_limit t0=2026-11-15T01:28:24.444Z dry_run.ok=None verification={'accepted': True, 'max_wait_s': 120}
       kubectl set resources deployment/ts-order-service --limits=memory=1Gi --dry-run=server
── T+5m Metric 검증 카드 (outcome +1) → accepted (장애에 기록만, 상태는 verifying 유지 — store_evaluation은 다음)
== 요약 INC-20261115-001 · ts-order-service · level 2
   cause = memory_leak (0.9) OK · actions = ['A3'] OK · status = verifying OK · gate = A11→require_approval, A3→auto
```
RCA 콘솔: 첫 바퀴(Log 카드만, L1) `cause=None 원인 불명 → escalated`, Metric 카드로 L2가 되어 두 번째 바퀴에서 memory_leak 0.9 → A3 → verifying.

- **ev_code 없이 온 증거: 0개** (11/13엔 6개 중 1개). ④에서 Log 예측 카드에 EV-16을 채웠고, 이번 바퀴 증거는
  카드 EV-16·EV-17·EV-05, log.get_evidence EV-10·EV-06, log.get_k8s_reasons EV-06(OOMKilled, `log-k8s-1`), knowledge EV-15(사례 cause 다름 → 보강 안 셈).
  memory_leak 0.9 = base 0.6 + 보강 3개(EV-06·EV-16·EV-17). 실제 Log가 EV-16을 안 붙이면 0.8로 떨어져 min_to_act 경계.
- **detection만 올 때 신뢰도 0.7 (PR #7 관찰)** — 예측 카드(EV-17·EV-16) 없이 탐지 카드만 오면 memory_leak 보강이 EV-06 하나뿐이라 0.7 → "신뢰도 부족" → escalated. 프로액티브 경로(예측 카드)가 아니면 지금 규칙으론 자동 조치가 안 나간다.
- `cause_rules.yaml` 1차 조정(memory_leak 필수 EV-05+EV-06 → EV-05)은 11/13 그대로. 이번에 supporting에 EV-16 추가.

### 부족했던 점
1. **게이트 2 입력이 없다.** PROMPT는 `state.replicas`·`state.cpu_ratio`를 `metric.get_series(cpu_cores)` 마지막 값으로 보라 했는데,
   Metric 응답(mock·명세)에 replicas가 없고 cpu_cores는 비율이 아니라 코어 수(0.70)다. 그대로 쓰면 0.70 ≥ 0.6으로 항상 보류 → 대본이 escalated로 끝남.
   replicas·CPU limit는 Metric이 아니라 **k8s Deployment에서 읽는 게 맞음** — 11/17~ 실제 실행 주에 kubectl로 채움, 그때까지 가정값(reason에 "(가정값)" 표시). Metric 요청은 보류.
2. PROMPT의 `plan() -> list[ActionCandidate]`로는 "제외 이유도 남긴다"를 담을 곳이 없다.
3. Log detection으로 L1을 연 뒤 burn_rate 낮은 Metric 카드가 오면 판정기가 0을 돌려줘 `inc.level = 0`이 될 수 있었다 (판정기는 수정 금지).
4. Windows 콘솔(cp949)에서 파이프라인 로그의 `—`가 `UnicodeEncodeError`를 내서 두 번째 바퀴가 죽었다 (서버는 살고 `escalated`로 기록됨).
5. dry-run 템플릿의 `<value>`(A3 메모리 한도), `<pod>`(A6)를 채울 값이 어디에도 없다.
6. 테스트가 `data/`에 scoreboard·gate_decisions를 쓰고, kubectl이 깔린 PC에선 dry-run 결과가 달라진다.

### 고친 방법
| # | 방법 |
|---|---|
| 1 | `rules/policy.yaml`에 `impact_check` 추가 — `min_replicas 2, max_cpu_ratio 0.6`(PROMPT 값) + **1차 가정** `cpu_limit_cores 2.0`(cpu_ratio = cpu_cores 마지막 값 / limit), `assume_replicas 2`(응답에 replicas 없을 때. null이면 insufficient_data 보류). 코드엔 숫자 없음. 가정값으로 채우면 게이트 2 reason 끝에 "(가정값)" |
| 2 | `Plan(cause, level, candidates, excluded)` 데이터클래스. incident `action_plan`에 후보(score)와 제외(reason) 함께 기록 |
| 3 | server.py: 열린 장애에 붙는 카드는 `level = max(prev_level, 판정값)` — 카드 한 장으로 단계가 내려가지 않음 (새로 열 땐 판정값 그대로). 테스트 3개 |
| 4 | `server.py __main__`·`run_scenario.py`에서 `sys.stdout.reconfigure(encoding="utf-8", errors="replace")` |
| 5 | `rules/policy.yaml action_params: {A3: {value: 1Gi}}` (1차 고정값). `<name>`=서비스, `<current>`=replicas는 코드가 채움. 못 채우면 dry-run `ok False` → 게이트 3 block |
| 6 | `conftest.py` autouse: `planner.DATA_DIR`·`gate.DATA_DIR`을 tmp_path로, `shutil.which`→None, `RCA_EXECUTE`·`RCA_KILL_SWITCH` 환경변수 제거 |

그 밖에 결정한 것:
- `K8S_REASON_CODES`는 Log 에이전트(`feat/log-k8s-reasons`)와 같게: OOMKilled·OOMKilling·BackOff·CrashLoopBackOff → EV-06, Evicted·Preempting·NodeNotReady → EV-08. Log가 `evidence[]`에 이미 코드를 붙여 보낸 같은 (pod, reason)은 한 번만 셈.
- 게이트 4(반복 제한)의 "10분·3번째"는 `action_policy.yaml global_rules.repeat_limit`의 키 `same_action_same_service_within_10min_gte: 3`에서 파싱. 시도 기록은 메모리(`gate.record_attempt`, 파이프라인이 dry-run 뒤에 남김).
- A11(롤백)은 `schema_changed`를 모르면(state에 없음) 조건 불만족 → `require_approval`. 그래서 대본에서 1위 A11이 아니라 A3가 auto로 나간다.
- `executing`·`verifying` 중엔 카드가 더 와도(단계가 올라도) 파이프라인을 다시 돌리지 않는다 — 검증 결과를 기다림. `escalated`는 다시 돈다.
- 킬 스위치는 환경변수 `RCA_KILL_SWITCH=1` → `global_rules.kill_switch` → block.

### 남은 것
- 11/17~ 실제 실행 주: replicas·CPU limit를 kubectl(Deployment)로 읽어 `assume_replicas`·`cpu_limit_cores` 가정 제거.
- 원인 불명 처리: L1(예측 한 장)은 `diagnosing` 유지 + note "원인 불명 — 추가 증거 대기", L2 이상은 `escalated` (pipeline `WAIT_LEVEL`).
- 게이트 5에서 state에 없는 값(stateless·schema_changed)은 reason에 "알 수 없음(state에 없음)"으로 구분.
- 검증 카드(`report_verification`)를 받은 뒤 `resolved`/`rolled_back` 전이 + `knowledge.store_evaluation` + `planner.update` 호출 — 다음 주.
- `require_approval`·`hold`일 때 사람에게 알리는 경로(지금은 escalated로만 남김), `approval_wait_s`·`cooldown_s`는 파일에만 있고 아직 안 씀.
- detection만 오는 경로의 신뢰도 0.7 — 규칙을 낮출지(min_to_act), 탐지 카드에 보강 증거를 더 받을지 결정 필요.

## 2026-11-17 (화) — 팀장 리뷰 반영 (PR #8)

### 시킨 것
0. `rca/cause-rules` 병합(main + #4 naive 시각 수정) · 공용 mock `log/get_k8s_reasons.json`(BackOff, evidence[]에 `log-ev-k8s-1` 포함)에 맞춰 `test_k8s_reasons_from_mock_fixture` 교체.
1. dry-run(kubectl subprocess 15초)이 이벤트 루프를 막지 않게 — `gate.check`를 `asyncio.to_thread`로.
2. A3 메모리 한도 값: 고정 1Gi → 현재 한도(kubectl) × 1.5, 최대 4Gi. 못 읽으면 1Gi 가정. 새 값 ≤ 현재면 게이트 3 block.
3. **종료 경로**: 검증 카드 outcome → resolved / escalated + closed_at → 뒤에서 점수표 갱신 + `knowledge.store_evaluation`(symptom 추가). 검증 타임아웃.
4. `metric.start_verification` 인자 채우기: target · parameters · affected_services · level.
5. cpu_ratio = cpu_cores 마지막 값 / (replicas × cpu_limit_cores).
6. SPEC·README·DEVLOG, `run_scenario.py` 끝을 resolved + store_evaluation까지.

### 결과
- pytest **135개 통과** (11/15 97 → 104(병합·패치) → +31: pipeline 8 · actuator 12 · server 8 · evidence 수정 1 ...). 커밋 안 함 (병합 커밋 `a9c48d8`은 `git merge`가 만든 것).
- mock 4개 + `python tests/run_scenario.py --inproc` (이 PC: kubectl 있음, 클러스터 없음):

```
── T+1m Log 예측 카드      → accepted level=1 INC-20261116-001 attached=false
── T+2m Metric 예측 카드   → accepted level=2 INC-20261116-001 attached=true
[rca] ts-order-service 메모리 한도 확인 불가 (클러스터 없음: Unable to connect to the server: …)
── 파이프라인 끝           status verifying · cause memory_leak (0.9)
     A11  require_approval @5  (schema_changed 알 수 없음)
          2 impact  pass  대체 규칙 만족: replicas 2 ≥ 2, cpu_ratio 0.17 < 0.6 (가정값)      ← 0.70/(2×2.0)=0.175
     A3   auto             @5  3 dry_run pass 경고로 통과 (클러스터 없음: … (가정값: memory_limit))
   actions: A3 raise_memory_limit parameters={'memory': '1Gi'} verification={'accepted': True, 'max_wait_s': 120}
       kubectl set resources deployment/ts-order-service --limits=memory=1Gi --dry-run=server
── T+5m Metric 검증 카드 (outcome +1) → accepted
[rca] INC-20261116-001 resolved (outcome +1)
[rca] INC-20261116-001 점수표 memory_leak/L2/A3 reward=+1 → 0.72
[rca] INC-20261116-001 store_evaluation → {'accepted': True, 'knowledge_id': 'KN-0032'}
── 닫힌 뒤 — get_incident  status resolved · outcome 1 · closed_at 2026-11-16T14:39:48.883Z · evaluation {accepted, KN-0032}
== 요약  cause OK · actions ['A3'] OK · status resolved OK · store_evaluation OK   (exit 0)
```
mock metric 콘솔의 start_verification 인자: `target "deployment/ts-order-service"`, `parameters {"memory": "1Gi"}`, `affected_services ["ts-order-service"]`, `level 2`.

### 고친 방법
| # | 방법 |
|---|---|
| 1 | `pipeline.run`: 후보마다 `target = await asyncio.to_thread(_target, …)` → `d = await asyncio.to_thread(gate.check, …)`. A3의 현재 한도 읽기(kubectl)도 같은 이유로 스레드. 테스트 `test_gate_check_does_not_block_event_loop`: dry_run을 `time.sleep(0.5)`로 바꾸고 0.05초 틱 루프와 같이 돌려 틱 ≥ 5 |
| 2 | `policy.yaml action_params.A3: {increase_factor: 1.5, default_value: 1Gi, max_value: 4Gi}`. `actuator.current_memory_limit(name)` = `kubectl get deployment/<name> -o jsonpath='{…limits.memory}'` (kubectl·클러스터 없음·빈 값 → None). `parse_mem_mi`(Ki/Mi/Gi/Ti·k/M/G/T·바이트 → Mi 내림) · `memory_target(current, params)` → `{value, current_memory, assumed}`. `dry_run`은 target에 `current_memory`가 있고 새 값 ≤ 현재면 ok False `"한도 상향 아님(현재 4Gi ≥ 새 값 4096Mi)"` → 게이트 3 block. 가정값이면 reason 끝에 `(가정값: memory_limit)` |
| 3 | `server._report_verification`: `OUTCOMES = {1: resolved, 0: escalated "조치 효과 없음 — 사람 확인", -1: escalated "악화 — 수동 롤백 필요"}` → `Incident.close(status, note, now)`(closed_at + 타이머 취소). outcome이 세 값이 아니면 `invalid_envelope context.outcome`. 닫힌 뒤 `_finish` 태스크: `planner.update(cause, level, action_id, reward=outcome)` → `knowledge.store_evaluation(**evaluation_payload)`. 실패하면 `evaluation=None`("확인 불가"), 장애는 닫힌 채. `IncidentStore.open_for`는 이미 `is_open`(closed_at 없음)만 보므로 다음 카드는 새 INC. `policy.yaml verification_timeout_s: 180` — `pipeline`이 verifying 뒤 `inc.verification_timer`(asyncio.Task)를 만들고, 시간 안에 카드가 없으면 escalated "검증 응답 없음" + 닫음(store_evaluation 안 보냄). 늦게 온 카드는 `note: already_closed` |
| 3' | `store_evaluation` payload: 필수 7 + confidence · recovery_s(`decided_at_s`, 없으면 t0→closed_at) · refuted_causes(이름만) · actions[{action_id, t0, outcome, reward=outcome, side_effect=검증 카드 값 그대로}] · evidence_refs(진단에 쓴 코드 있는 증거, usage selected, template_id) · version·ground_truth_cause null · **symptom** = `es.query`(search_cases에 보낸 문장, `inc.symptom`에 보관) |
| 4 | `action_catalog.yaml`에 `parameters: {memory: "<value>"}`(A3) · `{replicas: "<current+2>"}`(A1) · `{pod: "<pod>"}`(A6) — execute 템플릿과 같은 자리를 같은 target으로 채움. `affected_services = [service] + EV-12 data.callee`(중복 제거). `inc.actions[0]`에 `target`·`parameters` 기록 |
| 5 | `build_state`: replicas를 먼저 정하고 `cpu_ratio = cpu / (replicas × limit)`. replicas 모르면(assume_replicas null) cpu_ratio도 None → 게이트 2 insufficient_data. state 문자열 `cpu_cores 0.7 / (replicas 2 × limit 2.0)` |
| 6 | `get_incident`에 `symptom` · `outcome` · `evaluation` 추가. `run_scenario.py`는 검증 카드 뒤 `settle_close`(evaluation이 찍힐 때까지, HTTP는 최대 15초)로 기다리고 `status == resolved` + `evaluation.accepted`를 본다 |

그 밖에:
- 검증 카드 처리는 동기(상태 전이·closed_at), 점수표·store_evaluation만 뒤에서. 이벤트 루프 밖(동기 테스트)에서는 뒤처리를 보내지 않는다 (`_start_pipeline`과 같은 규칙).
- 점수표 갱신은 `data/scoreboard.json`에 남는다 (gitignore). 대본을 다시 돌리면 A3 점수가 0.72에서 시작 — 시연 전에 `data/` 지우면 초기값.
- 이 PC처럼 kubectl은 있고 클러스터가 없으면 `current_memory_limit`과 dry-run이 각각 연결 실패까지 몇 초씩 걸린다(파이프라인 ~10초). 루프는 안 막히지만 로그에 "클러스터 없음"이 길게 남는다.

### 남은 것
- **reward는 1차엔 outcome 그대로**(+1/0/−1). recovery_s·side_effect·confidence를 섞는 보상 공식은 튜닝 주.
- `store_evaluation`의 `version`(배포 버전)·`ground_truth_cause`(사람 라벨)는 null — Knowledge와 채우는 시점 합의 필요. `evidence_refs[].usage`는 지금 전부 `selected`(원인 규칙에 쓰인 것만 고르는 구분은 다음).
- `escalated`(0/−1)로 닫힌 뒤 사람 확인·수동 롤백을 알리는 경로 없음. `rolled_back` 상태는 아직 안 씀.
- 11/17~ 실제 클러스터: replicas·CPU limit도 Deployment에서 읽어 `assume_replicas`·`cpu_limit_cores` 가정 제거 (메모리 한도는 이번에 kubectl로 읽음).
- 대본에서 Log 카드(L1) 첫 바퀴가 "원인 없음 → escalated"로 찍힌 뒤 Metric 카드 바퀴에서 덮인다 — 두 카드가 바로 이어 오면 첫 바퀴가 돌 때 이미 L2라서. 결과엔 영향 없지만 로그가 헷갈림.

## 2026-11-17 (화) — 실제 실행·롤백 (kind 클러스터, 브랜치 rca/execute)

### 시킨 것
이 PC에 kind 클러스터(`kind-aiops`) + `default/ts-order-service`(nginx, replicas 2, limit 2Gi) + SA `rca-actuator`. 단계마다 pytest, 커밋 안 함.
1. `RCA_NAMESPACE`(기본 default, `.env.example`)를 모든 kubectl 명령에 `-n`으로. `deploy/README.md`에 네임스페이스 치환·kind 127.0.0.1 주의.
2. 조치별 dry-run 템플릿: `rollout restart`(A7)·`rollout pause`(A12)는 `--dry-run`이 없다 → 카탈로그 `dry_run` 키(patch --dry-run=server). JSON은 리스트로 subprocess에.
3. 실제 적용 경로: 게이트 auto + dry-run ok True + `RCA_EXECUTE=1`이면 `actuator.execute`(to_thread) → `actions[0].executed`. 실패 → escalated "실행 실패".
   카탈로그 `rollback_cmd`(A3 이전 한도 · A1 원래 replicas · A12 resume, A11 없음) → 검증 −1이면 롤백 후 `rolled_back`.
4. kind에서 진짜로: `RCA_EXECUTE=1 run_scenario --inproc` → 3072Mi, rollout 정상. `--outcome -1` → 롤백 → 2Gi. 끝에 2Gi 원복, 환경변수 해제.
5. SPEC 8절 · README · DEVLOG · pytest · mock 종료.

### 결과
- pytest **152개 통과** (11/17 오전 135 → +17: actuator 9 · pipeline 4 · server 5, 기존 2개 수정).
- 사전 확인(오전, 코드 수정 없이): admin kubeconfig와 SA `rca-actuator` 최소 권한 kubeconfig 둘 다 `--inproc` 대본이 게이트 3 "dry-run ok"(ok=True) · A3 3072Mi · resolved, 한도 2Gi 유지.
  SA로 `delete namespace`·`get secrets -A`·`delete deployment`·`get pods -n kube-system`·`get configmaps` 전부 Forbidden. 이때 발견한 것 → 이번 1·2번.
- A7·A12 dry-run을 kind에서 직접 (`actuator.dry_run`, 코드 2번 뒤):
```
A7:  ok=True  kubectl patch deployment/ts-order-service -p '{"spec":{"template":{"metadata":{"annotations":{"kubectl.kubernetes.io/restartedAt":"2026-11-16T16:09:25.514Z"}}}}}' --dry-run=server -n default
A12: ok=True  kubectl patch deployment/ts-order-service -p '{"spec":{"paused":true}}' --dry-run=server -n default
A3·A11·A1 도 ok=True. 끝난 뒤 generation 2 · paused 없음 · restartedAt 없음 (dry-run 이라 안 바뀜)
```
- mock 4개 + `RCA_EXECUTE=1 python tests/run_scenario.py --inproc` (kind, admin kubeconfig, 시작 한도 2Gi):
```
[rca] INC-20261116-001 gate A3: auto @5 policy — auto_if 전부 만족: reversible=True, min_confidence=0.8
[rca] INC-20261116-001 execute A3: ok=True kubectl set resources deployment/ts-order-service --limits=memory=3072Mi -n default → deployment.apps/ts-order-service resource requirements updated
[rca] INC-20261116-001 verifying: A3 t0=2026-11-16T16:13:02.558Z max_wait_s=120 (검증 카드 180초 대기)
   actions:
     A3 raise_memory_limit dry_run.ok=True parameters={'memory': '3072Mi'} verification={'accepted': True, 'max_wait_s': 120}
       executed={'ok': True, 'command': '… --limits=memory=3072Mi -n default', 'output': 'deployment.apps/ts-order-service resource requirements updated', 'at': '2026-11-16T16:13:13.554Z'}
       rollback_command=kubectl set resources deployment/ts-order-service --limits=memory=2Gi
[rca] INC-20261116-001 resolved (outcome +1) · 점수표 memory_leak/L2/A3 reward=+1 → 0.904 · store_evaluation → KN-0032
== 요약  cause OK · actions ['A3'] OK · status resolved (기대 resolved) OK · execute = RCA_EXECUTE=1 — 적용됨 ok=True   (exit 0)
$ kubectl get deployment ts-order-service -o jsonpath='{…limits.memory}'   → 3Gi   (= 3072Mi. k8s 가 Gi 로 정규화해 보여줌)
$ kubectl rollout status deployment/ts-order-service                        → successfully rolled out
```
- 2Gi로 되돌린 뒤 `RCA_EXECUTE=1 python tests/run_scenario.py --inproc --outcome -1`:
```
[rca] INC-20261116-001 execute A3: ok=True … --limits=memory=3072Mi -n default → resource requirements updated
[rca] INC-20261116-001 outcome -1 → 롤백 실행: kubectl set resources deployment/ts-order-service --limits=memory=2Gi
[rca] INC-20261116-001 rolled_back: kubectl set resources deployment/ts-order-service --limits=memory=2Gi -n default → resource requirements updated
[rca] INC-20261116-001 점수표 memory_leak/L2/A3 reward=-1 → 0.3328 · store_evaluation → KN-0032
   "status": "rolled_back", "note": null, "closed_at": "2026-11-16T16:14:02.611Z"
   rolled_back={'ok': True, 'command': '… --limits=memory=2Gi -n default', 'at': '2026-11-16T16:14:02.611Z'}
== 요약  status rolled_back (기대 rolled_back) OK   (exit 0)
$ kubectl get deployment … limits.memory → 2Gi · rollout status → successfully rolled out   (generation 6: 실행 1 + 수동 원복 1 + 실행 1 + 롤백 1)
```
- 끝: 한도 2Gi · replicas 2 · paused 없음. `RCA_EXECUTE`·`KUBECONFIG` 비움, mock 4개 종료. 커밋 없음.

### 부족했던 점
1. **`rollout restart`·`rollout pause`·`rollout resume`에 `--dry-run`이 없다** (kubectl v1.36). 기존 코드는 execute 뒤에 무조건 `--dry-run=server`를 붙여 A7·A12는 RBAC와 무관하게 게이트 3에서 항상 block 됐을 것 (`error: unknown flag`). 이번 대본은 A3라 안 드러났다.
2. **`deploy/rca-serviceaccount.yaml`은 `train-ticket`, 이 PC는 `default`** — 그대로 apply 불가. 오전엔 스크래치 사본으로 치환해 적용했다. kubectl 명령에 네임스페이스가 없어서 kubeconfig context의 namespace에 기대고 있었다.
3. k8s가 `3072Mi`를 `3Gi`로 정규화해 보여준다 — `parameters.memory`는 `3072Mi`인데 `kubectl get`은 `3Gi`. 값은 같지만 검증 쪽(Metric)이 문자열 비교하면 어긋날 수 있다.
4. Windows에서 kubectl 한 번이 3~5초 — dry-run 2번 + 현재 한도 읽기 + 실행이면 파이프라인 ~15초. to_thread라 루프는 안 막힌다.
5. outcome −1 롤백은 subprocess라 검증 카드 응답 안에서 동기로 돌릴 수 없다 → 뒤에서 돌리고, 도는 동안 상태를 어떻게 보일지 정해야 했다.
6. `test_execute_runs_when_enabled_and_dry_run_ok`에서 kubectl 호출 순서를 "get → dry-run → …"으로 가정했는데 실제는 A11 dry-run → (A3 target) get → A3 dry-run → 실행. 테스트를 `get` 빼고 보게 고쳤다.

### 고친 방법
| # | 방법 |
|---|---|
| 1 | 카탈로그 `actions.<id>.dry_run`(선택, `--dry-run=server` 포함) — A7 `kubectl patch … restartedAt=<now>`, A12 `kubectl patch … paused:true`. `actuator.dry_run_command`가 있으면 그것, 없으면 execute + 플래그. `<now>`는 dry-run 시각. 명령은 `shlex.split` → 리스트로 `subprocess.run` (Windows list2cmdline이 JSON 따옴표를 `\"`로 이스케이프해 kubectl이 그대로 받는다 — kind에서 ok=True 확인) |
| 2 | `actuator.namespace()` = `RCA_NAMESPACE` 또는 `default`. `_run`이 모든 argv 끝에 `["-n", ns]`, 기록되는 command 문자열에도 `-n ns`. `.env.example`에 `RCA_NAMESPACE=default`. yaml은 그대로 두고 `deploy/README.md`에 세 곳 치환 + kind 127.0.0.1 한 줄 |
| 3 | SPEC 8절·README에 명시: `parameters.memory`는 RCA가 보낸 값(`3072Mi`), 클러스터 표기는 `3Gi`일 수 있음 — Metric 검증이 값을 볼 땐 quantity 비교 필요 (남은 것) |
| 4 | 그대로 둠 (to_thread). README 주의에 적음 |
| 5 | `server._start_rollback`: 검증 타이머 취소 → `status executing`, `note "악화 — 롤백 실행 중"`, `closed_at` 아직 없음 → 뒤에서 `actuator.rollback(actions[0].rollback_command)`(to_thread) → ok면 `close("rolled_back")`, 아니면 `close("escalated", "롤백 실패: …")` → 점수표·store_evaluation. 새 status 값은 안 늘렸다 |
| 6 | 테스트 helper `kubectl_commands(ran)`이 `get`을 거른다 |

그 밖에 결정한 것:
- 실행 조건은 **dry-run `ok is True`** — `None`(kubectl·클러스터 없음)이면 `RCA_EXECUTE=1`이어도 건너뛰고 로그 "dry-run 확인 못 함". 실행 실패면 `start_verification`을 보내지 않는다 (검증할 게 없음).
- `rollback_command`는 **실행 때** 채워 둔다 (A3는 실행 전 읽은 `current_memory`). 검증 시점에 `RCA_EXECUTE`가 꺼져 있거나 `executed.ok`가 True가 아니면 롤백을 돌리지 않고 기존대로 `escalated "악화 — 수동 롤백 필요"`.
- `actuator.execute`는 execute 템플릿 그대로(`rollout restart`), `dry_run` 템플릿은 게이트 3 전용. 테스트 `test_execute_ignores_dry_run_template`.
- `run_scenario.py --outcome {1,0,-1}`: 기대 status를 outcome과 `executed`로 정한다 (−1 + 적용됨 + rollback_command → `rolled_back`).
- `get_incident actions[0]`에 `executed`·`rollback_command`·`rolled_back` 추가 (SPEC 2절).

### 남은 것
- **A1 롤백 값 `<current>`가 가정값**(`policy.yaml assume_replicas`)일 수 있다 — replicas·CPU limit를 Deployment에서 읽는 일(11/15부터 남은 것)과 함께. 그 전엔 A1 실제 실행은 켜지 말 것.
- Metric이 `parameters.memory`(`3072Mi`)와 클러스터 값(`3Gi`)을 비교한다면 quantity 단위 비교로 합의.
- `rolled_back`·`escalated "롤백 실패"` 뒤 사람 알림 경로 없음. `require_approval`·`hold`도 여전히 escalated로만.
- SA `rca-actuator`로 실제 실행(RCA_EXECUTE=1)은 아직 안 돌려 봄 — dry-run·현재 한도 읽기만 확인. Role에 `deployments patch`가 있으니 `set resources`는 되겠지만 확인 필요.
- 대본 첫 바퀴(L1) "원인 없음 → escalated" 로그는 그대로 (결과엔 영향 없음).
- `data/rca-kubeconfig.yaml`(SA 토큰 2시간)과 kind의 `default/rca-actuator` SA·Role·RoleBinding이 남아 있다.

### 추가 (같은 날 오후) — 게이트 2 입력을 Deployment에서 · SA 계정으로 실제 실행

**시킨 것** ① `actuator.current_replicas(name)`(`.spec.replicas`, 클러스터 없으면 None) → `build_state`에서 Metric 응답에 replicas 없으면 이걸, 그것도 None일 때만 `assume_replicas`(가정값 표시). A1 `<current>`도 이 값.
② SA `rca-actuator` 토큰 새로 뽑아 `data/rca-kubeconfig.yaml` 갱신 → 그 KUBECONFIG + `RCA_EXECUTE=1 run_scenario --inproc --outcome -1` → 3072Mi → 롤백 2Gi → rolled_back 인지. Forbidden이면 Role에서 빠진 것만 알리기.

**결과**
- pytest **165개 통과** (152 → +13: actuator 8 · pipeline 5). 커밋 안 함.
- ② SA kubeconfig(`system:serviceaccount:default:rca-actuator`) + `RCA_EXECUTE=1` + `RCA_NAMESPACE=default`, 시작 한도 2Gi:
```
[rca] INC-20261116-001 gate A3: auto @5 policy — auto_if 전부 만족: reversible=True, min_confidence=0.8
          2 impact   pass   대체 규칙 만족: replicas 2 ≥ 2, cpu_ratio 0.17 < 0.6        ← "(가정값)" 없음: replicas·limits.cpu 를 Deployment 에서 읽음
[rca] INC-20261116-001 execute A3: ok=True kubectl set resources deployment/ts-order-service --limits=memory=3072Mi -n default → resource requirements updated
[rca] INC-20261116-001 outcome -1 → 롤백 실행: kubectl set resources deployment/ts-order-service --limits=memory=2Gi
[rca] INC-20261116-001 rolled_back: … --limits=memory=2Gi -n default → resource requirements updated
[rca] INC-20261116-001 점수표 memory_leak/L2/A3 reward=-1 → -0.067 · store_evaluation → KN-0032
   status = rolled_back (기대 rolled_back) OK · execute = RCA_EXECUTE=1 — 적용됨 ok=True   (exit 0)
$ kubectl get deployment … limits.memory → 2Gi (generation 8) · rollout status → successfully rolled out
```
**Forbidden 없음** — Role의 `deployments get/patch`로 현재 값 읽기(replicas·limits.cpu·limits.memory)·`set resources`·롤백이 전부 통했다. Role에 빠진 것 없음.
- 끝: 한도 2Gi · replicas 2 · paused 없음. `KUBECONFIG`·`RCA_EXECUTE`·`RCA_NAMESPACE` 비움, mock 종료.

**부족했던 점 → 고친 것**
1. replicas만 Deployment에서 읽으면 `cpu_limit_cores`가 여전히 policy 가정값이라 게이트 2 reason의 "(가정값)"이 안 없어진다 → 시킨 것엔 없었지만 같은 `kubectl get deployment` 한 번으로 **`limits.cpu`도 읽는다** (`actuator.current_cpu_limit_cores`, "2"·"500m"·"1.5" → 코어 `parse_cpu_cores`). 못 읽으면 policy 값 + 가정값 표시. 그래서 kind에선 reason에 "(가정값)"이 없고, kubectl 없는 테스트 환경에선 전처럼 둘 다 가정값.
2. `build_state`가 kubectl을 부르게 되어 블로킹 → `build_state(es, pol, service)`를 `asyncio.to_thread`로. `service=None`이면 kubectl을 안 부른다 (단위 테스트는 그대로).
3. state 문자열에 출처를 남긴다: `replicas 2 (deployment), cpu_cores 0.7 / (replicas 2 × limit 2.0 (deployment))` / 가정이면 `replicas 가정 2, … limit 2.0 (가정)`. Metric 응답 replicas가 먼저면 replicas 출처 표시 없음.
4. 우선순위: replicas = Metric → Deployment → 가정. CPU limit = Deployment → 가정 (Metric은 보내지 않음). 테스트 `test_build_state_prefers_metric_replicas_then_deployment`, `test_no_cluster_falls_back_to_assumed_values`, `test_a1_rollback_uses_deployment_replicas`(replicas 3 → execute `--replicas=5`, rollback `--replicas=3`).
5. 파이프라인의 kubectl 순서가 바뀜: build_state(get replicas, get cpu) → A11 dry-run → A3 get memory → A3 dry-run → 실행. Windows에선 kubectl 한 번에 2~3초라 한 바퀴가 ~15초(17:03:53 gate → 17:04:05 executed).

**남은 것**
- `data/scoreboard.json`의 memory_leak/L2/A3가 세 번의 −1·+1 실행으로 −0.067까지 내려갔다 — 시연 전 `data/` 지울 것 (A3가 A11 아래로 내려가도 A11은 schema_changed 때문에 require_approval 이라 결과는 같지만 점수가 보기 싫다).
- `kubectl get deployment`를 바퀴마다 세 번(replicas·cpu·memory) 부른다 — 한 번에 `-o json`으로 읽어 세 값을 나누면 Windows에서 5초쯤 줄어든다.
- `data/rca-kubeconfig.yaml` 토큰은 2시간짜리. kind의 `default/rca-actuator`는 그대로 둠.

### 추가 2 (같은 날 저녁) — Deployment 읽기를 한 바퀴에 kubectl 한 번으로

**시킨 것** `build_state`와 A3 target이 `kubectl get deployment`를 replicas·limits.cpu·limits.memory 세 번 부른다 → `actuator.deployment_snapshot(name) -> dict | None`로 `-o json` 한 번만 읽어 `{replicas, cpu_limit_cores, memory_limit}`. `current_replicas`·`current_cpu_limit_cores`·`current_memory_limit`은 snapshot을 받는 얇은 함수. 파이프라인은 바퀴당 snapshot 한 번을 build_state와 A3 target에 같이 넘긴다. 못 읽으면 None → 가정값 경로.

**결과**
- pytest **165개 통과** (개수 같음: jsonpath 테스트 7개 → snapshot 테스트 6개 + parse 1개, 파이프라인 테스트 교체). 커밋 안 함.
- kind, `RCA_EXECUTE` 없이 `python tests/run_scenario.py --inproc` — 결과 같음:
```
[rca] ts-order-service deployment: replicas=2 cpu_limit=2.0 memory_limit=2Gi        ← 바퀴당 한 줄 = kubectl get 한 번
          2 impact   pass   대체 규칙 만족: replicas 2 ≥ 2, cpu_ratio 0.17 < 0.6       ← "(가정값)" 없음
     A3 raise_memory_limit dry_run.ok=True parameters={'memory': '3072Mi'}  executed=None
   status = resolved (기대 resolved) OK · execute = dry-run 까지 (RCA_EXECUTE 없음)   (exit 0, 대본 전체 28초)
$ kubectl get deployment … → limit 2Gi · replicas 2 · generation 8 (안 바뀜)
```

**고친 방법**
- `actuator.deployment_snapshot`: `kubectl get deployment/<name> -o json -n <ns>` → `spec.replicas`(정수 아니면 None + 로그), 첫 컨테이너 `resources.limits.cpu`(`parse_cpu_cores`, 못 읽으면 None + 로그)·`limits.memory`(원문). kubectl·클러스터 없음·JSON 아님·NotFound → None + "Deployment 확인 불가". `_run` 결과에 `stdout`을 따로 둬서(JSON 파싱용) stderr 경고와 섞이지 않게.
- `pipeline.run`: `snapshot = await to_thread(deployment_snapshot, service)` 한 번 → `build_state(es, pol, snapshot)` · `_target(inc, cand, state, pol, snapshot)`. 둘 다 이제 kubectl을 안 부르므로 스레드 밖에서 동기로 (dry-run만 to_thread).
- 테스트: `tests/test_actuator.py`의 `deployment_json(replicas, cpu, memory, limits)`·`fake_deployment(monkeypatch, …)`(get -o json엔 JSON, 나머지 명령은 returncode 0)를 pipeline·server 테스트가 공유. `test_replicas_and_cpu_limit_from_deployment_without_assumption`: 바퀴당 `get`이 정확히 1번이고 바퀴 첫머리(dry-run 전), 전체 kubectl 3번(get + A11 dry-run + A3 dry-run), 값 세 개(replicas 2·current_memory 2Gi·value 3072Mi). `test_snapshot_partial_values_fall_back_per_field`: limit 없는 Deployment → replicas만 snapshot, CPU·메모리는 가정값.

**남은 것**
- `deployment_snapshot`은 첫 컨테이너만 본다 (sidecar가 앞에 오는 Deployment면 틀린 한도). 컨테이너 이름을 policy에 두거나 서비스명과 같은 컨테이너를 고르는 건 다음.
- `data/scoreboard.json` memory_leak/L2/A3 = 0.2531 (반복 실행 흔적). 시연 전 `data/` 정리.

### 추가 3 (같은 날 밤) — 보상 공식 (브랜치 rca/reward)

**시킨 것** `planner.update(reward=outcome)`을 설계서 식으로: `R = w_slo·ΔSLO + w_lat·Δlat − w_res·C_res − w_dis·I_dis − w_rec·T_rec + w_pro·proactive`, [−1, 1].
새 모듈 `rca/reward.py compute(incident, verification_context, candidate, policy) -> {reward, terms}`. 재료는 검증 카드 `before·after(p99_ms, error_rate)`·`decided_at_s`·`side_effect`,
카탈로그 `cost`·`disruption`(1차 6종), `start_verification` 응답 `max_wait_s`, 장애의 `opened_by`·`max_level`. 가중치는 `policy.yaml reward:`, 코드에 숫자 없음.
outcome 0이면 이득 항 0, −1이면 −1 고정. `store_evaluation actions[].reward`에도 같은 값. 로그에 항별로. 커밋 안 함.

**결과**
- pytest **178개 통과** (165 → +13: reward 12 · 기존 server 2개 수정 — reward == outcome 이던 단언을 손계산 값으로).
- 손계산 (대본 값): Δlat (820−210)/820 = 0.744 · ΔSLO 0 (대본 카드에 error_rate 없음) · A3 cost 0.2, disruption 0.3, side_effect false → +0 · T_rec 95/120 = 0.792 · 예측으로 열려 L2 → proactive 1
  → R = 0.3·0.744 − 0.1·0.2 − 0.2·0.3 − 0.1·0.792 + 0.3·1 = **0.364**. `test_scenario_outcome_plus_one_matches_hand_calculation`.
  outcome 0 → −(0.02 + 0.06 + 0.079) = −0.159 (음수) · −1 → −1 · before 없음 → slo·lat 0 · side_effect 2개 → dis −0.7 (+0.4) · 항 자르기 [−1, 1].
- mock 4개 + `python tests/run_scenario.py --inproc` (이 PC: kind 클러스터, RCA_EXECUTE 없음 → dry-run 까지, 한도 2Gi 그대로):
```
[rca] INC-20261116-001 verifying: A3 t0=2026-11-16T18:20:22.930Z max_wait_s=120 (검증 카드 180초 대기)
[rca] INC-20261116-001 resolved (outcome +1)
[rca] INC-20261116-001 점수표 memory_leak/L2/A3 outcome=+1 reward=+0.36 (slo +0.00 lat +0.74 res -0.20 dis -0.30 rec -0.79 pro +1) → 0.2864
[rca] INC-20261116-001 store_evaluation → {'accepted': True, 'knowledge_id': 'KN-0032'}
   reward={'reward': 0.364, 'terms': {'slo': 0.0, 'lat': 0.7439, 'res': -0.2, 'dis': -0.3, 'rec': -0.7917, 'pro': 1.0}}   (max_level 2 opened_by prediction)
== 요약  cause OK · actions ['A3'] OK · status resolved OK · store_evaluation OK   (exit 0)
```
  `--outcome 0`: `점수표 memory_leak/L2/A3 outcome=+0 reward=-0.16 (slo +0.00 lat +0.00 res -0.20 dis -0.30 rec -0.79 pro +0) → 0.1527`, status escalated (exit 0).
  mock knowledge 콘솔의 store_evaluation 인자에 `"actions": [{"action_id": "A3", …, "reward": 0.364, "side_effect": false}]`.

**고친 방법**
| # | 방법 |
|---|---|
| 카탈로그 | `actions.<id>`에 `cost`·`disruption`(A1 0.3/0.0 · A3 0.2/0.3 · A6 0.0/0.5 · A7 0.1/0.5 · A11 0.0/0.3 · A12 0.0/0.0). `ActionCandidate.cost`·`.disruption`(없으면 0). `planner.candidate(action_id)`로 점수표 밖에서도 조치 속성 하나 |
| policy | `reward: {w_slo 0.3, w_lat 0.3, w_res 0.1, w_dis 0.2, w_rec 0.1, w_pro 0.3}` + 시킨 것엔 없던 상수도 같이: `epsilon 1e-6`·`side_effect_penalty 0.2`·`max_wait_s_default 120`·`proactive_level 3` ("코드에 숫자 없음"을 지키려고) |
| incident | `max_level`(카드가 붙을 때마다 `set_level`로 올림, 내려가도 남음)·`opened_by`(연 카드의 type). `get_incident`에 둘 다 + `actions[0].reward` |
| server | `_finish`: `_reward(inc, ver)` 한 번 → `actions[0].reward = {reward, terms}` → `planner.update(reward=…)` → `evaluation_payload(…, reward_value)`. 로그 `점수표 memory_leak/L2/A3 outcome=+1 reward=+0.36 (slo +0.00 lat +0.74 res -0.20 dis -0.30 rec -0.79 pro +1) → 0.528`. policy에 `reward:` 절이 없으면 ValueError를 잡아 reward=outcome으로 대신 + 로그 (RCA는 죽지 않는다) |
| reward.py | `_num`으로 before/after 값을 숫자만 읽음(bool·문자열은 없음 취급). Δlat 분모도 `max(before, ε)` (before 0이면 0 나누기 대신 +1·−1 방향으로 잘림). `p99_ms` 없으면 `p99` 키도 봄 |

**부족했던 점 / 남은 것**
- 대본 검증 카드엔 `error_rate`가 없어 ΔSLO 항이 늘 0이다 — Metric 검증 카드 `before·after`에 error_rate가 실제로 오는지 확인 필요 (오면 식이 그대로 먹는다).
- 기본 가중치로는 outcome +1의 상한이 0.9(이득 합), outcome 0의 하한이 −0.32라 최종 합 [−1, 1] 자르기는 −1 고정 말고는 닿지 않는다. 가중치를 키우면 닿는다 (테스트는 가중치 바꿔 확인).
- proactive는 `opened_by == prediction`만 본다 — Log 예측(L1)으로 열려도 1. 탐지 카드로 열린 뒤 예측이 붙은 경우는 0.
- `data/scoreboard.json` memory_leak/L2/A3 는 반복 실행 흔적(0.25 근처). 시연 전 `data/` 정리.

## 2026-11-19 (목) — 팀장 리뷰 반영 (#12)

### 시킨 것
0. 정리: #8 머지로 GitHub가 `rca/execute`를 main 위로 재배치(커밋 ID 바뀜, 내용 같음) → 로컬 `rca/execute`를 `origin/rca/execute`로 옮기고(`git diff` 비어 있음 확인) `rca/reward`를 그 위로 rebase. 푸시 안 함.
1. **가정값이 있으면 실행 금지** — `target.assumed`(memory_limit)나 `state.assumed`(replicas·cpu_limit_cores)가 비어 있지 않으면 `RCA_EXECUTE=1`이어도 dry-run까지만. `executed = {ok: None, reason: "가정값 있음 — 실행 안 함: memory_limit"}`. 롤백 명령도 None이 들어가면 만들지 않는다.
2. **닫힌 장애에 `revised: true` 검증 카드** — 실행됐고 −1이면 롤백 → `rolled_back`, 0이면 `escalated` "정정 — 조치 효과 없음", +1이면 기록만. 롤백 뒤 `store_evaluation`을 같은 incident_id로 다시 보내 정정(Knowledge upsert) + 점수표도 정정 reward로.
3. `evaluation_payload`에 `"status": inc.status`.
4. 파이프라인 `escalated`(원인 불명 L2+·auto 후보 없음·실행 실패 등)는 `policy.yaml escalated_close_s: 600` 뒤 `closed_at`(note 유지). L1 원인 불명 diagnosing 대기는 그대로.

### 결과
- 0: `git diff origin/rca/execute rca/execute` 비어 있음 → `branch -f`. `rca/reward`의 작업 트리 변경을 먼저 커밋(`627c281` "rca: 보상 공식 (설계서 R식) — 점수표·store_evaluation에 반영") 후 `rebase --onto origin/rca/execute c3d3b27` — 충돌 없음. 지금 `rca/reward` = `627c281` → `63d33ef`(origin/rca/execute 끝).
- pytest **176개 통과** (165 → +11: pipeline 4 · server 7. actuator 는 기존 테스트에 None 자리 단언만, 기존 2개는 가정값 경로에 맞춰 수정). 커밋 안 함.
- mock 4개 + `python tests/run_scenario.py --inproc` (이 PC: kubectl 있음, kind 클러스터는 꺼져 있어 TLS handshake timeout → kubectl마다 15초 타임아웃, 대본 전체 70초):
```
── 파이프라인 끝  status verifying · cause memory_leak (0.9) · A11 require_approval · A3 auto
     3 dry_run  pass  경고로 통과 (kubectl 실행 실패: TimeoutExpired … (가정값: memory_limit))
   A3 raise_memory_limit dry_run.ok=None parameters={'memory': '1Gi'}
       executed=None            rollback_command=None        ← 전엔 `--limits=memory=None` 이 들어갔다
[rca] INC-20261119-001 resolved (outcome +1) · 점수표 memory_leak/L2/A3 reward=+1 → 0.4069 · store_evaluation → KN-0032
   status = resolved (기대 resolved) OK · execute = dry-run 까지 (RCA_EXECUTE 없음)   (exit 0)
```
- 같은 환경에서 `RCA_EXECUTE=1 … --outcome -1` (가정값 금지 경로):
```
[rca] INC-20261119-001 execute A3 건너뜀 — 가정값 있음 — 실행 안 함: replicas, cpu_limit_cores, memory_limit
       executed={'ok': None, 'reason': '가정값 있음 — 실행 안 함: replicas, cpu_limit_cores, memory_limit'}   rollback_command=None
[rca] INC-20261119-001 escalated (outcome -1): 악화 — 수동 롤백 필요 · 점수표 reward=-1 → -0.0152 · store_evaluation → KN-0032
   status = escalated (기대 escalated) OK · execute = RCA_EXECUTE=1 — 적용 안 됨(가정값 있음 — …)   (exit 0)
```
- mock knowledge 콘솔의 `store_evaluation` 인자에 `"status": "resolved"` / `"status": "escalated"` 가 찍힌다.
- revised·escalated_close 경로는 kind가 꺼져 있어 테스트(가짜 kubectl)로만 확인. kind 켜고 `--outcome -1` → `rolled_back` 재확인은 다음.

### 고친 방법
| # | 방법 |
|---|---|
| 1 | `pipeline.assumed_values(state, target)` = `state.assumed + target.assumed`(순서 유지·중복 제거). `run`의 실행 분기: `RCA_EXECUTE=1` → 가정값 있으면 `executed = {ok: None, reason}` + 로그 "건너뜀" → 아니면 dry-run ok True일 때만 `actuator.execute`. `actuator.fill`이 값 `None`인 자리를 KeyError로 — `rollback_command`가 None을 돌려준다(전엔 `"None"` 문자열로 채워 `--limits=memory=None`). dry-run·execute 템플릿도 None 자리는 "채울 수 없는 자리"로 ok False. 테스트 `test_execute_refused_when_any_value_is_assumed`(limit 없는 Deployment: dry-run ok True인데 executed ok None, rollback None, 실제 적용 kubectl 없음) · `test_execute_refused_when_replicas_or_cpu_limit_assumed` · `test_rollback_command_filled_from_target`에 current_memory None 케이스. 기존 `test_execute_skipped_when_dry_run_not_confirmed`는 fake_deployment + dry_run 가짜(ok None)로 바꿔 가정값 없이 dry-run 미확인만 보게 |
| 2 | `server._report_verification`: 닫힌 장애 + `context.revised is True` + outcome ∈ {−1, 0} → `_revise`. −1이고 `_rollback_possible`(실행 ok True · rollback_command · 아직 `rolled_back` None · RCA_EXECUTE=1)이면 기존 `_start_rollback` 그대로(→ `_rollback_then_close` → `_finish`), 아니면 `REVISED` 표({0: "정정 — 조치 효과 없음", −1: "정정 — 악화, 수동 롤백 필요"})로 `close` + `_after_close`. `_finish`는 그대로 `planner.update(reward=outcome)` + `store_evaluation`(같은 incident_id) — 두 번째 전송이 정정. +1은 기존 `already_closed` 경로(기록만). 응답 note `revised (resolved → rolling back)` / `revised (resolved → escalated)`. `_rollback_possible`에 `rolled_back is None` 조건 추가(정정 −1이 두 번 와도 두 번 되돌리지 않게). 테스트 5개: `test_revised_minus_one_after_resolved_rolls_back_and_corrects`(rolled_back · store_evaluation 2번 같은 incident_id · status resolved→rolled_back · 점수표 +1 뒤 −1 한 번 더) · `test_revised_zero_…`(escalated 정정 note, 롤백 없음) · `test_revised_plus_one_after_escalated_is_recorded_only`(상태·closed_at 그대로, 재전송 없음) · `test_revised_minus_one_without_execute_env_…` · `test_revised_card_on_open_incident_is_normal_verification` |
| 3 | `evaluation_payload`에 `"status": inc.status`. 기존 테스트 2개에 `status` 단언 추가. SPEC 3절 payload 예시·설명 |
| 4 | `policy.yaml escalated_close_s: 600`. `pipeline.escalate(inc, note, pol)`(공개, server의 "파이프라인 실패"도 이걸 씀)이 `inc.escalate_timer`(asyncio.Task)를 걸고, 시간 뒤 `status == escalated and is_open`이면 `close("escalated", note)` — note 유지, store_evaluation 없음. `pipeline.run` 첫머리에서 타이머 취소(새 카드로 다시 도는 경우), `Incident.close`가 두 타이머 모두 취소. `Incident.escalate_timer` 필드 추가. 이벤트 루프 밖이면 타이머 없음(동기 테스트). 테스트: pipeline `test_escalated_closes_after_timeout_keeping_note`(+ L1 diagnosing은 안 닫힘) · `test_rerun_cancels_escalated_close_timer`, server `test_pipeline_escalated_closes_after_timeout_then_new_incident`(닫히기 전 Trace 카드는 붙고, 타임아웃 뒤 Metric 카드는 INC-…-002) · `test_level_1_unknown_cause_does_not_close_after_timeout` |

그 밖에:
- `run_scenario.py` 요약의 `execute =` 줄: `executed.ok None`이면 "적용 안 됨(이유)"로 — 전엔 `{ok: None}`도 "적용됨 ok=None"으로 찍혔다.
- README(실제 실행 주의 2줄 · escalated 닫힘 1줄) · SPEC 2절(정정 카드 표, escalated 닫힘) · 8절(가정값 금지, 롤백 None).
- `rca/reward`를 이 위로 rebase (충돌: `test_server.py`·DEVLOG, 양쪽 다 살림). 정정 카드(revised −1·0)로 `store_evaluation`을 다시 보낼 때도 `_finish` → `_reward`가 정정 카드 context 로 보상 공식을 다시 계산한다 — revised −1 은 공식대로 −1 고정, 0 은 비용 항만. `actions[0].reward`도 정정값으로 덮인다. 테스트 `test_revised_minus_one_…`·`test_revised_zero_…`에 `formula_reward` 기대값.
- 바인드 주소: `FastMCP(host="0.0.0.0", port=8105)` 고정 → 환경변수 `RCA_HOST`(기본 127.0.0.1)·`RCA_PORT`(기본 8105), `server.bind()`. 공용 서버는 연구실 규칙대로 127.0.0.1(외부는 SSH 터널), 노트북에서 팀원이 직접 붙을 땐 `RCA_HOST=0.0.0.0`. `.env.example` 2줄, README 1줄, 테스트 3개 (환경변수 없음·빈 값 → 127.0.0.1:8105).

### 남은 것
- `rca/reward`를 이 변경 위로 다시 rebase 해야 한다 — `evaluation_payload`·`_learn`·`test_server.py`가 양쪽에서 바뀌어 충돌이 날 것 (reward 브랜치의 `reward` 계산이 정정 경로에서도 같은 함수를 타도록 맞출 것).
- 정정 카드가 `rolled_back`으로 닫힌 장애에 또 −1로 오면 롤백은 안 하고 `escalated` "정정 — 악화, 수동 롤백 필요"로 덮는다 — 이미 되돌린 뒤라 note가 어색함. "이미 롤백됨"으로 구분할지 결정 필요.
- `escalated_close_s` 동안 `escalated`인 채로 열려 있으므로 그 사이 같은 서비스 카드는 붙기만 하고(단계 안 오르면) 파이프라인은 안 돈다 — 의도한 동작이지만 로그에 escalated 장애에 카드가 쌓이는 걸로 보일 수 있다.
- kind가 꺼져 있어(TLS handshake timeout) 실제 롤백 경로는 테스트(가짜 kubectl)로만 확인. 켜고 `RCA_EXECUTE=1 --outcome -1` 재확인.

## 2026-11-19 (목) — 승인 대기 흐름 (브랜치 rca/approval, rca/reward 위)

### 시킨 것
파이프라인이 게이트 결과 `require_approval`인 후보를 건너뛰고 다음 auto 후보로 가던 것을 바꿈:
1. 후보 순서대로 보다가 **첫 `require_approval`**(그 앞에 auto 후보 없음)에서 멈춰 `awaiting_approval`, `incident.pending_approval = {action_id, gate, reason, requested_at, expires_at}`, `policy.yaml approval_wait_s`(600) 타이머. 앞에 auto 후보가 있으면 지금처럼 그것 실행.
2. 새 MCP 도구 `approve_action(incident_id, action_id, decision, approver, note=None)` — 인자만. 응답 `{accepted, incident_id, action_id, decision, status}`. 모르는 incident → `unknown_incident`, 대기 중 아님·action_id 다름 → `invalid_envelope`(field `action_id`).
3. approve → 그 후보로 기존 실행 경로(가정값 금지·RCA_EXECUTE·dry-run ok 전부) → start_verification → verifying. `gate_decisions` 해당 항목에 `approved_by`·`approved_at`.
4. reject·타임아웃 → 그 후보 빼고 다음 후보부터 다시 게이트 순회 (auto면 실행 / 또 require_approval이면 다시 대기 / 없으면 escalated "승인 거절/시간 초과 — 남은 후보 없음"). 타임아웃은 뒤에서(escalated_close_s처럼).
5. `NO_RERUN`에 `awaiting_approval`, `get_incident`에 `pending_approval`, 시작·승인·거절·타임아웃을 `data/approvals.jsonl`에 한 줄씩.
6. `tests/approve.py INC-… A11 approve|reject`(시연용), `run_scenario.py --approve`, 테스트 7종, SPEC 2절·README·DEVLOG. 커밋 안 함.

### 결과
- pytest **207개 통과** (192 → +15: pipeline 8 · server 7). 기존 테스트는 바뀐 흐름에 맞춰 helper만 손봄 (아래).
- mock 4개 + `python tests/run_scenario.py --inproc --approve` (이 PC: kubectl 있음, kind 꺼짐 → kubectl마다 15초 타임아웃, dry-run ok None, RCA_EXECUTE 없음 → dry-run 경로). 대본 전체 54초, exit 0:
```
[rca] INC-20261119-001 gate A11: require_approval @5 policy — auto_if 불만족: schema_changed 알 수 없음(state에 없음)
[rca] INC-20261119-001 awaiting_approval: A11 @5 policy — … (600초 안에 approve_action, 넘기면 다음 후보)
── T+3m 승인 대기 — get_incident.pending_approval
{ "action_id": "A11", "gate": 5, "reason": "auto_if 불만족: schema_changed …", "requested_at": "…08:39:23.998Z", "expires_at": "…08:49:23.998Z" }
[approve] INC-20261119-001 A11 approve approver=run_scenario → executing
[rca] INC-20261119-001 A11 승인 (approver=run_scenario) → 실행 경로
[rca] INC-20261119-001 verifying: A11 t0=… max_wait_s=120                    ← A3 dry-run 은 돌지 않음 (gate = A11→require_approval 하나)
     A11  require_approval  @5 policy   …  (승인: run_scenario @ 2026-11-19T08:40:03.602Z)
[rca] INC-20261119-001 resolved (outcome +1) · 점수표 memory_leak/L2/A11 outcome=+1 reward=+0.38 (… res -0.00 dis -0.30 …) → 0.8152 · store_evaluation → KN-0032
   actions = ['A11'] OK · status = resolved OK · approval= A11 approve · store_evaluation OK
```
  mock knowledge 콘솔의 `store_evaluation` 인자에 `"action_id": "A11"`. `data/approvals.jsonl` 두 줄: `requested`(gate 5, reason, expires_at) → `approve`(approver run_scenario, note "--approve").
- 같은 환경 `--inproc`(기본 = reject, exit 0): `gate A11: require_approval` → `[approve] … A11 reject → planned` → `A11 승인 거절 (approver=run_scenario) — 다음 후보부터 다시 게이트` → `gate A3: auto` → `verifying: A3` (dry-run ok None, parameters 1Gi 가정값) → `resolved (outcome +1)` → `점수표 memory_leak/L2/A3 reward=+0.36 → 0.0986` → `store_evaluation → KN-0032`. 요약 `actions = ['A3'] OK · approval= A11 reject` — 전과 같은 A3 결과에 승인 거절 한 단계가 끼었다. 재수집 없음 (search_cases 두 번 = L1 바퀴 + L2 바퀴).
- revised·타임아웃·L3 두 번째 대기·앞선 auto 후보 경로는 테스트(가짜 kubectl, mock fixture, `approval_wait_s` 0.1 monkeypatch)로만.

### 고친 방법
| # | 방법 |
|---|---|
| 파이프라인 | `run`을 셋으로 나눔: 수집·진단·후보·snapshot까지는 그대로 → `_gate_from(inc, ctx, start, now)`(후보 `start`부터 게이트, 첫 auto → `_act`, 첫 require_approval → `_await_approval`, 둘 다 없으면 escalated) → `_act`(기존 executing → execute → start_verification → verifying 블록 그대로). 멈춘 자리는 `_Ctx(es, result, candidates, state, snapshot, pol, now, index, chosen)`를 `inc.approval_ctx`에 — 이어 돌 때 다시 수집·진단·snapshot 하지 않는다 (바퀴당 kubectl get 한 번 유지) |
| 대기 | `_await_approval`: `awaiting_approval` + `pending_approval` + `gate.record_approval("requested")` + `inc.approval_timer`(`_approval_timeout` → `decide(inc, "timeout")`; 타이머 태스크가 자기 자신을 cancel 하지 않게 먼저 `approval_timer = None`). `Incident.close`가 이 타이머도 취소. `run` 첫머리에서 타이머·pending·ctx 비움 |
| 답 | `pipeline.decide(inc, approve\|reject\|timeout, approver, note, now)`: 타이머 취소 → pending·ctx 비움 → approvals.jsonl 한 줄 → approve면 `gate_decisions`의 그 판정에 `approved_by`·`approved_at` 붙이고 `_act`(t0 = 승인 시각) / 아니면 `status planned` + `_gate_from(index+1)`. 대기 중이 아니면 로그만 하고 무시(기록도 안 함) |
| 서버 | `approve_action`: 검증(unknown_incident → decision → 대기 중 아님 → action_id 다름, 거절은 상태 안 바꿈) → `inc.status`를 바로 `executing`(approve)/`planned`(reject)로 바꿔 겹친 두 번째 호출이 "대기 중 아님"으로 거절되게 → `_run_decision` 태스크(`_tasks`, 예외는 `pipeline.escalate` "파이프라인 실패"). 응답 status는 이 접수 직후 값. `NO_RERUN`에 `awaiting_approval` — `_start_pipeline`이 "카드만 붙임" 로그, `_run_pipeline`의 rerun 도 안 돈다 |
| 기록 | `gate.record_approval(incident_id, action_id, event, approver, note, gate, reason, expires_at, now, data_dir)` → `data/approvals.jsonl` `{incident_id, action_id, event, approver, note, gate, reason, expires_at, at}` (없는 칸 null). `gate.DATA_DIR`를 쓰므로 테스트는 conftest의 tmp_path. `gate_decisions.jsonl`에는 안 쓴다(append 전용이라 항목 수정 불가) — 승인 표시는 `get_incident gate_decisions[]`의 그 항목 + approvals.jsonl |
| 대본 | `run_scenario.py`: `settle`이 `awaiting_approval`에서도 멈추고(`SETTLED`), `pending_approval`을 찍은 뒤 `approve_action`(--approve면 approve, 아니면 reject, approver run_scenario) → 또 대기면 반복. 요약에 `approval=` 줄, 게이트 줄에 `(승인: 누구 @ 언제)`. `tests/approve.py INC-… A11 approve\|reject [--approver] [--note] [URL]` — approve_action 한 번 HTTP 호출, 결과는 `peek.py` |
| 테스트 | memory_leak 첫 후보 A11이 늘 require_approval이라 기존 A3 경로 테스트가 전부 승인 대기에 걸림 → `test_pipeline.run(inc, decision="reject")`·`settle`, `test_server.drain(decision="reject")`가 대기를 reject로 답해 A3 경로를 그대로 봄 (`decision=None`이면 대기 상태에서 멈춤). 바뀐 단언은 `test_a3_at_max_value_is_blocked_at_gate_3`(note "승인 거절/시간 초과 — 남은 후보 없음 (…)")뿐. 새 테스트: 대기(pending_approval 모양·expires_at 600초·A3 안 봄·approvals requested) · approve(가짜 kubectl + RCA_EXECUTE=1 → `kubectl rollout undo` 실제 실행, rollback_command None, approved_by, start_verification A11, A3 dry-run 안 돎) · approve인데 가정값 → 실행 안 함 · reject → A3 · 타임아웃 0.1초 → A3 · L3 A11 거절 → A7 다시 대기 → A3 · 점수표에서 A3가 앞서면 대기 없이 A3(approvals 비어 있음) · 대기 아닐 때 decide 무시 · 서버: 도구 등록 · get_incident pending_approval · approve → 응답 executing → verifying → +1 resolved(store_evaluation A11) + 겹친 두 번째 approve 거절 · reject → planned → A3(재수집 없음) · 타임아웃 · 대기 중 Trace·L3 카드 → 붙기만(pending 그대로, search_cases 1번) · unknown_incident / action_id 다름 / decision 이상 / verifying 뒤 늦은 approve 거절 |

### 남은 것
- 승인한 후보의 dry-run 결과와 Deployment snapshot은 **대기 시작 때** 것이다 — 10분 뒤 승인해도 다시 dry-run 하지 않는다 (reject 뒤 다음 후보의 dry-run은 새로 돈다). 승인 시점에 dry-run을 한 번 더 돌릴지 결정 필요.
- 대기 중 단계가 올라도(L2 → L3) 후보 목록은 대기 시작 때 것이다 (NO_RERUN). 승인 뒤 `inc.level`은 올라간 값으로 start_verification에 간다.
- `approve_action`의 `approver`는 문자열 그대로 믿는다 — 인증 없음 (1차). 공용 서버는 127.0.0.1 + SSH 터널이라 일단 그대로.
- `data/scoreboard.json` memory_leak/L2: A11 0.8152 · A3 −0.0152 (반복 실행 흔적 — 이대로면 다음 대본도 A11 먼저). 시연 전 `data/` 정리.
- CLAUDE.md의 "도구 3개"와 `docs/팀원용_RCA_호출법.md`는 안 고침 (팀원이 부르는 도구는 그대로 3개. approve_action은 사람용).
- kind가 꺼져 있어(Docker Desktop 일시정지) approve → 실제 `rollout undo`는 테스트(가짜 kubectl)로만. 켜고 `RCA_EXECUTE=1 … --approve` 재확인.

### 추가 (같은 날) — 승인 뒤 dry-run 재확인 · 문서 두 줄

**시킨 것** ① `decide(…, "approve")`가 실행 전에 Deployment snapshot과 그 후보의 dry-run을 다시 돌린다(대기 동안 클러스터가 바뀔 수 있으니). 새 dry-run이 ok True가 아니면 실행하지 않고 reject와 같은 경로(다음 후보), note "승인 뒤 dry-run 실패", `gate_decisions` 항목에 `rechecked_at`과 새 dry-run 결과. ② CLAUDE.md "도구 3개" → 4개 + approve_action 한 줄, `docs/팀원용_RCA_호출법.md`에 A11 승인 대기 안내 한 줄. pytest 전체. 커밋 안 함.

**결과**
- pytest **210개 통과** (207 → +3: 재확인 실패 → A3 · 재확인 실패 + 남은 후보 없음 → escalated(note에 실패 이유 같이) · kubectl 없음 ok None → 다음 후보. 기존 approve 테스트 2개는 kubectl 호출 순서(대기 dry-run → 승인 뒤 get + dry-run → 실행)와 `recheck_dry_run` 단언으로 수정, 가정값 테스트는 `fake_deployment(replicas=None)`로).
- 이 PC(kind 꺼짐)에서 `--inproc --approve`: 승인 뒤 재확인 dry-run이 `ok None`(kubectl 타임아웃)이라 **A11을 실행하지 않고 A3로 간다** (exit 0, 대본 ~100초):
```
[rca] INC-20261119-001 awaiting_approval: A11 @5 policy — … (600초 안에 approve_action, 넘기면 다음 후보)
[rca] INC-20261119-001 A11 승인 (approver=run_scenario) 했지만 승인 뒤 dry-run 실패 (A11: kubectl 실행 실패: TimeoutExpired: … rollout undo … --dry-run=server …) — 다음 후보
[rca] INC-20261119-001 gate A3: auto @5 policy → verifying: A3 → resolved (outcome +1)
     A11  require_approval  @5 policy   …  (승인: run_scenario @ 2026-11-19T08:50:21.367Z)      ← get_incident 의 note 에 "승인 뒤 dry-run 실패 (A11: …) — 다음 후보"
   actions = ['A3'] OK · status = resolved OK · approval= A11 approve
```
  kind를 켜면 재확인 dry-run이 ok True → A11 경로(오전 결과와 같음). 켜고 `--approve` 재확인은 다음.

**고친 방법** `decide` approve 분기: `approved_by·approved_at` → `ctx.snapshot = deployment_snapshot` 다시 → `ctx.state = build_state` 다시 → `_target` 다시 → `actuator.dry_run` (to_thread) → 항목에 `rechecked_at`·`recheck_dry_run` → `ok is not True`면 `inc.note = "승인 뒤 dry-run 실패 (A11: <reason>) — 다음 후보"` + `status planned` + `_gate_from(index+1)` / True면 `GateDecision(…, dry_run=새 것)`으로 `_act`. 이후 후보(A3)도 새 snapshot·state를 쓴다. `_gate_from`이 `start > 0`에서 escalated로 끝날 때 기존 note(재확인 실패 이유)를 `· ` 뒤에 붙인다. approvals.jsonl에는 approve 한 줄만(재확인 실패는 note·gate_decisions에).

**남은 것**
- ~~재확인은 "ok True가 아니면"이라 `None`(kubectl·클러스터 없음)도 다음 후보로 간다 — 클러스터 없는 노트북 시연에서 `--approve`로 A11 경로를 볼 수 없다.~~ → 아래 추가 2에서 모드별 기준으로 바꿈.
- 재확인 실패는 approvals.jsonl에 따로 남기지 않는다 (approve 줄 + note + gate_decisions.recheck_dry_run). 감사 기록으로 따로 줄이 필요한지 결정.

### 추가 2 (같은 날) — 승인 뒤 재확인 기준을 모드에 따라

**시킨 것** `RCA_EXECUTE=1`이면 지금처럼 ok True만, 아니면(dry-run 모드) 대기 때 게이트 3과 같게 ok None도 경고 통과(False만 다음 후보). 이유: 클러스터 없는 mock 통합에서도 `--approve`로 A11 경로를 보여줄 수 있어야 함. 테스트 2개, SPEC·README·DEVLOG 한 줄씩. 커밋 안 함.

**결과**
- pytest **212개 통과** (210 → +2: `RCA_EXECUTE` 없음 + kubectl 없음 → approve → A11 verifying(executed None, note None, 로그 "dry-run 모드라 경고로 통과") · `RCA_EXECUTE=1` + None → A3(기존 테스트 이름만 바꿈) · dry-run 모드라도 False는 A3).
- mock 4개 + `--inproc --approve` (kind 꺼짐, RCA_EXECUTE 없음) — **A11 경로로 끝난다** (exit 0):
```
[rca] INC-20261119-001 A11 승인 뒤 dry-run 확인 못 함 — dry-run 모드라 경고로 통과 (kubectl 실행 실패: TimeoutExpired: … rollout undo …)
[rca] INC-20261119-001 A11 승인 (approver=run_scenario) · 승인 뒤 dry-run ok → 실행 경로
[rca] INC-20261119-001 verifying: A11 t0=… → resolved (outcome +1) · 점수표 memory_leak/L2/A11 reward=+0.38 → 0.6858
     A11  require_approval  @5 policy   …  (승인: run_scenario @ 2026-11-19T08:55:10.057Z)   executed=None
   actions = ['A11'] OK · status = resolved OK · approval= A11 approve
```
  `RCA_EXECUTE=1`이면 같은 환경에서 None → A3로 간다 (테스트로만 확인, 추가 1의 대본 결과와 같은 모양).

**고친 방법** `decide` approve 분기 한 줄: `failed = ok is not True if execute_enabled() else ok is False`. None이 경고 통과될 때 로그 "승인 뒤 dry-run 확인 못 함 — dry-run 모드라 경고로 통과 (이유)". 실행 경로(`_act`)는 그대로라 `RCA_EXECUTE=1`이 아니면 어차피 아무것도 적용하지 않는다 — 그래서 None을 통과시켜도 안전.

## 2026-11-20 (목) — 팀장 리뷰 반영 (#20, 브랜치 rca/approval) — 승인 모드 recommend·이어 도는 동안 rerun 막기

### 시킨 것
`git merge origin/main`(CI #21: Python 3.13 matrix + 대본 smoke job) 뒤 PR #20 리뷰 세 가지. 커밋 안 함.
1. `_run_decision`과 `_approval_timeout`이 `decide`를 도는 동안 `inc.pipeline_running = True`(finally False) — 그 사이 온 카드는 기존 rerun 경로로 막히게. `_approval_timeout`에도 `_run_decision`과 같은 try/except → `pipeline.escalate(inc, "파이프라인 실패 (…)")`.
2. `rules/policy.yaml`에 `approval: {mode: recommend, wait_s: 600}` (`approval_wait_s`는 `approval.wait_s`로 옮기고 옛 키도 읽히게). 환경변수 `RCA_APPROVAL_MODE`가 우선.
   - **recommend(기본)**: 후보 순회에서 `require_approval`을 만나면 `pending_approval`에 `kind: "recommendation"`으로 기록만 하고 다음 후보를 계속. auto 후보가 나오면 즉시 실행(대기·타이머 없음). auto 후보가 하나도 없을 때만 지금처럼 `awaiting_approval` + 타이머(`kind: "waiting"`).
   - **wait**: 11/19 동작 그대로 (첫 `require_approval`에서 멈춤).
   - recommendation 상태의 `approve_action` → `invalid_envelope`(field `action_id`, "A3 진행 중 — A11은 추천만, 승인 대기 아님"). `get_incident.pending_approval`에 `kind`.
   - `run_scenario.py --approve`는 `RCA_APPROVAL_MODE=wait`로 돌게, CI scenario job 둘째 step에 `env: RCA_APPROVAL_MODE: wait`.
3. `pending_approval`에 `cards_since`(대기 시작 뒤 붙은 카드 수)·`last_card_at` — 카드가 붙을 때마다 server가 올림.
테스트 갱신(기본 대본은 A3 즉시 + kind recommendation / wait 모드 테스트는 `RCA_APPROVAL_MODE=wait` monkeypatch), SPEC 2절·README·DEVLOG.

### 결과
- `git merge origin/main` — 충돌 없음 (`.github/workflows/test.yml`만 들어옴).
- pytest **222개 통과** (213 → +9: pipeline 6 · planner 1 · server 2). 기존 wait 흐름 테스트 17개(pipeline 10 · server 6 · `_recheck_flow`)는 `wait_mode` fixture(conftest, `monkeypatch.setenv("RCA_APPROVAL_MODE", "wait")`)만 붙여 결과 그대로.
- mock 4개 + `python tests/run_scenario.py --inproc` (기본 recommend, kind 꺼짐 → kubectl 15초 타임아웃, dry-run ok None) — **승인 대기 없이 A3 즉시**, exit 0:
```
[rca] INC-20261120-001 gate A11: require_approval @5 policy — auto_if 불만족: schema_changed 알 수 없음(state에 없음)
[rca] INC-20261120-001 추천만 기록: A11 @5 policy — … (승인 대기 없음, 다음 후보)
[rca] INC-20261120-001 gate A3: auto @5 policy — auto_if 전부 만족: reversible=True, min_confidence=0.8
[rca] INC-20261120-001 verifying: A3 t0=2026-11-20T04:18:31.437Z max_wait_s=120
── 추천만 기록 (recommend 모드, 승인 대기 없음) — get_incident.pending_approval
{ "kind": "recommendation", "action_id": "A11", "gate": 5, "reason": "auto_if 불만족: schema_changed …",
  "requested_at": "2026-11-20T04:18:31.437Z", "cards_since": 0, "last_card_at": null }
[rca] INC-20261120-001 resolved (outcome +1) · 점수표 memory_leak/L2/A3 reward=+0.36 → 0.2339 · store_evaluation → KN-0032
   actions = ['A3'] OK · status = resolved OK · gate = A11→require_approval, A3→auto
   approval= 승인 대기 없음 — A11 추천만 (recommend 모드) · store_evaluation OK
```
- 같은 환경 `RCA_APPROVAL_MODE=wait python tests/run_scenario.py --inproc --approve` (= CI 둘째 step) — 11/19 추가 2와 같은 A11 경로, exit 0:
```
[rca] INC-20261120-001 awaiting_approval: A11 @5 policy — … (600초 안에 approve_action, 넘기면 다음 후보)
── T+3m 승인 대기 — get_incident.pending_approval
{ "kind": "waiting", "action_id": "A11", "gate": 5, "reason": "…", "requested_at": "…04:19:44.803Z",
  "cards_since": 0, "last_card_at": null, "expires_at": "…04:29:44.803Z" }
[approve] INC-20261120-001 A11 approve approver=run_scenario → executing
[rca] INC-20261120-001 A11 승인 뒤 dry-run 확인 못 함 — dry-run 모드라 경고로 통과 (kubectl … TimeoutExpired …)
[rca] INC-20261120-001 A11 승인 (approver=run_scenario) · 승인 뒤 dry-run ok → 실행 경로 → verifying: A11 → resolved (outcome +1)
   actions = ['A11'] OK · status = resolved OK · approval= A11 approve
```
  `--approve` 없이 `RCA_APPROVAL_MODE` 도 없으면(기본) 위 recommend 결과. 옵션이 모드를 켠다 (`--inproc` 에서. HTTP 는 서버 쪽 환경변수 — 대본이 한 줄 경고).

### 고친 방법
| # | 방법 |
|---|---|
| ① rerun 막기 | server에 `_guarded(inc, first)`: `pipeline_running = True` → `rerun = False` → `await first()` → `while inc.rerun and status not in NO_RERUN: pipeline.run` → except `escalate("파이프라인 실패")` → finally `pipeline_running = False`. `_run_pipeline`은 `first = pipeline.run`, `_run_decision`은 `first = pipeline.decide` — 둘이 같은 경로. `approve_action`이 태스크를 만들기 **전에** `pipeline_running = True`(reject는 status `planned`라 NO_RERUN이 아니어서, 태스크가 돌기 전 창에 카드가 오면 새 run이 떴을 것). `pipeline._approval_timeout`은 `pipeline_running = True` + try/except `escalate(…)` + finally — server를 모르므로 rerun 한 바퀴 더는 안 함(카드는 붙어 있고, 끝이 escalated면 다음 카드가 새로 돌린다) |
| ② 모드 | `pipeline.approval_settings(pol) → (mode, wait_s)`: `RCA_APPROVAL_MODE` → `approval.mode` → 기본 recommend. 모르는 값 ValueError(추측 안 함 → run이 죽어 escalated "파이프라인 실패 (ValueError: …)"). `wait_s`는 `approval.wait_s`, 없으면 옛 `approval_wait_s`. `planner.load_policy`도 `approval` 절을 기본값과 합치고 옛 키를 `approval.wait_s`로 옮긴다(둘 다 있으면 새 키). `_gate_from`: `require_approval`에서 wait면 `_await_approval`, recommend면 첫 것만 `_recommend`(pending_approval kind recommendation + 로그 "추천만 기록") 하고 계속 → auto가 나오면 `_act`, 순회가 끝났는데 추천이 있으면 그 후보로 `_await_approval`(kind waiting, 타이머). `pending_approval` 모양은 `_pending(kind, …)` 하나에서 — waiting만 `expires_at` 추가 |
| ② 서버 | `_approve_action`: `pending.kind == "recommendation"`이면 상태 확인보다 먼저 `invalid_envelope`(field action_id, "A3 진행 중 — A11은 추천만, 승인 대기 아님 (status '…')"). `decide`는 approval_ctx가 없어 어차피 무시하지만 응답을 분명히 |
| ③ 카드 수 | `_report_evidence`에서 attached이고 `pending_approval`이 있으면 `cards_since += 1`, `last_card_at = now`. recommendation에도 같은 칸(진행 중인 A3 뒤로 카드가 얼마나 왔는지) |
| 대본·CI | `run_scenario.py`: `--approve`면 `os.environ["RCA_APPROVAL_MODE"] = "wait"`(HTTP면 경고 한 줄), recommend면 `pending_approval` 추천을 한 단계로 찍고 요약 `approval= 승인 대기 없음 — A11 추천만`. `test.yml` scenario 둘째 step `env: RCA_APPROVAL_MODE: wait`. `.env.example`에 `RCA_APPROVAL_MODE=recommend` |
| 테스트 | conftest가 `RCA_APPROVAL_MODE`를 지우고(기본 recommend) `wait_mode` fixture 제공. 새 테스트: recommend 기본(A3 즉시·pending kind recommendation·타이머/approvals 없음) · recommend인데 auto 없음(A3 max 한도 block) → A11 waiting · policy 파일 mode wait / env가 이김 · `approval_settings` 검증·옛 키 · 모르는 모드 ValueError · 타임아웃 경로 예외 → escalated "파이프라인 실패 (RuntimeError: boom)" + pipeline_running True/False · planner 옛 키 파일 · server: recommend에서 approve_action 거절 메시지 · reject 이어 도는 중(가짜 dry-run 0.3초 sleep) L3 카드 → `rerun` True·`pipeline.run` 추가 0·start_verification 1번·끝 verifying L3 · 대기 중 카드 2장 → `cards_since 2`·`last_card_at` |

### 남은 것
- recommend 모드에서 추천(A11)은 `get_incident`에만 남는다 — approvals.jsonl에는 안 쓴다(사람이 답할 것이 없으니). 감사 기록으로 `recommended` 줄이 필요한지 결정.
- `_approval_timeout` 경로는 이어 도는 동안 온 카드로 한 바퀴 더 돌지 않는다(server의 rerun 루프는 `_guarded`에만). 끝이 verifying/awaiting이면 어차피 안 돌고, escalated면 다음 카드가 새로 돌린다 — 타이머를 server 쪽으로 옮길지는 다음.
- HTTP 모드 `--approve`는 서버가 wait 모드여야 한다. 팀 공용 서버 기본은 recommend(policy.yaml) — 시연에서 승인 대기를 보여주려면 `RCA_APPROVAL_MODE=wait python -m rca.server`.
- kind 꺼짐 → 승인 뒤 재확인 dry-run ok None(경고 통과). 켜고 `RCA_EXECUTE=1 … --approve` 재확인은 그대로 남음.

## 2026-11-23 (일) — 11/25 실환경 통합 테스트 준비 (브랜치 rca/integration-prep)

### 시킨 것
두 가지만, 작게. (1) L1 에서 조치 후보가 단계 때문에 없을 때 escalated 하지 않기. (2) 로그 줄마다 시각.
하지 말 것: level.py 수정 · action_catalog.yaml levels(팀 결정 대기) · 새 라이브러리 · 줄끝 변경 — 지킴.

### 왜
- Metric 예측 카드가 horizon 15분(L1)으로 오는데 memory_leak 조치(A11·A3·A7)는 전부 `levels ≥ 2` 라 예측 카드가 오자마자
  `escalated "단계 1에서 낼 수 있는 조치 후보 없음"` 으로 찍혔다. 원인 불명 L1 과 같은 취급으로 L2(탐지) 카드를 기다리는 게 맞다.
- 통합 테스트 날 "카드 받은 시각 / 보낸 시각" 을 로그에서 뽑아야 하는데 `[rca]` 줄에 시각이 없었다.

### 고친 방법
| # | 방법 |
|---|---|
| ① L1 후보 없음 | `pipeline.run`: `if not plan.candidates` 에서 `inc.level <= WAIT_LEVEL` 이면 escalate 대신 `status diagnosing`, `note "조치 가능 단계 대기 — 단계 1에서 낼 수 있는 조치 없음 (원인 memory_leak)"` 으로 두고 return. `action_plan`(제외 사유)·`cause`·`confidence` 는 그대로 → get_incident 에 보인다. L2 이상은 지금처럼 escalated. 단계가 오르면 server 의 "단계 오르면 다시 돈다" 경로(`inc.level > prev_level → _start_pipeline`)가 그대로 다시 돌린다 — diagnosing 은 NO_RERUN 이 아니고 타이머도 없다 |
| ② 시각 | `rca/logline.py` `say(msg)` → `print(f"{now} [rca] {msg}", flush=True)`, 시각은 `datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")` (서버 PC 로컬 오프셋). `print(f"[rca] …", flush=True)` 39곳(server·pipeline·clients·actuator·adapters) 전부 `say(...)` 로. `"[rca] "` 접두는 그대로라 `tests/test_clients.py` 의 부분 문자열 검사 안 깨짐. `[card]`·`[approve]` 줄은 손대지 않음(아래 새 줄이 같은 정보를 시각과 함께 찍는다) |
| ② 새 줄 | (a) `report_evidence` 수락 직후 `"{INC} 카드 수신 {source} {type} {service} msg_id= level= status= new|attached"` (level 0 보관은 `(보관) … status=kept`), (b) `report_verification` 수락 직후 `"{INC} 검증 카드 수신 outcome= revised= msg_id="`, (c) `metric.start_verification` 호출 직전 `"{INC} start_verification 보냄 action= t0="`, (d) `knowledge.store_evaluation` 직전 `"{INC} store_evaluation 보냄 status= reward="`, (e) `approve_action` 받자마자 `"{INC} approve_action {decision} by {approver}"`, 거절 카드는 `_log` 에서 `"카드 거절 {source} {type} msg_id= error={code} ({field}: {message})"` |
| 테스트 | `test_no_candidate_at_level_1_escalates` → `test_no_candidate_at_level_1_keeps_diagnosing` (diagnosing · cause memory_leak · actions [] · note "조치 가능 단계 대기" · action_plan 전부 excluded · 타이머 없음). `test_no_candidate_at_level_2_escalates` (planner.plan 을 빈 Plan 으로 바꿔 L2 → escalated). server: `test_l1_no_candidate_waits_then_l2_card_reruns_to_verifying` — horizon 15 카드 → L1 diagnosing 대기, horizon 10 카드 → attached·L2·run 다시 → verifying A3, search_cases 2번·start_verification 1번, "카드 수신"·"start_verification 보냄" 줄 확인 |
| 문서 | `docs/서버_운영.md` 7절 "통합 테스트 날 결과 뽑기": peek.py 로 get_incident JSON 저장, tmux capture-pane 로 로그 저장, "카드 수신"·"보냄" grep 한 줄 |

### 결과
- `pytest` 224 passed (새 테스트 2 + 이름 바꾼 1).
- mock 4개 띄우고 `python tests/run_scenario.py --inproc` exit 0 — 로그 줄에 시각이 앞에 붙는다:
```
2026-11-23T17:33:17+09:00 [rca] INC-20261123-001 카드 수신 log prediction ts-order-service msg_id=log-… level=1 status=received new
2026-11-23T17:33:17+09:00 [rca] INC-20261123-001 카드 수신 metric prediction ts-order-service msg_id=met-… level=2 status=diagnosing attached
2026-11-23T17:34:24+09:00 [rca] INC-20261123-001 start_verification 보냄 action=A3 t0=2026-11-23T08:33:27.306Z
2026-11-23T17:34:25+09:00 [rca] INC-20261123-001 검증 카드 수신 outcome=+1 revised=False msg_id=met-ver-…
2026-11-23T17:34:25+09:00 [rca] INC-20261123-001 store_evaluation 보냄 status=resolved reward=0.364
   cause = memory_leak (0.9) OK · actions = ['A3'] OK · status = resolved OK · approval= 승인 대기 없음 — A11 추천만 (recommend 모드)
```
- `python tests/run_scenario.py --inproc --approve` exit 0 — `… [rca] INC-20261123-001 approve_action approve by run_scenario` →
  A11 승인 뒤 dry-run 확인 못 함(kubectl 15초 타임아웃, 이 PC 의 kind 는 꺼져 있음) → 경고 통과 → verifying → resolved. actions = ['A11'] OK.
- 대본의 L1 → L2 전환은 Log 카드 한 바퀴가 도는 중에 Metric 카드가 붙어 단계가 2 가 된 채로 첫 바퀴가 끝나는 경로(escalated "원인 없음" → rerun)
  라 ① 이 바뀐 곳은 거치지 않는다. ① 은 `test_l1_no_candidate_waits_then_l2_card_reruns_to_verifying`(horizon 15 → 10) 로 확인.

### 남은 것
- L1 "조치 가능 단계 대기" 는 타이머 없이 열린 채로 있다(원인 불명 L1 과 같게). L2 카드가 끝내 안 오면 언제 닫을지는 팀 결정.
- `rules/action_catalog.yaml` 의 levels 는 그대로 — A3(levels [2,3])를 L1 에서도 낼지는 팀 결정 대기.
- `[card]`·`[approve]` 줄에도 시각을 붙일지(지금은 새 `[rca]` 줄이 대신한다).

## 2026-11-24 (화) — LLM 자리 (브랜치 rca/llm) — 규칙이 결정, LLM 은 후보 안 선택·설명·보고서

### 시킨 것
RCA 에 LLM 자리를 넣되 **키 없으면 지금과 100% 같은 동작**. 새 라이브러리 없이 httpx 로 messages API 직접 호출.
1. `rca/llm.py`: 환경변수 `RCA_LLM_PROVIDER`(anthropic | openai | none, 기본 none) · `RCA_LLM_API_KEY` · `RCA_LLM_MODEL`(기본 claude-sonnet-5-5 / gpt-4o-mini) · `RCA_LLM_TIMEOUT_S`(15).
   `ask(system, user) → str | None` 위에 `pick_cause`(후보 안에서만, 밖이면 None) · `explain`(cause_reason·action_reason 각 2~3문장) · `report`(markdown 500자 안팎).
   실패·타임아웃·provider none → None + `say("llm 확인 불가 (이유)")` 한 줄, 예외는 밖으로 안 나감. 프롬프트는 `rca/prompts/*.md`.
2. 연결: `pipeline.run` 에서 `cause.infer` 가 "원인 불명"(동점) + 후보 2개 이상일 때만 `pick_cause`, 고른 후보 confidence ≥ `min_to_act` 면 cause 로 (`cause_reason "LLM 선택: …"`, `inc.llm`).
   게이트 뒤 `explain` 은 `asyncio.create_task` 로 뒤에서. 서버 `_finish` 뒤 `report → inc.report` (store_evaluation payload 엔 안 넣음). `get_incident` 에 `llm`·`report`.
3. 테스트 `httpx.MockTransport`, conftest 에 `RCA_LLM_*` 지우기. 4. SPEC "LLM 역할" 절 · DEVLOG · README 환경변수 표 · CLAUDE.md "LLM 호출 없음" 줄.
하지 말 것: cause.py·gate.py·actuator.py·level.py·카탈로그 로직 변경. 줄끝 유지.

### 결과
- pytest **244개 통과** (이 브랜치 기준 222 → +22, 전부 `tests/test_llm.py`). 기존 222개는 손대지 않았다 — provider none 이면 `llm.enabled()` 가 False 라 파이프라인·서버 어디서도 LLM 코드가 호출되지 않는다.
- mock 4개 + `python tests/run_scenario.py --inproc` (provider none, kind 꺼짐 → dry-run 경고 통과) — 11/20 과 같은 recommend 결과, exit 0, 28초:
```
   cause   = memory_leak (0.9)  OK · actions = ['A3']  OK · status = resolved (기대 resolved)  OK
   gate    = A11→require_approval, A3→auto · approval= 승인 대기 없음 — A11 추천만 (recommend 모드)
   store_evaluation = {'accepted': True, 'knowledge_id': 'KN-0032'}  OK
```
  출력에 `llm` 로그 줄 0개 — 키가 없으니 호출 자체가 없다. `get_incident` 응답에 `llm: null`, `report: null` 만 늘었다.
- 테스트가 보는 LLM 경로 (MockTransport, 네트워크 없음):
  | 경우 | 결과 |
  |---|---|
  | 동점 카드(EV-05·EV-14·EV-16·EV-09 → memory_leak 0.8 = deploy_regression 0.8) + 규칙만 | escalated "원인 없음 (원인 불명)", transport 0회 |
  | 같은 카드 + anthropic 이 `{"cause": "memory_leak"}` | cause memory_leak · `cause_reason "LLM 선택: …"` · `llm {provider, model, picked, reason, cause_reason, action_reason}` · verifying(A3). 요청 순서 pick_cause → explain |
  | 후보 밖 `node_issue` 를 골라옴 | 무시 → escalated 그대로, `llm` None, 로그 "후보 밖 'node_issue'" |
  | ReadTimeout | None → escalated 그대로, 로그 "llm 확인 불가 (anthropic 15초 타임아웃)" |
  | trace 확인 불가로 둘 다 0.7 동점 | LLM 이 골라도 min_to_act 아래 → 안 씀, 로그 "쓰지 않음" |
  | 규칙만으로 memory_leak 이 나오는 기본 대본 | pick_cause 안 부름(explain 만) · wait 모드면 승인 대기 시작 때 explain |
  | 검증 +1 → `_finish` | `get_incident.report` 에 markdown, `store_evaluation` 인자에 report·llm 없음 |
  | openai | `Authorization: Bearer`, messages[0] system, `RCA_LLM_MODEL` 우선 |

### 고친 방법
| # | 방법 |
|---|---|
| llm.py | `settings()` 가 환경변수를 `Settings(provider, api_key, model, timeout_s)` 로. `enabled` = provider ∈ {anthropic, openai} and 키 있음. `ask` 는 `httpx.AsyncClient(timeout, transport=_transport)` 로 한 번 POST — anthropic `x-api-key`+`anthropic-version`, `{model, max_tokens, system, messages}` / openai `Bearer`, `{model, max_completion_tokens, messages[system, user]}`. `TimeoutException`·`HTTPStatusError`·그 외 전부 잡아 `say` 한 줄 + None. `_transport` 는 테스트가 `httpx.MockTransport` 로 바꿈 (conftest 가 매 테스트 None 으로) |
| 프롬프트 | `rca/prompts/<기능>.md` 를 `## system` · `## user` 절로 쪼개 `string.Template.safe_substitute` (JSON 의 `{}` 와 안 겹치게 `$이름`). `$glossary` 는 `cause_rules.yaml` 의 `ev_codes`·`causes` 한글 설명을 `rules_glossary()` 로 만든 것 — 두 절 모두에서 치환. 응답 JSON 은 `parse_json` 이 ```json 울타리·앞뒤 말을 걷어낸다 |
| pick_cause | `pipeline._llm_pick(inc, result, es)`: 조건(`cause None` · `reason "원인 불명"` · 후보 ≥ 2 · enabled) 아니면 result 그대로. 후보는 `{cause, confidence, matched: supporting, missing: 규칙 supporting − matched}`, 증거는 `es.items` 의 `{source, ev_code, detail}`. 고른 이름이 후보 밖이면 llm.py 에서 None. confidence < `min_to_act` 면 로그만. 채택하면 `dataclasses.replace(result, cause, confidence, reason="LLM 선택: …")` 로 새 CauseResult — cause.py 는 그대로, 뒤의 `inc.cause = result.cause` 줄이 그대로 받는다 |
| explain | `pipeline._explain_later(inc)`: enabled 이고 루프 안이면 `create_task(_explain)` 을 `pipeline._bg` 에 (GC 방지). `_act`(조치 기록 직후) 와 `_await_approval`(승인 대기 시작) 두 자리. 결과는 `inc.llm = {provider, model, **기존, cause_reason, action_reason}`. 테스트는 `gather(*pipeline._bg)` 로 기다린다 |
| report | `server._finish` 끝에 `if llm.enabled(): rep = await llm.report(inc.view()); if rep: inc.report = rep`. `evaluation_payload` 는 손대지 않음 |
| incident | `Incident.llm: dict | None` · `report: str | None`, `view()` 에 둘 추가. `run()` 시작에서 `inc.llm = None` (다른 상태들과 같이 리셋). `report` 는 닫힐 때만 쓰니 리셋 안 함 |
| 서버 로그 | `python -m rca.server` 시작 줄에 `[rca] LLM: anthropic claude-sonnet-5-5 …` 또는 `[rca] LLM: 없음 (… 규칙만)` 한 줄 |
| 테스트 | `tests/test_llm.py` 22개. `Fake(provider, answers, fail)` 가 요청을 기록하고 user 메시지 끝 문장으로 기능(pick_cause / explain / report)을 알아내 답한다. 동점은 `quiet_agents`(에이전트가 응답은 하되 증거 없음 — silent 감점 없이 카드 증거만, get_series 는 fixture 시계열로 게이트 2 통과) + `tie_card()` |

### 남은 것
- 실제 키로 한 번 돌려 보는 것은 안 했다 (MockTransport 만). 돌릴 때는 `RCA_LLM_PROVIDER=anthropic RCA_LLM_API_KEY=… python -m rca.server` 뒤 대본 → `get_incident.llm`·`report` 확인.
- anthropic 기본 모델은 `claude-sonnet-5-5` (처음 `claude-sonnet-4-5` 로 넣었다가 같은 날 5-5 로 바꿈). 다른 모델은 `RCA_LLM_MODEL` 로.
- 이 브랜치의 `say` 는 llm.py 안의 `print("[rca] …")` — `rca/integration-prep` 의 `logline.say`(시각 접두) 가 합쳐지면 그것으로 바꾼다.
- explain 은 wait 모드에서 승인 대기 시작·실행 두 번 불린다 (뒤에 것이 덮어씀). 비용이 걸리면 한 번으로.
- `report` 는 `get_incident` 에만. Knowledge 가 받을지(봉투 필드 추가)는 팀 합의 뒤.

## 2026-11-24 (화) 저녁 — 실제 키로 돌려 보고 고친 것 2개 (브랜치 rca/llm)

### 실제 키로 처음 돌린 결과 (고치기 전)
mock 4개 + `run_scenario.py --inproc`, anthropic claude-sonnet-5-5. 시나리오는 exit 0 이었지만 LLM 쪽에 문제 둘.
| 호출 | 시간 | 결과 |
|---|---|---|
| explain | 7.9초 | 751자 응답이 `max_tokens 1024` 에 걸려 `}` 전에 잘림 → `parse_json` None → `get_incident.llm` **null** |
| report | 8.5초 | 595자 붙음. 그런데 explain 과 **동시에** 돌아 보고서 본문에 "cause_reason은 null입니다" 라고 씀 |
둘 다 검증 카드 뒤에 같이 시작했다 — InProc 에선 파이프라인 뒤 첫 `await` 가 검증 카드 보내는 자리라 explain 이 그때 비로소 돌았고, 닫히면서 report 도 바로 돌았다.

### 고친 것
| # | 방법 |
|---|---|
| explain 잘림 | `llm.MAX_TOKENS` 상수 하나 → 기능별 dict `{pick_cause 512, explain 2048, report 2048}` (`ask` 를 직접 부르면 `DEFAULT_MAX_TOKENS` 1024). `prompts/explain.md` 에 "cause_reason·action_reason 합쳐 400자 이내" 한 줄 |
| 잘림이 보이게 | `ask` → `_call(system, user, s, max_tokens) → (text, truncated)`. anthropic `stop_reason == max_tokens` / openai `finish_reason == length` 면 `[rca] llm 응답 잘림(max_tokens N) — 길이, 끝 40자`. `_ask_json` 이 parse 실패하면 `(기능) 응답 잘림(max_tokens)으로 JSON 객체가 아님: N자, 끝 '…'` (잘린 게 아니면 "응답이 JSON 객체가 아님: …"). report 는 잘려도 그대로 쓴다 |
| 보고서가 설명 뒤에 | `Incident.llm_task`(view 엔 없음) 에 `_explain_later` 가 만든 task. `server._finish` 가 `llm.report` 전에 `_wait_explain`: `asyncio.wait_for(asyncio.shield(task), REPORT_WAIT_EXPLAIN_S=20)`. 타임아웃이면 `LLM 설명이 20초 안에 안 끝남 — 보고서는 설명 없이` 로그 뒤 진행, shield 라 explain 은 계속 돌아 뒤에 `llm` 에 붙는다. 실패·취소도 보고서는 막지 않는다 |
| 테스트 (+9, 253) | `Fake` 에 `delay={기능: 초}`(핸들러 async) · `truncated`. explain 3초 Fake → report 요청이 3초 뒤에 오고 **입력에 cause_reason 이 담김** · `REPORT_WAIT_EXPLAIN_S=0.2` 로 explain 1초 → 보고서 먼저(입력 `"llm": null`), 로그 "안 끝남", explain 은 뒤에 붙음 · 잘린 JSON(anthropic·openai) → None + "잘림" 로그 · 기능별 max_tokens 512/2048/2048 · `_wait_explain` 이 task 없음·끝남이면 즉시 |

### 고친 뒤 실제 키로 다시 (같은 대본)
| 실행 | explain | report | 비고 |
|---|---|---|---|
| 1 (기본 TIMEOUT 15초) | 8.2초, 453자, 잘림 없음 → `llm.cause_reason·action_reason` 채워짐 | **15초 타임아웃** → report null | report 가 explain 뒤에 돌긴 했지만 2048 토큰을 받자 응답이 길어져 15초를 넘김 |
| 2·3 (`RCA_LLM_TIMEOUT_S=45`) | 7.9초, 453자 | 12.5초 / ~13초, 1432자 / 1486자 | 보고서 "원인과 증거" 절에 `cause_reason(llm): …` 이 들어옴 — 설명 뒤에 쓴 게 확인됨 |
`get_incident.llm` 예: cause_reason "mem_mib 412→810MiB의 20분 우상향(EV-05)에 OOMKilled(EV-06), 전조 패턴(EV-16), SLO 위반 예측 0.78(EV-17)이 겹쳐 memory_leak(신뢰도 0.9)로 판정했다. …", action_reason "rollback(A11, 0.5319)은 점수가 가장 높지만 schema_changed를 알 수 없어 require_approval … A3 … auto …".

### 마무리 2개 (같은 날)
- report 가 1400자 안팎·12~15초로 길어져 기본 타임아웃 15초에 걸리던 것 →
  `prompts/report.md` 에 "**전체 700자 이내.** 절마다 1~3줄, 타임라인은 한 줄에 하나" (제목·규칙 줄에도). report max_tokens 2048 은 잘림 방지용으로 그대로.
  `DEFAULT_TIMEOUT_S` 15 → **30** (`.env.example`·README·SPEC 10절·CLAUDE.md·테스트 3곳의 15 도 30 으로). 테스트 +1 (254).
- 실제 키로 다시 (mock 4개, `RCA_LLM_TIMEOUT_S` 지워 기본 30초): exit 0, explain 3.7초 451자 → `llm.cause_reason·action_reason` 채워짐, report **8.4초 806자** (전보다 절반, 잘림 없음).
  보고서 "원인과 증거" 에 explain 과 같은 EV 코드가 들어옴 — 설명 뒤에 쓴 것.

### 남은 것
- report 806자는 프롬프트의 700자 상한을 조금 넘는다 — 모델이 상한을 대략만 지킨다. 더 줄여야 하면 "600자" 로 적거나 절을 5개로.
- explain 은 wait 모드에서 두 번 불린다(승인 대기 시작·실행) — `llm_task` 는 뒤의 것으로 덮인다. 보고서는 뒤의 것을 기다리니 문제 없음.

## 2026-11-26 (목) — 11/25 실환경 통합 테스트에서 나온 문제 수정 (브랜치 rca/fix-integ-1125)

### 시킨 것
11/25 실환경 통합 테스트 결과를 보고 다섯 가지. 커밋은 팀장이 직접.
1. 원인이 안 나온 장애 재진단(`rediagnose_s`) + 상한(`diagnosing_close_s` → `expired`)
2. 장애 쪼개짐 — `escalated_close_s` 를 "마지막 카드 기준"으로 + `previous_incident_id`(`relink_s`)
3. 예측만으로 신뢰도 0.7 에서 멈춤 — `confidence.strong_prediction` (EV-17 확률 ≥ 0.7 이면 0.2)
4. route 지연을 resource_shortage 0.9 로 오판 — required `[EV-01, EV-04]`
5. 로그 — 시각 UTC ms Z, `say()` 가 파일(`RCA_LOG_FILE`, 기본 `data/rca.log`)에도. `서버_운영.md` 는 그 파일 기준으로
하지 말 것: level.py · gate.py 판정 로직 · action_catalog · 줄끝 · 새 라이브러리 — 지킴. 지연 장애용 새 원인은 넣지 않음(정답 라벨 팀 결정 대기).

### 왜 — 11/25 통합 결과 요약
장애 3개(order·auth·route)에 RCA 장애 **10건**, 원인 맞힌 것 **0**, 조치 **0**. RCA 로그에 예외·거절 카드는 0건 — 배관은 됐고 판단 규칙과 장애 수명 관리가 문제였다.

| 현상 | 원인 (코드) |
|---|---|
| order INC-001: 첫 진단(Log 무응답)에서 원인 불명 → 끝까지 `diagnosing` | pipeline.run 은 새 장애·단계 상승 때만 돌았다. Log 가 뒤에 살아나도 다시 안 봄 |
| route INC-007: `escalated` 뒤 타임아웃 로그(EV-10)가 왔지만 다시 진단 안 함 | 같은 이유. 단계가 안 오른 카드는 붙기만 |
| auth 4건 · route 5건으로 쪼개짐, INC-008~010 은 "EV-12 없음"으로 되돌아감 | `escalated` 가 고정 600초 뒤 닫히고 다음 카드가 새 장애를 열어 앞 장애의 증거를 잃음 |
| mem 예측 카드(Metric #38 뒤 EV-05 + EV-17 한 장)가 0.6 + 0.1 = 0.7 < min_to_act 0.8 | OOM 전에 올 수 있는 보강 증거가 EV-17 뿐인데 0.1 로만 셌다 |
| route 지연(p99 급증 + 구간 지연)이 resource_shortage 0.9 | required 가 `[EV-01, EV-12]` 라 지연 장애만으로 자원 부족이 됐다 |
| 로그를 못 뽑음 | tmux 화면 기록 2000줄이 httpx·uvicorn 줄에 밀려 `[rca]` 줄이 잘렸다. 시각도 로컬 오프셋이라 다른 에이전트 로그와 바로 안 맞았다 |

### 고친 방법
| # | 방법 |
|---|---|
| ① 재진단 | `server._guarded` 가 끝날 때(finally) `_schedule_rediagnose`: 열려 있고 `cause None` 이고 status ∈ {diagnosing, escalated} 면 `policy rediagnose_s`(120) 뒤 `_start_pipeline` 을 부르는 `inc.rediagnose_timer`(반복 — 원인이 나오거나 닫히면 끝). 카드가 붙었는데 단계가 안 올랐어도 같은 조건이고 `last_run_at`(run 시작 시각) 에서 `CARD_REDIAGNOSE_GAP_S`(60) 지났으면 바로 다시. `pipeline.run` 은 시작할 때 예약된 재진단을 취소(겹침은 기존 `pipeline_running`·rerun 으로 막힘). 재진단으로 원인이 나오면 정상 흐름(계획·게이트·실행) |
| ① 상한 | `pipeline.run` 이 diagnosing 으로 끝나는 두 분기(원인 불명·조치 단계 대기)에서 `_start_diagnosing_timer`: `opened_at + diagnosing_close_s`(1800) 에 아직 `diagnosing` 이면 `close("expired", "예측 뒤 추가 증거 없음 (1800초)")`. 한 번만 걸고(재진단이 만료를 미루지 않게) 파이프라인이 도는 중이면 끝나길 기다려 다시 본다. 조치 단계나 escalated 로 갔으면 아무것도 안 함. SPEC 3절 status 에 `expired` |
| ② 마지막 카드 기준 | `Incident.last_card_at`(attach 마다 갱신, 처음은 opened_at). `escalate()` 는 `now − last_card_at` 만큼 뺀 뒤 닫는 타이머를 건다 → 재진단이 다시 escalated 로 끝나도 기한이 안 밀린다(마지막 카드 + 600). 카드만 붙으면(파이프라인 안 돎) server 가 `pipeline.touch_escalated` 로 지금부터 600 으로 다시. 로그 `escalated 닫음 (마지막 카드 뒤 600초 경과)` |
| ② 직전 장애 | `IncidentStore.attach_or_open(…, relink_s)`: 새로 열 때 같은 서비스에서 가장 최근에 닫힌 장애(`last_closed_for`)가 `relink_s`(600) 안이면 `previous_incident_id`. `get_incident` 에 노출, "카드 수신 … new previous=INC-…" 로그. 증거는 이어받지 않음 |
| ③ | `cause_rules.yaml confidence.strong_prediction: {code: EV-17, min_probability: 0.7, weight: 0.2}`. `cause._support_weight`: 그 코드는 `es.by_code` 항목들의 `data.value` 중 숫자 최대값이 min_probability 이상이면 weight, 아니면(값 없음·문자열·낮음) per_supporting. 여러 장이라도 한 번만 센다 |
| ④ | `resource_shortage: required [EV-01, EV-04], supporting [EV-12, EV-03]` (설계서 원문 값은 주석에). `_extra_reject` 의 callee 조건은 그대로(EV-12 가 있을 때만 본다) |
| ⑤ | `logline.stamp()` → UTC `%Y-%m-%dT%H:%M:%S.mmmZ`. `say()` 는 stdout 뒤에 `RCA_LOG_FILE`(없으면 `data/rca.log`)에 append, 디렉터리 없으면 만들고, 실패는 무시. conftest 가 `RCA_LOG_FILE=tmp_path/rca.log`. `서버_운영.md` 4절 `tail -f data/rca.log`, 7절은 그 파일 grep 기준(재진단·expired·escalated 닫음 줄 추가) |
| policy.yaml | `rediagnose_s: 120` · `diagnosing_close_s: 1800` · `relink_s: 600`, `escalated_close_s` 주석을 마지막 카드 기준으로 |
| 테스트 | cause: EV-17 0.81 → 0.8 / 0.5 → 0.7 "신뢰도 부족" / 값 없음·문자열 → 0.7 / 경계 0.7 / 두 장 중 최대 · EV-01+EV-12 만 → 원인 없음("필수 EV-04 없음") · EV-01+EV-04+EV-12+EV-03 → 0.8. incidents: last_card_at · previous_incident_id(600 안 ○ / 601 ✕ / relink_s None ✕). logline: stdout=파일 · 스탬프 형식 · 기본 경로 · 쓰기 실패 무시. pipeline: 마지막 카드 기준 기한 · touch_escalated 재장전 · diagnosing 만료 expired · 조치 단계로 갔으면 만료 안 함(pipeline_running 대기) · run 이 재진단 예약 취소 + last_run_at. server: EV-17(0.81) L1 → A3 verifying · 0.65 → diagnosing 0.7 → 60초 안 카드는 붙기만 → 61초 뒤 카드(0.85)로 재진단 → A3 · 타이머 재진단(Log 가 두 번째부터 EV-06) → A3 · L2 escalated 가 0.1초마다 재진단해도 0.35초에 닫힘 · escalated 에 카드 → 기한 연장 → 닫힌 뒤 새 INC 에 previous · diagnosing expired → 다음 카드 새 INC + previous. 기존 1개(`test_approval_timeout_path_…`)는 마지막 카드가 NOW(과거)라 바로 닫히는 게 맞아 `last_card_at` 을 지금으로 두는 한 줄 추가 |

### 결과
- `pytest` **244 passed** (225 → +19, 두 번 돌려 타이밍 흔들림 없음).
- mock 4개 + `python tests/run_scenario.py --inproc` exit 0 — ③ 으로 memory_leak 신뢰도 0.9 → **0.95**(EV-17 0.78 ≥ 0.7 → 0.2, cap). A11 추천 + A3 즉시, resolved, store_evaluation KN-0032. 로그 시각이 Z 로 바뀌었고 `RCA_LOG_FILE` 에 같은 줄이 쌓였다:
```
2026-11-26T06:40:27.945Z [rca] INC-20261126-001 카드 수신 log prediction ts-order-service msg_id=log-… level=1 status=received new
2026-11-26T06:40:28.675Z [rca] INC-20261126-001 카드 수신 metric prediction ts-order-service msg_id=met-… level=2 status=diagnosing attached
2026-11-26T06:40:47.655Z [rca] INC-20261126-001 진단: cause=memory_leak confidence=0.95 reason=None silent=[] uncoded=0
2026-11-26T06:40:48.812Z [rca] INC-20261126-001 start_verification 보냄 action=A3 t0=2026-11-26T06:40:37.941Z
2026-11-26T06:40:50.465Z [rca] INC-20261126-001 store_evaluation 보냄 status=resolved reward=0.364
   cause = memory_leak (0.95) OK · actions = ['A3'] OK · status = resolved OK · approval= 승인 대기 없음 — A11 추천만 (recommend 모드)
```
- `python tests/run_scenario.py --inproc --approve` exit 0 — A11 승인 대기 → approve → 승인 뒤 dry-run 확인 못 함(이 PC 의 kind 꺼짐, 경고 통과) → verifying A11 → resolved. actions = ['A11'] OK.
- 대본의 중간 `escalated: 원인 없음 (신뢰도 부족)` 은 11/23 과 같은 경로(Log 카드 한 바퀴 중 Metric 카드가 붙어 L2 가 된 채 끝남 → rerun) — ①의 타이머와 무관하게 바로 다시 돈다.

### 남은 것
- 재진단 간격 60초(카드)·120초(타이머)·만료 1800초는 제안값 — 다음 실환경 통합에서 Log·Trace 가 증거를 내놓는 데 걸리는 시간을 보고 조정.
- 쪼개진 장애는 `previous_incident_id` 로 잇기만 한다. 앞 장애의 증거를 새 장애에 이어받을지(INC-008~010 처럼 "EV-12 없음"으로 돌아가는 것)는 팀 결정.
- 지연 장애(EV-01 + EV-12, CPU 포화 없음)는 이제 "원인 없음" 이다 — 정답 라벨이 정해지면 그 원인을 cause_rules 에 추가.
- EV-17 의 `data.value` 가 예측 확률이라는 전제 — Metric #38 카드의 실제 모양으로 확인 필요 (없거나 숫자가 아니면 0.1 로 세니 안전하긴 함).
- `[card]`·`[approve]` 줄은 여전히 stdout 만 (같은 정보가 `[rca]` 줄로 파일에 간다).

## 2026-11-29 (일) — 11/26 통합 재테스트에서 나온 문제 수정 (브랜치 rca/fix-integ-1126, main 최신 위)

### 시킨 것
11/26 재테스트 결과(route INC-004·INC-005)를 보고 네 가지. push 는 하지 않음.
1. downstream_dependency 가 0.8(min_to_act) 에 닿을 수 없는 문제 — supporting 에 EV-01, EV-13 은 RCA 가 EV-12 를 모아 만든다
2. 원인은 나왔는데 실행할 조치가 구현돼 있지 않으면 단계와 상관없이 escalated (L1 "조치 가능 단계 대기" 30분 금지)
3. Trace 가 한 번 늦으면 직전 EV-12 까지 사라지는 문제 — 도구별 마지막 성공 응답 재사용(`evidence_reuse_s`)
4. 이어서 열린 장애가 앞 장애의 카드 증거를 잃는 문제 — `previous_incident_id` 장애의 카드(받은 시각이 `evidence_reuse_s` 안)도 진단에
하지 말 것: level.py · gate.py · action_catalog · min_to_act 값 · 줄끝 · 새 라이브러리 — 지킴.

### 왜 — 11/26 재테스트 결과 요약
11/26 수정(재진단·마지막 카드 기준 닫기·EV-17 가중·EV-04 필수)은 동작했지만 route 장애는 여전히 조치까지 못 갔다.

| 현상 | 원인 (코드) |
|---|---|
| route INC-004: 진단 17번 중 10번 downstream_dependency **0.7**(min_to_act 0.8 미달), 7번 None | required [EV-12, EV-10](0.6) 에 supporting 이 EV-13 뿐인데 **EV-13 을 보내는 에이전트가 없다**(Trace 는 EV-12 만). Knowledge 사례(EV-15)를 받아도 0.7 이 최대 — 규칙상 0.8 에 닿을 수 없었다 |
| 그 사이 trace.get_evidence 가 10초를 넘겨 "확인 불가" 3번 → 그 바퀴는 원인 None | `evidence.collect` 가 재진단마다 도구를 전부 새로 부르고 이전 응답을 버린다. 이번 호출이 실패하면 직전에 받은 EV-12 도 없어지고 silent 감점(−0.1)까지 |
| 이어 열린 INC-005 는 "필수 EV-12 없음" | INC-005 는 `previous_incident_id` 만 기록하고 앞 장애의 카드는 보지 않았다 (11/26 "증거는 이어받지 않는다") |
| (설계 확인) downstream_dependency 가 0.8 이 됐더라도 main_actions A15·A17·A16 은 카탈로그에 실행 정의가 없다 | planner 가 `implemented_first에 없음` 으로 셋 다 제외 → 후보 0 → L1 이면 "조치 가능 단계 대기" 로 30분을 기다렸을 것 — 단계가 올라도 조치가 없으니 의미 없는 대기 |

### 고친 방법
| # | 방법 |
|---|---|
| ① 규칙 | `cause_rules.yaml downstream_dependency.supporting: [EV-13, EV-01]`, `ev_codes.EV-13.from: [trace, rca]`. EV-12 두 장(두 caller) + EV-10 + EV-01 → 0.6 + 0.1 + 0.1 = **0.8**, EV-12 한 장이면 0.7 |
| ① EV-13 합성 | `evidence.derive_ev13(es)` — 수집이 끝난 뒤(카드 + trace.get_evidence 응답 모두 본 다음) EV-12 들의 `data.caller/callee` 를 callee 로 모아, 서로 다른 caller 가 `EV13_MIN_CALLERS`(2) 이상이면 `es.add("rca", f"rca-ev13-{callee}", "EV-13", "<callee> 로 향하는 N개 호출자(a, b)에서 구간 지연 — 전파", {callee, callers, derived_from: EV-12})`. caller/callee 가 문자열이 아니면 안 세고, 같은 caller 반복은 하나. 로그 `EV-13 생성: …`. store_evaluation `evidence_refs` 에 `{source: rca, evidence_id: rca-ev13-…}` 로 들어간다 (Knowledge 는 evidence_refs 를 그대로 저장하므로 문제 없음) |
| ② 제외 종류 | `planner.plan` 의 excluded 항목에 `kind`: `EXCLUDED_UNIMPLEMENTED`("unimplemented" — implemented_first 밖·actions 상세 없음) / `EXCLUDED_LEVEL`("level" — levels 에 현재 단계 없음). `Plan.excluded_ids(kind)`. downstream_dependency 는 L1~L4 모두 A15·A17·A16 이 unimplemented |
| ② 파이프라인 | `pipeline.run`: 후보 0 이고 제외가 **전부** unimplemented 면 단계와 상관없이 `escalate(note="원인 downstream_dependency — 자동 조치 없음(미구현 A15, A17, A16), 사람 확인 필요")`. level 제외가 하나라도 있으면(또는 kind 가 없는 옛 Plan) 기존 동작(L1 diagnosing 대기 · L2+ "단계 N … 후보 없음"). cause·confidence·action_plan(kind 포함) 은 남는다. cause 가 있으니 server 의 재진단 대상은 아니고 escalated_close_s(마지막 카드 기준) 뒤 닫힌다 |
| ③ 캐시 | `Incident.evidence_cache[(agent, tool)] = {at, response(원본 dict)}` (repr·view 제외). `evidence._ask`: 성공하면 캐시 갱신, None 이면 캐시가 `reuse_s` 안이면 그 응답을 parse 해 쓰고 로그 `trace.get_evidence 확인 불가 — 직전 응답(130초 전) 사용`, **silent 로 안 센다**. 캐시 없음·오래됨·정책 null 이면 지금처럼 silent. 실패한 호출은 캐시를 안 바꾼다. `collect(incident, now, reuse_s=None)` — None 이면 `policy.yaml evidence_reuse_s`(pipeline 은 pol 에서 넘긴다) |
| ④ 앞 장애 카드 | `Incident.card_received[msg_id] = 받은 시각`(attach 마다, 보관됐던 L0 카드는 보관 시각) · `Incident.previous`(객체 참조, `attach_or_open` 이 previous_incident_id 와 함께 건다 — store 를 넘기지 않아 순환 import 없음). `evidence._previous_cards`: `incident.previous.cards` 중 `card_received` 가 now 에서 `reuse_s` 안인 것의 evidence 를 현재 카드 다음에 넣는다 (같은 id 는 `_seen`). 받은 시각을 모르는 카드는 안 넣는다. 로그 `직전 장애 INC-… 카드 N장의 증거를 함께 본다 (600초 안)` |
| policy.yaml | `evidence_reuse_s: 600` (③·④ 공용. null 이면 둘 다 안 함) |
| 테스트 (+16, 260) | cause: downstream EV-12+EV-10 → 0.6 / +EV-01 → 0.7 / +EV-13 → 0.8, 기존 동점 테스트는 EV-01 이 보강이 돼 사례를 빼고 0.8=0.8 동점으로. evidence: 두 caller → EV-13 하나(id·detail·data) / 한 caller·같은 caller 두 번·다른 callee → 없음 / caller 없는 EV-12 무시 / 카드 EV-12 + 도구 EV-12 합산 · 캐시: 130초 뒤 실패 → 직전 응답·silent 아님·캐시 at 유지 / 601초 → silent / 캐시 없음 → silent / 정책 null → 안 씀 / reuse_s 생략 → 정책 600 · 앞 장애: 700초 전 카드 ✕ 300초 전 카드 ○ → EV-12 1개, 950초 뒤엔 0 / previous 없음·정책 null → 없음. planner: kind(downstream 셋 unimplemented · memory_leak L1 A11·A7 level · resource_shortage L4 혼합). pipeline: route 카드 4장(EV-01·EV-10·EV-12×2) L1/L2 → EV-13 → downstream 0.8 → escalated "자동 조치 없음(미구현 A15, A17, A16)" + diagnosing 타이머 없음 / level 제외 섞이면 기존 동작 / 재진단에서 Trace 가 한 번 None 이어도 캐시로 원인·silent=[] 유지. incidents: card_received·previous 참조·view 에 안 보임 |

### 결과
- `pytest` **260 passed** (244 → +16, 줄끝 CRLF 로 맞춘 뒤 다시 돌려 같음).
- mock 4개 + `python tests/run_scenario.py --inproc` exit 0 — memory_leak 0.95, A11 추천 + A3 즉시, resolved, store_evaluation KN-0032 (11/26 과 같은 경로. mock Trace 는 EV-12 한 장(order→payment)이라 EV-13 은 안 생긴다).
- `python tests/run_scenario.py --inproc --approve` exit 0 — A11 승인 대기 → approve → 승인 뒤 dry-run 확인 못 함(kind 꺼짐, 경고 통과) → verifying A11 → resolved, actions = ['A11'].
- 11/26 route 장애를 이 코드로 다시 돌리면 기대 흐름: EV-12(gateway→route, basic→route) + EV-10 + EV-01 → EV-13 합성 → downstream_dependency **0.8** → A15·A17·A16 미구현 → `escalated` "원인 downstream_dependency — 자동 조치 없음(미구현 A15, A17, A16), 사람 확인 필요" (원인·신뢰도는 get_incident 에 남음). Trace 가 한 바퀴 늦어도 직전 응답으로 유지, 닫힌 뒤 relink_s 안에 다시 열리면 앞 카드의 EV-12 를 이어받는다.

### 남은 것
- downstream_dependency 의 조치(A15 하위 서비스 스케일 아웃·A17 서킷 브레이커·A16 타임아웃 조정)는 카탈로그에 실행 정의가 없다 — 어떤 것을 1차 구현에 넣을지 팀 결정. 그때까지는 원인 + "사람 확인 필요" 까지.
- EV-13 합성 조건 "같은 callee 로 2개 이상 caller" 는 11/26 route 장애 모양(gateway·basic → route)에서 온 값(`evidence.EV13_MIN_CALLERS`). 호출자가 하나뿐인 서비스(leaf 에 가까운)는 EV-13 이 안 나와 0.7 에 머문다 — 실환경 Trace 응답 모양을 더 보고 조정.
- `evidence_reuse_s` 600 은 relink_s 와 같은 값으로 둔 제안값. 실제 Trace 응답 지연 분포를 보고 조정.
- 앞 장애 카드는 바로 직전 장애(`previous`) 한 단계만 본다 (앞앞 장애는 안 봄).

## 2026-11-29 (일) — rca/llm 을 fix-integ-1126 위로 rebase + 사람에게 넘기는 escalated 에 설명·보고서 (브랜치 rca/llm)

### 시킨 것
1. `rca/llm` 5커밋을 `origin/rca/fix-integ-1126` 위로 rebase. rca/llm 은 #31(logline.say) 이전 main 에서 갈라져 #31·#37·#40·#44 와
   `pipeline.py`·`server.py`·`incidents.py`·`conftest.py`·문서에서 충돌. 기준: 기반 동작은 전부 유지(logline.say·재진단 타이머·last_card_at·previous·expired·
   strong_prediction·A3 L1·evidence_cache·EV-13·미구현 escalate·planner kind), rca/llm 이 추가한 것만 얹는다. 남은 `print("[rca] …")` 와 llm.py 자체 `say()` 는 `rca.logline.say` 로.
2. 원인이 정해진 채 escalated 되는 장애(예: "원인 downstream_dependency — 자동 조치 없음(미구현 …), 사람 확인 필요", auto 후보 없음)에도 `_explain_later`,
   그 장애가 `escalated_close_s` 타이머로 닫힐 때 `llm.report` → `inc.report`. cause None escalated·expired 는 호출 0회. `prompts/report.md` 에 조치 없는 장애 줄.
3. push 는 하지 않는다 (rebase 라 force push 가 필요 — 확인 뒤 직접).

### rebase 충돌 정리
| 파일 | 충돌 | 정리 |
|---|---|---|
| `pipeline.py` | `escalate` 시그니처(기반 `now=` 추가) 앞에 LLM 함수 블록이 끼어듦 · `evidence.collect(... reuse_s=)` vs `_llm_pick(...)` | 기반 `escalate(inc, note, pol, now)` 그대로 두고 그 위에 `_llm_pick`·`_explain_later`·`_explain` · `es = await evidence.collect(inc, now=now, reuse_s=pol.get("evidence_reuse_s")); result = await _llm_pick(inc, cause.infer(es, inc), es)` |
| `server.py` | `_finish` 끝 로그 줄(`say` vs `print`) + LLM 보고서 블록 · `__main__` 시작 로그 | 기반 `say` 줄 + 보고서 블록(`say` 로) · `say("MCP 서버 …")` + `say("LLM: …")` |
| `CLAUDE.md` | pipeline 타이머 줄 vs llm.py 줄 (두 번 — 두 번째는 TIMEOUT 15→30 커밋) | 둘 다 |
| `DEVLOG.md` | 11/24 LLM 절이 11/23 절 중간에 끼어듦 (두 번 — "11/24 저녁" 절도) | 기반 전체를 두고 11/24 두 절을 11/23 과 11/26 사이에 날짜 순으로 |
| `incidents.py`·`conftest.py`·`SPEC.md`·`README.md`·`.env.example`·`llm.py` | 자동 병합 | — |
`print(f"[rca] …", flush=True)` 는 pipeline 3곳·server 3곳(보고서·시작 로그·`_wait_explain` 타임아웃) → `say`. `llm.py` 의 자체 `say()` 삭제, `from rca.logline import say`.
rebase 뒤 커밋 5개(e8983b4 → 68fde31) 각각 pytest 통과 (282 → 291 → 292). `[rca] ` 접두는 `logline.say` 가 붙이므로 테스트의 부분 문자열 검사는 그대로.

### 추가한 것 (사람에게 넘기는 장애에 설명·보고서)
| # | 방법 |
|---|---|
| explain | `pipeline._escalate_to_human(inc, note, pol, now)` = `escalate` + `_explain_later`. `run()` 의 미구현만 남음·L2+ 단계 후보 없음, `_gate_from` 끝의 auto 후보 없음·남은 후보 없음 세 자리가 이것을 쓴다. cause None 인 `escalate("원인 없음 …")`·`expired`·server 의 "파이프라인 실패" 는 그대로 `escalate` — explain 없음 |
| report | `_wait_explain`·`REPORT_WAIT_EXPLAIN_S` 를 server → **pipeline** 으로 옮기고 `pipeline.write_report(inc)` (키 없으면 즉시 return · `_wait_explain` · `llm.report` → `inc.report`). `server._finish` 는 `await pipeline.write_report(inc)` 한 줄. `_escalated_close` 가 닫은 뒤 `inc.cause is not None` 이면 `await write_report(inc)` — 타이머 task 안에서 돈다 (서버 코드를 pipeline 이 부를 수 없어 옮긴 것) |
| 덮기 | `_explain_later` 가 아직 도는 `inc.llm_task` 를 취소하고 새 task 로. `run()` 시작에서도 취소 — 재진단으로 `inc.llm` 이 리셋된 뒤 옛 설명이 늦게 붙지 않게. `_wait_explain` 은 취소된 task 면 그냥 넘어간다 |
| 프롬프트 | `report.md` 규칙에 "조치가 없는 장애(actions 가 비어 있음)는 '조치와 게이트 판정' 절에 조치가 나가지 않은 이유(note · action_plan 의 제외 사유)를 쓰고, '다음에 할 것'에 사람이 확인할 것을 쓴다" |
| 테스트 (+4, 296) | `route_incident(2)`(downstream_dependency 0.8, 전부 미구현) + MockTransport → escalated → `features() == ["explain"]`, `llm.cause_reason` 붙음, `escalated_close_s` 0.3 뒤 닫히며 `report` 붙음 — 보고서 입력에 `"status": "escalated"`·`"actions": []`·설명·`closed_at` · cause None escalated(L2) + expired(L1) → `fake.requests == []`, 로그에 llm 없음 · `_explain_later` 두 번 → 앞 task cancelled · 재진단 `run` 이 앞 explain 취소 후 새 explain. 기존 테스트 2곳 `server.REPORT_WAIT_EXPLAIN_S`·`server._wait_explain` → `pipeline.` |

### 결과
- `pytest` **296 passed** (기반 260 + LLM 32 + 새 4). 줄끝: 작업 트리 CRLF(core.autocrlf), 인덱스 LF (`git ls-files --eol` i/lf) — 바뀐 파일 전부.
- mock 4개 + `python tests/run_scenario.py --inproc` (provider none): exit 0 — memory_leak 0.95 · A11 추천 + A3 auto · resolved · store_evaluation KN-0032. 로그에 `llm` 줄 0개.
- push 안 함. `rca/llm-before-rebase` 에 rebase 전 브랜치를 남겨 두었다 (확인 뒤 지우면 됨).
- (저녁) 실제 키로 run_scenario·downstream_dependency escalated 를 돌려 보니 explain 이 executed null 인 A3 를 "실행됐습니다", recommend 모드의 A11 추천을 "승인 대기" 라고 썼다 → `explain.md`·`report.md` 에 "칸 읽는 법"(executed null = dry-run 까지 · dry_run.ok · pending_approval.kind recommendation = 추천만 · gate result 4종 · (가정값) · status 5종) 추가, 코드 변경 없음, 테스트 +1(297). 다시 돌리니 action_reason "추천만 기록한 뒤 다음 후보로 … 실제 적용은 안 됐다", 보고서 "A11: require_approval … 추천만 기록" 로 바뀜 (explain 8.4초·report 13.4초, 보고서 835자 — 700자 상한은 여전히 넘는다).

### 남은 것
- 검증 응답 없음(`_verification_timeout`)으로 escalated 닫히는 경우는 보고서를 안 쓴다 — 조치가 나간 뒤 Metric 이 침묵한 경우라 쓸 가치는 있는데 이번 범위 밖. 필요하면 `inc.close(...)` 뒤 `write_report`.
- `_gate_from` 의 "남은 후보 없음"(승인 거절·시간 초과 뒤)은 승인 대기 때 explain 을 한 번 불렀고 escalated 에서 또 부른다 — 장애 모양이 바뀌어 설명도 바뀌는 게 맞지만 호출 2회. 비용이 걸리면 이 자리만 뺀다.
- 실제 키로 downstream_dependency escalated 장애의 보고서를 한 번 받아 보고 "조치와 게이트 판정" 절이 note·제외 사유를 제대로 쓰는지 확인.

## 2026-11-29 (일, 저녁) — PR #45 리뷰 반영 (브랜치 rca/llm)

### 왜 — 팀장 리뷰 3가지
1. pick_cause 로 고른 원인이 min_to_act 이상이면 게이트를 거쳐 auto 실행까지 간다 — "규칙이 결정하고 LLM 은 보조"와 다르다.
2. 원인 불명이면 rediagnose_s(120초)마다 run 이 돌고, 동점이 이어지면 매번 pick_cause 를 불러 최대 30초씩 파이프라인 안에서 기다린다.
3. worker01 은 공용 계정이라 600 권한 파일로도 키를 못 지키고, incident view(로그 줄 포함)가 외부 API 로 나간다.

### 고친 방법
- (1) `pipeline._gate_from`: 원인을 LLM 이 골랐으면(`_llm_picked` — incident.llm.picked) auto 후보도 `_act` 로 가지 않고 `_await_approval(held_auto=True)`. pending_approval reason 앞에 `LLM_PICK_HOLD`, gate_decisions 는 auto 그대로. 승인하면 그 auto 판정에 approved_by 가 붙고 실행.
- (2) `pipeline._llm_pick`: (후보 cause·confidence, 증거 source·ev_code 집합)을 키로 `incident.llm_pick_cache` 에 답을 두고, 같으면 호출 없이 재사용(`llm.reused`). 실패는 캐시하지 않는다.
- (3) 코드 변경 없음. 다음 통합 테스트에서는 서버 LLM 을 끈다(기본 none). 설명·보고서는 테스트 뒤 저장된 incident JSON 으로 노트북에서 만든다. 서버에서 켤지는 팀 결정.

### 결과
- pytest 304 (297 → +7). LLM 고른 원인: recommend 모드 A3 에서 대기 → approve 면 verifying, reject 면 escalated / wait 모드 A11 대기 → reject → A3 도 대기. 재사용: 같은 입력 2회 run 에 호출 1회, 0.7 동점 3회 run 에 1회, 증거가 바뀌면 2회, 타임아웃은 매번.

### 남은 것
- LLM 이 계속 실패하는 동안에는 재진단마다 타임아웃(30초)을 기다린다 — 실패를 일정 시간 기억해 건너뛰는 것은 하지 않았다.
## 2026-11-29 (일, 저녁) — network_delay 원인 추가 · EV-12 자기 구간/하위 구간 구분 (브랜치 rca/network-delay, main 최신 위)

### 왜 — #44 리뷰 · #46
- 팀장 리뷰(#44): 11/26 route 장애의 Trace EV-12 는 callee 가 ts-route-service, 즉 장애 서비스 자신이다. "route 의 하위 의존성이 느리다"가 아니라 "route 로 들어오는 길이 느리다"는 증거라, downstream_dependency 0.8 로 맞혔다고 세기 어렵다.
- #46(Log): 그때 EV-10(타임아웃 로그)은 앱 로그가 아니라 OTel 자바 에이전트의 span 전송 실패 로그였다 → Log 에서 거른다. 그러면 route 모양에 EV-10 이 없어 downstream_dependency 는 후보도 못 된다.
- 합의: route delay(route 에 건 NetworkChaos delay)의 정답 원인은 **network_delay**. 다음 재테스트 평가 기준.

### 고친 방법
- `cause.py`: `ev12_segments()` — EV-12 를 자기 구간(callee = 장애 서비스)과 하위 구간(다른 서비스 · callee 없음)으로. 규칙의 `ev12_segment` 가 있는 원인은 그 구간의 EV-12·EV-13 만 센다(`_segment_codes`). resource_shortage 의 기존 "하위 구간이면 제외" 도 같은 함수를 쓴다.
- `cause_rules.yaml`: `network_delay`(ev12_segment self · 필수 [EV-12] · 보강 [EV-13, EV-01] · 반증 [EV-04, EV-05] · main_actions []), `downstream_dependency` 에 ev12_segment downstream.
  - 반증에 EV-05 를 넣은 이유(팀장 안은 EV-04 만): 메모리 누수로 느려진 서비스가 자기 구간 EV-12 + EV-01 을 같이 내면 memory_leak 0.8 과 network_delay 0.8 이 동점 → "원인 불명" 이 된다.
- `action_catalog.yaml`: causes 에 network_delay (main_actions 빈 목록). `pipeline.run`: 후보도 제외 항목도 없는 원인은 L1 이라도 바로 escalated — note "원인 network_delay — 자동 조치 없음(정의된 조치 없음), 사람 확인 필요".
- Knowledge(`knowledge_agent/agent.py`): `REPORTABLE_CAUSES = CAUSES | {"network_delay"}` 를 store_evaluation 의 cause·refuted_causes 검증에 쓴다. RCA 는 기각한 원인 이름을 refuted_causes 로 늘 보내므로, 이게 없으면 메모리 누수 장애의 저장까지 거절된다. CAUSES(런북·평가 질문 8종)는 그대로 — 거기에 넣으면 "원인마다 런북·질문" 테스트 2개가 깨진다.

### 결과
- RCA pytest 268 (260 → +8). route 모양(EV-12 자기 구간 두 장 + EV-01, EV-10 없음) → network_delay 0.8 → escalated. EV-10 이 섞여도 downstream 이 되지 않음. + EV-04 / + EV-05 → network_delay 제외. travel 장애에서 본 → route 지연 + EV-10 → downstream_dependency 그대로.

### 남은 것
- network_delay 는 "자원 증거가 없다"는 소거법이다. 호출 쪽 시간(client span)과 서버 쪽 시간(server span)의 차이를 Trace 가 주면 더 확실하다 (2차).
- 호출자가 하나뿐인 서비스는 EV-13 이 안 나와 0.7(신뢰도 부족)에 머문다 — EV13_MIN_CALLERS 와 같은 한계.
- Knowledge 런북(causes/network_delay.md)·평가 질문은 Knowledge 담당 판단. 조치가 생기기 전에는 store_evaluation 에 cause 로 가지 않는다.

## 2026-11-30 (월) — 11/29 재테스트 후속 #51 (브랜치 rca/fix-integ-1129, main 최신 위)

### 시킨 것 (#51 중 다섯 가지, agents/rca 안만)
1. 실제 실행이 아니면 검증 결과로 닫지 않는다 — 서버는 `RCA_EXECUTE` 가 꺼져 A3 가 dry-run(`executed` null)이었는데 +1 로 resolved·점수표 갱신·Knowledge validated 저장까지 갔다.
2. `knowledge.store_evaluation` payload 에 최상위 `executed`(bool) — Knowledge #56 은 true 일 때만 저장.
3. 게이트 2 cpu_ratio 조건을 조치별로 — INC-004 에서 A3 가 "cpu_ratio 0.99 < 0.6" 으로 보류(OOM 뒤 JVM 재시작으로 CPU 높음).
4. RCA 재시작 뒤 INC 번호가 001 부터 다시 시작해 결과 파일이 덮어써짐.
5. 장애가 진행 중인데 escalated 가 닫힘(#51 2번) — route 지연 중 INC-007 이 "마지막 카드 뒤 600초" 로 닫히고 INC-008·009 는 원인 불명. (a) 닫기 전 확인 (b) 이어받기 기준.

### 고친 방법
| # | 방법 |
|---|---|
| 1 판정 | `pipeline.executed_ok(action)` / `action_executed(inc)` 한 곳 — `(actions[0].get("executed") or {}).get("ok") is True`. server 의 검증 처리·`_revise`·`_rollback_possible`·`_finish`, `run_scenario` 가 전부 이것을 쓴다 (dry-run 은 `executed` 가 None 이라 `.get` 을 바로 쓰면 죽는다) |
| 1 닫기 | `server._report_verification`: 열린 장애인데 실제 실행이 아니면 outcome 과 무관하게 `escalated`, note `dry-run 까지만 — 실제 적용 안 됨{(executed.reason)}. 검증 결과(+1)는 참고. 조치 A3 확인 필요` (`NOT_EXECUTED_NOTE`). outcome 은 `incident.outcome` 에 참고로. `_revise` 도 같은 규칙(+1·0·−1 전부, note 앞 "정정 — ", 응답 `revised (escalated → escalated)`) |
| 1 학습 | `_finish`: 실제 실행일 때만 `_reward`·`_learn`. 아니면 `actions[0].reward = None`, 로그 `점수표 갱신 안 함 — 실제 실행 아님`, score_history 에도 안 씀 |
| 2 | `evaluation_payload(inc, ver, reward_value, executed)` — 최상위 `executed`, `actions[].reward` 는 받은 값 그대로(None 허용). 응답은 `incident.evaluation` 에 그대로, 로그 `store_evaluation → {...} · Knowledge 저장 됨/안 됨 (action_not_executed)` (`stored` 칸이 없는 옛 Knowledge·mock 은 `knowledge_id` 로 판단) |
| 3 | `action_catalog.yaml actions.A3.impact_check: [replicas]` (키 없으면 `planner.IMPACT_CHECK_DEFAULT` replicas·cpu_ratio). `ActionCandidate.impact_check` 가 모르는 이름이면 ValueError. `gate.check` 게이트 2: 보는 값만 None 검사(`insufficient_data: cpu_ratio=None` 처럼 빠진 것만), 조건도 보는 값만, 안 보는 값의 가정값은 "(가정값)" 에 안 넣음(`ASSUMED_FOR`), reason 끝에 `, cpu_ratio 조건 제외 (A3 impact_check)` |
| 4 | `incidents.IncidentStore(seq_path=None)`: 처음 `new_id` 때 `DATA_DIR/incident_seq.json` `{day, seq}` 를 읽어 이어 가고(로그 `INC 번호 이어 감`), 뽑을 때마다 쓴다. 없음·JSON 아님·키 없음·형식 다름(day 8자리 아님, seq 가 int 아님·음수)이면 로그 한 줄 + 001. 쓰기 실패(OSError)는 로그만. `incidents.DATA_DIR` 은 planner 것과 같은 곳이되 순환 import 때문에 따로(conftest 가 tmp_path 로) |
| 5a | `pipeline._escalated_close`: 타이머가 끝나면 ① 열린 뒤 `escalated_max_open_s`(3600) 넘었으면 확인 없이 닫음 ② 아니면 `still_abnormal` — `evidence.recent_signals(inc, escalated_recheck_window_s=300, now)` 로 `metric.get_burn_rate`(현재값)와 `trace.get_evidence([now−300, now))` 를 캐시 없이 부르고, burn rate 는 `worst_burn_rate`(availability·latency 창별 큰 쪽) → 새 `LevelJudge().judge(current={burn_rate}, forecasts=[])` 단계 ≥ 1 이면 이상, trace 는 `ev_code` 있는 증거 하나라도 있으면 이상. 이상이면 `close_held_at = now`, 로그 `닫기 보류 — 아직 이상: …`, `escalated_close_s` 뒤 다시. 둘 다 None 이면 `닫기 전 확인 불가` 로 지금처럼 닫음. `escalate()` 의 타이머 기준은 `max(last_card_at, close_held_at)` — 원인 없는 escalated 가 재진단(120초)마다 다시 escalate 돼도 매번 확인을 돌지 않는다. 닫힘 로그 끝에 `· 최근 300초 정상` / `· 열린 뒤 N초 ≥ 최대 3600초, 확인 없이 닫음`. `window: null` 이면 11/29 동작 |
| 5b | `evidence._previous_cards(incident, reuse_s)`: 기준을 `now` 에서 `previous.last_card_at` 으로 — 앞 장애 마지막 카드부터 `evidence_reuse_s` 안에 받은 카드. `_inherit` 가 실제로 들어간 증거만 `incident.inherited_evidence [{source, evidence_id, ev_code, msg_id, from_incident}]` 에 (view 에 노출), 로그 `직전 장애 INC-… 카드 3장의 증거를 이어받는다 (앞 장애 마지막 카드 기준 600초 안): 3개 EV-01, EV-12`. 원인 이름은 복사 안 함 |
| policy.yaml | `escalated_recheck_window_s: 300` · `escalated_max_open_s: 3600` |
| run_scenario | `from rca.pipeline import executed_ok`. 기대 status: 실제 적용이면 지금처럼(+1 resolved · 0 escalated · −1 rolled_back/escalated), 아니면 `escalated`. 요약 줄에 "검증 결과는 참고만, 점수표 갱신 없음, Knowledge 저장 없음(executed false)". CI scenario job(kubectl 없음)은 이 경로 |
| 프롬프트 | `explain.md`·`report.md` 칸 읽는 법에 두 줄: escalated + note "dry-run 까지만 — …" 이면 outcome 은 참고값이라 "해결됐다" 금지(reward null · evaluation.stored false) · `inherited_evidence` 는 앞 장애 증거를 이어받은 것 |

### 도구 조회 구간에 대해 (시킨 것 5a 의 확인 요청)
- `metric.get_burn_rate(service, msg_id?)` 는 **구간 인자가 없다** (metric_agent/server.py) — 현재 시점 burn rate 를 돌려준다. 구간을 좁힐 수 없지만 "지금 이상한가" 를 보는 용도라 그대로 쓴다.
- `trace.get_evidence(service, from, to, incident_id?, top_n?)` 는 `[from, to)` 창을 받는다 → `[now−escalated_recheck_window_s, now)` 로 좁힌다. mock fixture 는 인자와 무관하게 EV-12 한 장을 늘 돌려주므로 mock 상대로는 escalated 가 `escalated_max_open_s` 까지 닫히지 않는다 — 서버 테스트(test_server)는 `escalated_recheck_window_s: null` 로 두고, 확인 동작은 test_pipeline 에서 가짜 응답으로 본다.

### 테스트 (+20, 333)
- server: dry-run + 검증 +1/0/−1 → escalated(note 에 조치·값), reward None, 점수표 0.6·score_history 없음, payload executed false, Knowledge #56 응답이 evaluation 에, 로그 "Knowledge 저장 안 됨 (action_not_executed)" / RCA_EXECUTE=1 인데 가정값으로 안 돌린 것도 같은 규칙(note 에 이유) / dry-run 장애의 revised +1·−1 → "정정 — dry-run 까지만", executed false 세 번 재전송 / 실제 실행(가짜 kubectl) + +1 → resolved·점수표 갱신·executed true (기존 +1 테스트를 실행 경로로) / 0·−1 escalated 테스트는 `_executed_flow(env="")` 로. 기존 dry-run 테스트 8곳은 기대를 escalated 로.
- gate: A3 는 cpu_ratio 0.99 에서도 auto(reason "cpu_ratio 조건 제외 (A3 impact_check)"), A11 은 그대로 보류 / A3 는 cpu_ratio None 이어도 통과, replicas None 이면 보류 / 모르는 impact_check 값 → ValueError / 가정값 표시는 보는 값만.
- incidents: 두 store 가 같은 파일로 001·002 → 003, 날짜 바뀌면 001 / 없음·깨진 파일 6종 → 001 + 로그 / 쓰기 실패해도 번호는 나간다. 전부 tmp_path.
- pipeline: 닫기 타이머 시점에 trace EV-12 → 보류(두 번) + 재escalate 때 바로 확인 안 돎 / burn rate 단계 1 만으로 보류 / 정상 → 닫힘 "· 최근 300초 정상" / 둘 다 실패 → 닫힘 / 하나만 실패 → 다른 쪽으로 판단 / 최대 시간 초과 → 보류 뒤 닫힘 / window null → 호출 없이 닫힘 / `worst_burn_rate`·`recent_signals` 모양 / 앞 장애(network_delay)가 마지막 카드 뒤 600초에 닫히고 10초 뒤 열린 새 장애가 앞 카드 3장(EV-01·EV-12×2)을 이어받아 network_delay 0.8 을 다시 냄 + inherited_evidence.
- evidence: 앞 장애 마지막 카드 기준(700초 전 카드 ✕, 마지막 카드 ○), 지금 시각과 무관, 같은 증거 id 가 새 카드에 있으면 이어받은 것으로 안 셈.

### 결과
- `pytest` **333 passed** (313 → +20).
- mock 4개 + `python tests/run_scenario.py --inproc` exit 0 — memory_leak 0.95 · A11 추천 + A3 auto(dry-run) · 검증 +1 → **escalated** "dry-run 까지만 — 실제 적용 안 됨. 검증 결과(+1)는 참고. 조치 A3 확인 필요" · store_evaluation(executed false) → mock KN-0032. `--inproc --approve` exit 0 — A11 승인 → 같은 이유로 escalated. INC 번호는 두 실행에 걸쳐 001 → 002 로 이어졌다 (data/incident_seq.json).
- push 안 함.

### 남은 것
- `escalated_recheck_window_s` 300 · `escalated_max_open_s` 3600 은 제안값. 실환경에서 route 지연 장애 하나가 몇 분 이어지는지 보고 조정.
- 닫기 전 확인은 Metric·Trace 두 도구만 본다 — Log(EV-10 등)는 안 본다. 필요하면 `recent_signals` 에 `log.get_evidence` 를 같은 창으로.
- Knowledge 가 `executed: false` 를 받으면 저장하지 않으므로 dry-run 통합(지금 CI)에서는 Knowledge 에 사례가 쌓이지 않는다 — 의도한 것. 실제 조치 결과는 팀장 OK 뒤 `RCA_EXECUTE=1` 로.

## 2026-11-30 (월, 저녁) — PR #58 리뷰 반영 + CI 실패 수정 (브랜치 rca/fix-integ-1129, rebase 없음)

### 시킨 것
1. 닫기 전 확인에서 3d 소진율 제외 (리뷰 1) — 3d 는 3일 누적이라 장애가 한 번 나면 회복 뒤에도 며칠 동안 1 을 넘어 늘 "닫기 보류".
2. dry-run 장애는 검증 카드가 와도 닫지 말고 열린 escalated 로 (리뷰 2) — `inc.close` 로 바로 닫아 새 닫기 타이머·닫기 전 확인을 안 타고 "열림 → dry-run → 검증 → 닫힘 → 다음 카드에 새 INC" 가 반복됐다.
3. CI pytest(3.11) 실패 — `test_revised_card_on_dry_run_incident_follows_same_rule` 의 `closed_at != closed_at` 이 같은 밀리초면 깨진다.

### 고친 방법
| # | 방법 |
|---|---|
| 1 | `pipeline.RECHECK_BURN_WINDOWS = ("1h", "6h")`. `still_abnormal` 이 `recent_signals` 의 burn rate 에서 이 창만 골라 새 `LevelJudge` 에 넣는다 (level.py 는 그대로). 로그 `burn rate 단계 2 ({'1h': 0.5, '6h': 6.5})` 처럼 본 값만 |
| 2 | `server._verify_not_executed(inc, env, outcome, now)`: 첫 검증 카드(열려 있고 escalated 가 아님)면 `inc.outcome` 기록 + 검증 타이머 취소 + `pipeline.escalate(inc, note, now=now)` — 닫지 않는다, 닫기 타이머(마지막 카드 기준)·닫기 전 확인·타이머 닫힘 때 LLM 보고서(원인 있음)를 그대로 탄다. 로그 `검증 outcome +1 는 참고 — 실제 실행 아님, 열린 escalated 로 두고 닫기 전 확인을 기다린다` + `store_evaluation 안 보냄 — 실제 실행 아님` (`_after_close` 안 부름 — 열린 장애라 resolved_at 이 없어 Knowledge 가 거절하고, #56 도 저장 안 함). revised 카드는 열렸든 타이머로 닫혔든 `outcome`·note(`정정 — dry-run 까지만 …`)만, 응답 `revised (dry-run 참고 — outcome −1, 열림\|닫힘 그대로)`. 정정 아닌 두 번째 카드는 `already_escalated (…, dry-run 참고)` / `already_closed (…)`. `_revise`·`_finish` 는 실제 실행된 장애 전용으로 되돌림 (`evaluation_payload` 의 `executed` 는 늘 true). 그 사이 같은 서비스 카드는 붙는다(touch_escalated) |
| 3 | 2번으로 동작이 바뀌어 그 테스트는 "열린 채 outcome·note 만 → 타이머로 닫힘 → 닫힌 채 outcome·note 만, `closed_at` 은 그대로(==)" 로 다시 씀. 실제 실행 revised 테스트 2곳의 `closed_at != closed_at` 도 `>=` 로 (같은 밀리초 가능) |
| run_scenario | dry-run 이면 기대 = 열린 `escalated` + `closed_at` null + `evaluation` null, `settle_close(wait_eval=False)` 로 store_evaluation 을 기다리지 않음. 실제 실행이면 전과 같음. CI scenario job 은 dry-run 경로 |
| 프롬프트 | 칸 읽는 법: dry-run escalated 는 `actions[].reward` 없음 · `evaluation` null(보내지 않음) · `closed_at` null 이면 닫기 전 확인 대기 중 |
| 테스트 | server: dry-run + 검증 +1/0/−1 → 열린 escalated(검증 타이머 취소·닫기 타이머 걸림), 그 사이 카드는 붙음, 타이머로 닫혀도 store_evaluation 0건·점수표 그대로 / dry-run escalated 가 닫기 전 확인(mock Trace EV-12)으로 "닫기 보류" / revised 열림·닫힘 각각 outcome·note 만 / 가정값 경우 열린 채. 검증 카드로 닫히는(resolved) 테스트들(next_card·store_evaluation 실패·LLM 보고서 4개)은 실제 실행 경로(가짜 kubectl + RCA_EXECUTE=1)로. pipeline: 3d 만 1.8 → 닫힘, 6h 6.5 → 보류 "단계 2 ({'1h': 0.5, '6h': 6.5})" |

### 결과
- `pytest` 3번 연속 **335 passed** (333 → +2).
- mock 4개 + `run_scenario.py --inproc` / `--inproc --approve` exit 0 — 검증 +1 뒤 열린 escalated(closed_at null, evaluation null).
- push 안 함.

## 2026-12-01 (화) — 12/01 통합 후속 #59 · #61 · #62 (브랜치 rca/fix-integ-1201, main 68f6ec0 위 — bfd67aa 에서 만든 브랜치를 ff 로 올림)

### 시킨 것 (agents/rca 안만 — 예외: 레포 루트 `.env.example` 에 `RCA_KUBE_CONTEXT` 한 줄은 시킨 대로)
1. (#59) kubectl 클러스터 고정 — `-n` 만 붙여 `KUBECONFIG` 가 빠지면 다른 사람 클러스터로 명령이 나간다.
2. (#61) escalated 닫기 전 확인을 누적값(burn rate 1h)이 아닌 최근 구간 값으로 — 12/01 auth·route 가 회복 뒤에도 최대 시간(3600초)까지 "닫기 보류".
3. (#62) 파드가 바뀌는 조치는 롤아웃이 끝난 뒤 검증 — 12/01 A3 실행(00:58:55) 직후 start_verification 을 보내 새 파드 Ready(01:03) 전에 +1(00:59:53).

### 고친 방법
| # | 방법 |
|---|---|
| 1 | `actuator.kube_context()` = 환경변수 `RCA_KUBE_CONTEXT`(빈 값은 없음). `_suffix()` = `["-n", ns] + ["--context", ctx]` 를 `argv`·`_run` 이 모든 명령(스냅샷·dry-run·execute·rollback·rollout status)에 붙인다 — 기록되는 command 문자열에도. `_apply`(execute·rollback)는 `RCA_EXECUTE=1` 인데 컨텍스트가 없으면 `{ok: None, reason: "RCA_KUBE_CONTEXT 없음 — 실제 실행 거부", executed: False}` + 로그 한 줄. `pipeline._act` 는 가정값 경로처럼 execute 를 부르지 않고 `executed = {ok: None, reason}` 으로 두고 start_verification 까지(dry-run 까지 그대로 — 검증 카드가 오면 "dry-run 까지만 …" 열린 escalated). `server._rollback_possible` 도 컨텍스트가 없으면 False + 로그 `롤백 거부 (…) — 수동 롤백 필요` → "악화 — 수동 롤백 필요". 서버 시작 둘째 줄 `actuator.settings_line()` = `kubectl: namespace=… context=… RCA_EXECUTE=…`(컨텍스트 없이 EXECUTE=1 이면 "… 실제 적용·롤백은 거부됨 …, dry-run 까지만"). `.env.example`·`docs/서버_운영.md`·README·SPEC 8절 |
| 2 | (→ 같은 날 저녁 항목에서 팀장 리뷰대로 **마지막 한 점·p95 → 최근 구간 중앙값·p50, min_points·ratio 2.0** 으로 바꿈. 아래는 처음 구현) `evidence.recent_signals(inc, window_s, now, metrics)` → `{recent, baseline, trace_codes}`: `metric.get_series(service, [p99_ms, error_rate], from=now−300, to=now, step_s=5)` 의 지표별 **마지막 값**(null 제외, `last_values`) · `metric.get_baseline(service, at=opened_at, incident_id)` 의 지표별 **p95**(`baseline_p95`) · trace 는 그대로. get_burn_rate 는 안 부른다(`worst_burn_rate`·`RECHECK_BURN_WINDOWS`·LevelJudge 호출 삭제). `pipeline.still_abnormal`: `recheck_settings(pol)` 로 `policy.yaml escalated_recheck {metrics, ratio 1.5, min_abs {p99_ms 100, error_rate 0.01}}` 를 읽고(없으면 ValueError) `metric_abnormal` — 이상 = 값 ≥ p95×ratio **이고** 값−p95 ≥ min_abs (= 값 ≥ max(p95×ratio, p95+min_abs); p95 0 이면 min_abs 만). 값·p95 가 None 인 지표는 "확인 불가"(이상 아님). get_series·get_baseline 중 하나라도 None 이면 Metric 쪽 전체 확인 불가 → 로그 `닫기 전 확인 metric 확인 불가 (metric.get_baseline 응답 없음) — trace 만으로 판단`, trace 도 None 이면 지금처럼 `닫기 전 확인 불가 … 닫는다`. 로그 `닫기 전 확인 metric (최근 300초 마지막 값, ×1.5 이고 +min_abs 이상이면 이상): p99_ms 최근 420 / 평소 p95 80 (기준 ≥ 180) 이상 · error_rate …` / 보류 사유 `p99_ms 최근 420 ≥ 평소 p95 80 × 1.5 (+100 이상)`. 값 선택 이유는 policy.yaml 주석(p95 는 이미 윗단이라 1.2 는 흔들림 안·2 는 덜 회복을 정상으로 봄 → 1.5 / min_abs 는 평소가 작을 때 배수만으로 튀는 것 방지, 100ms·1%p). 실제 응답 모양은 `agents/metric/metric_agent/agent.py get_series·get_baseline` 로 확인(읽기만) — `common/mocks/metric` 에 get_baseline fixture 가 없어 mock 통합에서는 Metric 쪽 확인 불가 → Trace 만으로 (agents/rca 밖이라 fixture 는 안 넣음) |
| 3 | 카탈로그 `actions.<id>.rollout_wait: true` = A1(새 replica Ready) · A3(limit 변경 = 롤링 교체) · A6(새 파드) · A7(전체 롤링) · A11(이전 버전 롤링), A12 는 false(파드 안 바뀜 — 기다리면 pause 된 롤아웃을 timeout 까지 기다림), 이유는 주석. `ActionCandidate.rollout_wait`. `actuator.rollout_status(name, timeout_s)` = `kubectl rollout status deployment/<name> --timeout=<초>s`(subprocess 제한 timeout_s+15) → `{ok True/False/None, command, output, reason, waited_s}`. `pipeline._act`: execute ok 이고 rollout_wait 면 `_wait_rollout`(to_thread, `policy rollout_timeout_s` 600 — 12/01 롤아웃 약 4분의 1.5배) → ok 면 `t0 = 완료 시각`, `started_at = 실행 직전 시각`(execute 부르기 전 `datetime.now`), 아니면 `escalate "롤아웃 미완료 — 시간 초과 (601.2초, 최대 600초): error: timed out waiting for the condition (검증 안 함, 자동 롤백 없음, 사람 확인 필요)"`(시간 초과/실패/확인 불가 구분은 stderr `timed out waiting for the condition`·ok None). 기다리지 않는 조치·dry-run 은 `t0 == started_at == iso(now)`(전과 같음). `actions[0]` 에 `started_at`·`rollout {ok, waited_s, output, command, reason}`(안 기다리면 null). `start_verification` 에 `action_started_at` 추가 — Metric 서버는 아직 안 읽지만 FastMCP(pydantic extra ignore)가 버려 거절되지 않음을 확인, SPEC 3절에 "제안" 으로. 대기 중 status executing(NO_RERUN) — 같은 서비스 카드는 붙기만, 다른 장애는 to_thread 라 진행 |
| 테스트 | conftest 가 `RCA_KUBE_CONTEXT` 를 지우고, 실제 실행 테스트 21곳에 `RCA_KUBE_CONTEXT=kind-aiops` 를 함께 setenv (명령 기대값에 `--context kind-aiops`). mock 기반 가짜 acall 은 `tests.test_evidence.mock_tool` 로 통일 — fixture 없는 도구(get_baseline)는 실제 clients 처럼 None (전에는 ToolError 가 타이머 태스크를 죽였다). actuator: 컨텍스트가 모든 명령에 붙음·빈 값은 없음 / 컨텍스트 없이 EXECUTE=1 → execute·rollback 거부(ok None, kubectl 호출 0)·dry-run 은 그대로 / settings_line 3가지 / rollout_status ok·timeout·kubectl 없음. pipeline: 컨텍스트 없이 EXECUTE=1 → executed {ok None, reason}·verifying·start_verification t0==action_started_at / 롤아웃 완료 → started_at < 완료 ≤ t0, start_verification 두 값, rollout {ok, waited_s ≥ 0.2, command} / 시간 초과 → escalated "롤아웃 미완료 — 시간 초과 (…, 최대 7초)", start_verification 0건, 롤백 없음, executed ok 그대로 / 실패·확인 불가 → escalated / rollout_wait 아닌 조치(property 를 False 로) → rollout status 안 돎·t0 == started_at / 카탈로그 rollout_wait 목록. 닫기 전 확인(#61) 블록 전부 새로: 회복 뒤(최근 정상, 1h 15.0) → 닫힘 + get_burn_rate 안 부름 / 최근 p99 420 vs p95 80 → 보류 + 본 값·기준 로그 / metric_abnormal 경계(배수만·차이만·p95 0·None) + recheck_settings ValueError / baseline 없음 → Metric 확인 불가(trace 정상 닫힘 · EV-12 보류 · trace 도 없음 "둘 다 확인 불가") / 지표 하나 p95 null → 그 지표만 확인 불가 · get_series 없음 → Metric 전체 확인 불가 / 호출 인자(series 창 300초·metrics·baseline at=opened_at) / recent_signals·last_values·baseline_p95 모양. server: 검증 시점에 컨텍스트가 빠지면 "악화 — 수동 롤백 필요" + 로그, store_evaluation 은 보냄 / 롤아웃 대기(0.6초) 중 같은 서비스 카드 attached·status executing, 다른 서비스 장애는 그 사이 verifying 까지 |

### 결과
- `pytest` 3번 연속 **350 passed** (335 → +15).
- mock 4개 + `run_scenario.py --inproc` / `--inproc --approve` exit 0 (dry-run 경로 — CI scenario job 과 같음). get_baseline fixture 가 없어 mock 로그에 `metric.get_baseline 확인 불가` 가 찍히는 것은 예상대로.
- push 안 함.

### 남은 것 (팀장 확인)
- Metric: `start_verification` 에 `action_started_at` 을 읽을지 (지금은 버려짐). `common/mocks/metric/get_baseline.json` fixture (agents/rca 밖이라 안 넣음 — 없으면 mock 통합의 닫기 전 확인은 Trace 만 본다).
- worker01 `env.sh` 에 `RCA_KUBE_CONTEXT=kind-aiops-mins` 추가 — 없으면 `RCA_EXECUTE=1` 이어도 실제 적용이 안 나간다 (시작 로그 둘째 줄로 확인).
- `rollout_timeout_s` 600 은 12/01 한 번(약 4분) 기준 — 더 큰 Deployment 면 조정.
## 2026-12-01 (화, 저녁) — #61 닫기 전 확인 비교 방식을 팀장 리뷰(#62 댓글)대로 (브랜치 rca/fix-integ-1201, rebase 없음)

### 시킨 것
위 12/01 2번(마지막 한 점 vs get_baseline p95 × 1.5 + min_abs)의 두 문제: ① p95 는 평소에도 5% 는 넘는 값이고 한 점은 흔들린다 — 정상인데 보류되거나, 장애 중 마지막 한 점만 잠깐 정상이면 닫힌다.
② baseline 기준 기간이 at 30분 전부터 앞 6시간(`common/policy.yaml baseline`)이라 그 사이 같은 서비스에 장애가 있었으면 p95 가 같이 올라 아직 이상한데 정상으로 본다.

### 고친 방법
| # | 방법 |
|---|---|
| 최근 값 | `evidence.recent_medians(raw, metrics)` → `{metric: {median, n}}` — get_series 최근 구간의 null 아닌 점들의 **중앙값**(`evidence.median`, 짝수면 가운데 둘 평균)과 점 개수. `last_values` 삭제 |
| 평소 값 | `evidence.baseline_p50` — get_baseline 의 **p50** (p95 는 안 읽는다). `baseline_p95` 삭제. 과거 장애가 기준 기간의 절반을 넘지 않으면 p50 은 그대로 |
| 기준 | `policy.yaml escalated_recheck` 에 `min_points: 12` 추가(300초/5초 = 60점이 정상, 점 하나가 60초 창 값이라 1분치 12개는 돼야 한 점짜리 중앙값이 아님), `ratio` 1.5 → **2.0**(p50 기준: p99_ms 는 정상일 때도 점마다 흔들려 상위 5% 가 중앙값의 1.3~1.8배 → 2배면 흔들림 밖. error_rate 는 p50 이 보통 0 이라 min_abs 가 정함), min_abs 그대로. `pipeline.recheck_settings` 가 min_points 까지 읽고(없으면 ValueError), `metric_abnormal(recent, baseline, metrics, ratio, min_abs, min_points)` — 이상 = 중앙값 ≥ p50×ratio 이고 중앙값−p50 ≥ min_abs. 점 < min_points → `확인 불가 (최근 점 3개 < 최소 12개)`, p50 None → `확인 불가 (평소 p50 없음, 최근 중앙값 900 점 12개)` |
| 로그 | `닫기 전 확인 metric (최근 300초 중앙값, 점 12개 이상, 평소 p50 ×2 이고 +min_abs 이상이면 이상): p99_ms 최근 중앙값 420 (점 60개) / 평소 p50 80 (기준 ≥ 180) 이상 · error_rate …` / 보류 사유 `p99_ms 최근 중앙값 420 (점 60개) ≥ 평소 p50 80 × 2 (+100 이상)` |
| 테스트 | 닫기 전 확인 블록을 다시: 대부분 정상 + 마지막 한 점만 튐(900) → 닫힘 / 대부분 높음(420) + 마지막 한 점만 정상 → 보류 / baseline p95 500·p50 80 + 최근 중앙값 300 → 보류(p95 기준이면 정상이었을 값, 로그에 p95 없음) / 점 11개 → 그 지표 확인 불가(다른 지표 정상이면 닫힘), 전부 null → 점 0개 확인 불가 / metric_abnormal 경계(배수만·차이만·p50 0·점 부족·p50 None) + recheck_settings 에 min_points 없으면 ValueError / p50 null 이면 p95 가 있어도 그 지표 확인 불가 / median·recent_medians·baseline_p50 모양. 가짜 Metric 은 baseline 을 숫자(p50) 또는 {p50, p95} 로 받는다 |

### 결과
- `pytest` 3번 연속 **353 passed** (350 → +3).
- push 안 함.
## 2026-12-01 (화, 밤) — PR #65 CI(3.11) 타이머 테스트 깨짐 → tests 의 시간 여유 넓힘 (테스트만, 브랜치 rca/fix-integ-1201)

`test_card_on_escalated_rearms_close_and_next_incident_links_previous` 가 CI 에서 실패 — 닫기 타이머는 마지막 카드(파이프라인 전) 기준인데 테스트 sleep 은 파이프라인이 끝난 뒤부터 세서
기한 0.3 에 0.2 뒤 카드를 붙이면 여유가 0.1 − 파이프라인 시간(느린 러너 0.2) 이라 이미 닫힌 뒤였다. 같은 모양(짧은 타이머 + 기한 0.3초 안쪽 sleep 으로 열림/닫힘 단정)을 tests 전체에서 찾아
모든 기한과 sleep 사이를 **0.5초 이상**으로 (제품 코드 변경 없음). 고친 테스트 22개 (server 13 · pipeline 7 + 닫기 전 확인 블록 공용 wait · llm 2). 전체 실행 시간 약 45초 → 약 70초 (+25초).
`pytest` 5번 연속 353 passed. push 안 함.
## 2026-12-01 (화, 밤) — 팀장 리뷰 후속: 적용된 조치가 있는 열린 장애는 다시 돌리지 않는다 (브랜치 rca/fix-integ-1201, 78a67c3 위, rebase 없음)

### 문제 (가짜 kubectl 로 재현)
A3 를 실제로 적용했는데 rollout status 가 실패해 escalated "롤아웃 미완료" 가 된 장애에 단계가 더 높은 카드가 오면 `server._start_pipeline` 이 `pipeline.run` 을 다시 돌려 A3 가 한 번 더 자동 실행됐다
(set resources 2번 — 한도가 또 1.5배). 롤아웃 대기가 600초라 게이트 4 의 10분 반복 창(3번째부터 승인)에서도 빠질 수 있고, `inc.actions` 가 새 조치로 바뀌어 처음 값의 `rollback_command` 도 사라졌다.

### 적용 뒤 열린 escalated 가 되는 경로 (코드에서 확인)
| 경로 | 어디 | 전 | 후 |
|---|---|---|---|
| 롤아웃 미완료 | `pipeline._act` → `escalate` | 열림 | 그대로 열림, 재실행 금지 |
| start_verification 확인 불가 | `pipeline._act` → `escalate` | 열림 | 그대로 열림, 재실행 금지 |
| 검증 응답 없음 | `pipeline._verification_timeout` → `inc.close` | **닫힘** — 다음 카드가 새 INC 를 열어 A3 를 또 실행할 수 있었다 (게이트 4 는 3번째부터 승인) | 적용됐으면(`action_executed`) `escalate` 로 **열린** escalated `검증 응답 없음 (180초) — 적용된 조치 A3 확인 필요`, 재실행 금지. dry-run 이면 전처럼 닫음 |
| 파이프라인 실패(`_guarded`·`_approval_timeout`) | `escalate` | 열림 | 적용 뒤 예외였다면 같은 규칙 |
"실행 실패"(`executed.ok false`)·dry-run(`executed` null / `ok` null)·롤백 뒤 닫힘·검증 outcome 으로 닫힘은 적용된 것이 없거나 닫혀 있어 해당 없음.

### 고친 방법
- `server._start_pipeline` 이 bool 을 돌려준다. `inc.is_open and pipeline.action_executed(inc)` 면 로그 `재실행 안 함 — 이미 적용된 조치 A3 있음, 사람 확인 필요` 하고 안 돈다 (NO_RERUN 다음, 모든 호출 경로 — 카드·단계 상승·재진단 타이머 — 한 곳).
  `_report_evidence` 는 안 돌았고 escalated 면 `touch_escalated` 로 닫기 타이머만 다시 (카드는 지금처럼 붙는다). `inc.actions`·`rollback_command` 는 그대로.
- `pipeline._verification_timeout`: 적용됐으면 `escalate(…)` (닫기 타이머·닫기 전 확인), 아니면 전처럼 `close`.
- 테스트(server +4): rollout status 실패 → L3 카드 → `pipeline.run` 호출 수 그대로·set resources 1번·`rollback_command` 처음 값(`--limits=memory=2Gi`)·타이머 재시작·로그 / start_verification 확인 불가 → 같음 /
  검증 타임아웃(적용됨) → 열린 escalated note `검증 응답 없음 (0.1초) — 적용된 조치 A3 확인 필요`, 새 INC 아님, 같음 / dry-run escalated 는 L3 카드에 다시 돌아 verifying.

### 결과
- `pytest` 3번 연속 **357 passed** (353 → +4). push 안 함.
- 팀장 확인: "검증 응답 없음" 을 적용된 조치가 있을 때만 열어 두는 것은 리뷰의 "타임아웃도 같다" 를 맞추기 위한 판단 — 전에는 닫혀서 재실행 금지가 걸릴 자리가 없었다. SPEC 2절에 적음.

## 2026-12-02 (수) — #67 호출자가 하나뿐인 서비스의 network_delay · #68 조치 기록 누적 (브랜치 rca/fix-integ-1201, a13a5f0 위, rebase 없음)

### 시킨 것 (agents/rca 안만, agents/trace 는 읽기만)
- A (#68 보완) 재실행 방지(a13a5f0)에 더해, `pipeline.run` 이 다시 돌아 `inc.actions` 가 새로 정해질 때 앞 actions 를 버리지 말고 `action_history` 에 보존 → `get_incident` (rollback_command 포함). 테스트 1개.
- B (#67) 12/02 INC-20261201-002(auth): gateway → auth p95 1519ms(평소 183ms, 8.3배)·p99 248→2485ms 인데 caller 가 gateway 하나라 EV-13 이 없어 0.7 에서 멈춤.
  자기 구간 EV-12 의 caller 가 정확히 1곳이면 `trace.get_evidence(service=<caller>)` 를 한 번 더 조회해 그 caller 의 다른 구간에 EV-12 가 없으면 EV-13 자리의 보강(+0.1)으로 인정.
  조회 실패·caller 의 다른 구간도 느림 → 보강 없음 + 이유. 반증 추가(장애 서비스가 caller 인 하위 구간 EV-12). Trace 가 실제로 주는 모양은 trace 코드로 확인. 오탐 확인 테스트 6가지.

### Trace 가 실제로 주는 모양 (agents/trace 코드로 확인 — 설계를 바꾼 사실)
| | 카드 `service` | `get_evidence(service=X)` 가 주는 것 | 어디 |
|---|---|---|---|
| 실환경 `tempo_live` (11/25 통합부터, 12/01 도 이것) | **callee** (`service_scope: "callee"`, `live_state.save_latency_observations` 가 `service == data.callee` 강제) | **callee == X** 인 EV-12 만 (`store.get_evidence` SQL `service = ?`, 저장 때 service 열 = callee) | `trace_agent/live.py` 221, `live_state.py` 63·90, `store.py` 137 |
| 데모 `synthetic_replay` | caller (`_build_confirmed` `service=stats.caller`, README "service는 호출하는 쪽") | caller == X 인 EV-12 | `trace_agent/evidence.py` 101, `README.md` 83 |
양쪽을 다 주는 모드는 없다. 응답 context 엔 `data_mode` 만 있고 service 의 기준(scope)은 안 온다.
→ 팀장이 제안한 "`trace.get_evidence(service=<caller>)` 로 caller 의 다른 구간을 본다" 는 실환경에선 **gateway 로 들어오는 구간**(없음 — gateway 는 입구)만 돌려줘 늘 빈 응답이다. 그대로 구현하면 실환경에서 "조회만 성공하면 항상 +0.1" 이 돼
이슈가 요청한 오탐 확인("gateway 자체가 느림 → auth 는 0.7")이 실환경 모양으로는 통과하지 못한다. 그래서 조회에 더해 **RCA 가 다른 서비스로 받은 Trace 카드**를 같은 질문에 쓴다 — 실환경에선 gateway → route 가 느리면 그 EV-12 가 `service=route` 카드로 RCA 에 와 있다 (Level 0 보관 또는 route 장애의 카드).

### 고친 방법
| | 어디 | 내용 |
|---|---|---|
| A | `pipeline.run` | 시작 때 `inc.actions` 가 있으면 `inc.action_history.extend({**a, "superseded_at": iso(now)})` 뒤 비움. 로그 `앞 조치 A3 를 action_history 에 보존 (누적 1개) — 다시 진단`. `Incident.action_history` + `view()`. 이번 바퀴가 조치 없이 끝나도(승인 거절·후보 없음) 앞 기록은 남는다 |
| B1 | `evidence.check_single_caller` | 자기 구간 EV-12 의 서로 다른 caller 가 1곳(C)이고 그 callee 의 EV-13 이 아직 없을 때. C 의 **다른 하위 구간**(caller == C, callee ≠ 장애 서비스) EV-12 를 ① 이미 모은 증거 ② `trace.get_evidence(service=C, 같은 구간)` ③ `incident.store.trace_ev12_received(opened_at−20분, exclude=자기)` 에서 찾는다. 하나라도 있으면 `caller_slow`(보강 없음, 이유에 구간과 출처), ② 가 None(캐시도 없음)이면 `unavailable`(보강 없음, **silent 아님** — 0.7 유지), 둘 다 아니면 `isolated` → EV-13 추가. 장애 서비스가 caller 인 하위 구간 EV-12 가 있으면 `skipped`(조회 안 함 — 아래 반증 대상) |
| B2 | 표현 (derive_ev13 과 일관) | 새 코드가 아니라 **같은 EV-13** — 규칙 supporting 의 EV-13 자리이고 "한 번만 센다" 가 코드 집합으로 자동. 같은 `id rca-ev13-<callee>`(callee 당 하나 — 1곳/2곳 이상은 배타), `source rca`, `derived_from EV-12`. 근거는 `data.basis` 로 구분: 기존 fan_in(호출자 2곳 이상) · 새 single_caller(+ `data.checked {trace_query, received_cards}`). detail `ts-auth-service 로 향하는 호출자 1곳(ts-gateway-service) — caller 의 다른 구간은 정상, 지연이 이 구간에 한정` |
| B3 | get_incident · 로그 | `derived_evidence [{evidence_id, ev_code, basis, detail, data}]`(RCA 가 만든 EV-13 전부) · `single_caller_check {caller, result, reason, trace_query {status, ev12, ev12_as_caller}, received_cards, other_segments [{caller, callee, from}]}`. 로그 `단일 호출자 확인 (isolated): caller ts-gateway-service 의 다른 구간은 정상 — … · trace_query={…} 받은 Trace 카드 0장` + `EV-13 생성 (single_caller): …`. `evidence_refs` 에 `rca-ev13-…` 그대로 |
| B4 | 캐시·감점 | ② 의 캐시 키는 `(trace, get_evidence, <caller>)` — 자기 서비스 조회 캐시와 섞이지 않음 (`_ask(key=, silent=False)`). 재진단에서 실패하면 직전 응답 사용 로그 `trace.get_evidence(service=ts-gateway-service) 확인 불가 — 직전 응답(100초 전) 사용` |
| B5 | 반증 | `cause_rules.yaml network_delay.refuting_ev12_segment: downstream` + `cause._extra_reject` 일반 처리. 이유 `하위 구간 EV-12 있음 (ts-auth-service → ts-auth-mysql) — 자기 구간 지연은 하위 지연의 전파 (downstream_dependency 쪽)` |
| B6 | `IncidentStore.trace_ev12_received(since, exclude)` | 다른 장애의 카드(`card_received` ≥ since) + Level 0 보관함의 Trace 카드에서 EV-12 → `[{service, incident_id|None, received_at, evidence}]`. `Incident.store` 역참조는 `attach_or_open` 이 건다 (`previous` 와 같은 방식, view 엔 없음) |
| 문서 | SPEC 2절(다시 돌리기·EV-13·단일 호출자·get_incident 필드) · README · CLAUDE.md · cause.py/evidence.py/incidents.py/pipeline.py 머리 · prompts explain/report(derived_evidence·single_caller_check·action_history 한 줄씩) |

### 오탐 확인 (이슈 요청, `tests/test_pipeline.py` 파이프라인 끝까지)
| 모양 | 결과 |
|---|---|
| 정상 구간 (EV-12 없음) | network_delay 후보 아님(`필수 EV-12 없음`), caller 쪽 조회 없음 |
| gateway 자체가 느림 (gateway→auth · gateway→route 모두 EV-12) — 데모 모드처럼 조회가 주든, 실환경처럼 route 카드로 와 있든 | auth **0.7** `신뢰도 부족`, `caller_slow`, EV-13 없음 |
| route 지연 중인데 auth 자기 구간 EV-12 없음 | auth 후보 아님, route 카드가 auth 증거로 새지 않음 |
| order 메모리 누수 | memory_leak 0.95 그대로, caller 쪽 조회 없음 |
| 기존 route 모양 (caller 2곳) | 0.8 그대로, `fan_in`, caller 쪽 조회 없음 |
| auth 모양 (이슈 수치) | **0.8** `single_caller`, escalated "원인 network_delay — 자동 조치 없음" |
| auth 자기 구간 + auth → auth-mysql | network_delay 반증, `skipped` |

### 결과
- `pytest` 3번 연속 **376 passed** (357 → +19: cause 2 · evidence 8 · pipeline 9). 기존 테스트 변경은 fan_in EV-13 data 에 `basis` 가 붙은 것 1곳. push 안 함.

### 남은 것 (팀장 확인)
- ③(RCA 가 받은 카드)은 Trace 가 **보낸** 카드만 본다 — 지연 시작 때 한 번(`should_report`) 이라 20분 전에 시작해 카드가 안 오는 구간은 못 본다. Trace 조회가 caller 기준도 받게 되면(`get_evidence(caller=…)` 같은 인자) ② 만으로 충분해지고 ③ 은 보조가 된다 — Trace 쪽 제안 여지.
- 실환경에서 ② 는 늘 빈 응답(gateway 는 들어오는 구간이 없음)이라 `isolated` 의 실질 근거는 ①·③ 이다 — `single_caller_check.trace_query.ev12_as_caller` 가 0 인 채 0.8 이 되는 것이 그 모양. SPEC 2절에 적음.
