# RCA 에이전트 — 1차 통합(11/9)용 뼈대

캡스톤디자인 2026-2 AIOps 프로젝트. 다섯 에이전트(Metric · Log · Trace · Knowledge · RCA)가
MCP(Streamable HTTP)로 메시지를 주고받고, RCA가 장애 원인·조치를 판단한다. 이 저장소는 RCA 담당 코드다.

이번 주말 목표는 **배관**이다. 판단 로직은 최소로 두고, 다른 에이전트가 보낸 메시지가 RCA에 도착하고
RCA가 보낸 요청이 응답을 받는지만 확인한다. 규격은 `docs/SPEC.md`가 유일한 기준이다 — 코드와 SPEC.md가
다르면 SPEC.md가 맞다. 모르는 것은 추측하지 말고 물어볼 것.

## 구조

```
rca/                (봉투 모델은 레포 루트 common/envelope.py — 팀 공용, from common.envelope import ...)
  incidents.py   장애 묶기, incident_id 발급(INC-YYYYMMDD-NNN — 마지막 번호를 data/incident_seq.json 에 남겨 재시작 뒤 이어 감, 없거나 깨지면 001), 상태, msg_id 중복 제거,
                 last_card_at, previous_incident_id(직전 장애가 relink_s 안에 닫힘), inherited_evidence(앞 장애 카드에서 이어받은 증거), close_held_at(닫기 보류 시각)
                 action_history(12/02 #68 — pipeline.run 이 다시 돌 때 앞 actions 를 {…, superseded_at} 으로 쌓음, rollback_command 포함) · derived_evidence(RCA 가 만든 EV-13, basis fan_in|single_caller)
                 · single_caller_check(12/02 #67 확인 결과) · store(IncidentStore 역참조, view 엔 없음) · IncidentStore.trace_ev12_received(since, exclude) = 다른 서비스로 받은 Trace 카드의 EV-12 (장애 카드 + Level 0 보관)
  level.py       품질 단계 판정기 (이미 있음, 수정하지 말 것 — 호출만)
  logline.py     say(msg): "<UTC ms Z> [rca] msg" 를 stdout + 파일(RCA_LOG_FILE, 기본 data/rca.log) 에. 통합 날 로그는 이 파일에서 뽑는다
  server.py      RCA MCP 서버 :8105  도구 4개: report_evidence, report_verification, get_incident, approve_action
                 approve_action(incident_id, action_id, decision, approver, note) — awaiting_approval 장애에 사람이 approve|reject (인자만)
                 승인 모드 policy.yaml approval.mode (env RCA_APPROVAL_MODE 우선): recommend(기본) 추천만 기록 + auto 즉시 · wait 첫 require_approval 에서 대기
                 장애가 새로 열리거나 단계가 오르면 pipeline.run 을 뒤에서 돌린다 (awaiting_approval·executing·verifying 중엔 안 돌림)
                 실제로 적용된 조치가 있는 열린 장애(pipeline.action_executed — 롤아웃 미완료·start_verification 확인 불가·검증 응답 없음으로 열린 escalated)도 안 돌림 (12/01)
                 — 로그 "재실행 안 함 — 이미 적용된 조치 A3 있음, 사람 확인 필요", 카드만 붙고 닫기 타이머 다시. dry-run 장애는 다시 돎. 검증 응답 없음은 적용됐을 때만 열어 둔다
                 원인이 없는 채 열려 있으면(diagnosing, escalated+cause None) rediagnose_s 뒤 타이머로 다시 돌린다 · 카드가 붙을 때도 직전 실행 60초 지났으면 다시
                 escalated 에 카드만 붙으면 pipeline.touch_escalated 로 닫기 타이머를 마지막 카드 기준으로 다시 건다
                 검증 카드(11/30): 실제 실행(pipeline.action_executed — executed.ok True)일 때만 outcome 으로 닫음(resolved/escalated/rolled_back + 보상·점수표·store_evaluation executed true)
                 아니면(dry-run 까지) 닫지 않고 outcome 과 무관하게 열린 escalated "dry-run 까지만 — … 검증 결과(+1)는 참고. 조치 A3 확인 필요" (pipeline.escalate → 닫기 타이머·닫기 전 확인),
                 점수표 없음, store_evaluation 안 보냄. revised 는 열렸든 닫혔든 outcome·note 만 고침 (PR #58 리뷰)
  clients.py     다른 에이전트 도구를 부르는 쪽. 주소는 환경변수(METRIC_MCP_URL …, .env.example), 기본 localhost
  adapters.py    다른 에이전트 응답 읽기 (extra="ignore"). evidence_data()로 data/case/Log 최상위 키 통일
  evidence.py    증거 모으기: 카드 evidence + 도구 6개 (get_burn_rate → log.get_evidence → log.get_k8s_reasons → trace → get_series → search_cases)
                 직전 장애 카드는 앞 장애 마지막 카드부터 evidence_reuse_s 안인 것을 이어받아 incident.inherited_evidence 에 · recent_signals(escalated 닫기 전 확인 재료 — get_series 중앙값·점 수, get_baseline p50, trace 코드)
                 derive_ev13(같은 callee 로 caller 2곳 이상 → EV-13 basis fan_in) · check_single_caller(12/02 #67 — 자기 구간 caller 가 1곳이면 ① 모은 증거 ② trace.get_evidence(service=<caller>) 한 번 더(캐시 키 따로, 실패해도 silent 아님)
                 ③ incident.store.trace_ev12_received 로 그 caller 의 다른 하위 구간 EV-12 를 찾고, 없으면 EV-13 basis single_caller(같은 id rca-ev13-<callee>) · 있으면 caller_slow · ② None 이면 unavailable · 장애 서비스가 caller 인 하위 구간 있으면 skipped)
                 ③ 이 있는 이유: 실환경 Trace(tempo_live) 는 카드 service = callee, get_evidence 필터도 callee 라 ② 는 caller 의 하위 구간을 못 본다 (agents/trace 는 읽기만)
  cause.py       원인 규칙 필터 — rules/cause_rules.yaml 만 읽는다. refuting_ev12_segment(12/02 #67 — network_delay 는 downstream: 장애 서비스가 caller 인 하위 구간 EV-12 가 있으면 제외, 자기 구간 지연은 하위 지연의 전파)
  planner.py     조치 후보 순서 — 점수표(원인 9 × 단계 5) data/scoreboard.json, 카탈로그 levels·implemented_first 로 제외
  gate.py        안전 게이트 5단계 (단계 → 영향 대체 규칙 → dry-run → 반복 제한 → 정책). data/gate_decisions.jsonl
                 게이트 2 가 보는 값은 조치별 카탈로그 impact_check (기본 replicas·cpu_ratio, A3 는 [replicas] — reason "cpu_ratio 조건 제외", 안 보는 값은 None 이어도 보류 안 함)
  actuator.py    deployment_snapshot (kubectl get -o json 한 번 → replicas·cpu_limit_cores·memory_limit, 못 읽으면 None → 가정값)
                 dry_run (카탈로그 dry_run 템플릿 또는 execute + --dry-run=server, 없으면 ok None) · execute · rollback (RCA_EXECUTE=1 아니면 거부)
                 모든 kubectl 명령에 -n $RCA_NAMESPACE(기본 default) + RCA_KUBE_CONTEXT 가 있으면 --context (12/01 #59). RCA_EXECUTE=1 인데 컨텍스트 없으면 execute·rollback 거부({ok None, reason})
                 rollout_status(name, timeout_s) = kubectl rollout status --timeout (#62) · settings_line() = 서버 시작 로그 한 줄. 명령은 shlex 로 쪼개 리스트로 subprocess 에
  pipeline.py    collect → infer → plan → gate → dry-run → (RCA_EXECUTE=1 + RCA_KUBE_CONTEXT + dry-run ok True 면 execute) → (카탈로그 rollout_wait 면 rollout status 완료 대기,
                 policy rollout_timeout_s — t0 = 완료 시각, action_started_at = 실행 직전, 못 끝나면 escalated "롤아웃 미완료" 검증 안 함) → metric.start_verification(t0, action_started_at), incident 에 기록
                 검증 outcome −1 이면 server 가 actions[0].rollback_command 를 돌려 rolled_back (SPEC 8절)
                 타이머: escalated 닫기(마지막 카드 + escalated_close_s) · L1 diagnosing 만료(opened_at + diagnosing_close_s → expired) · 검증 대기 · 승인 대기
                 escalated 닫기 전 still_abnormal: 최근 escalated_recheck_window_s 를 trace.get_evidence 와 metric.get_series(p99_ms·error_rate 의 null 아닌 점 중앙값, 점 min_points 이상) vs
                 metric.get_baseline(at=opened_at) p50 (policy escalated_recheck ratio·min_abs·min_points — burn rate 는 누적이라 안 쓰고 마지막 한 점·p95 는 흔들려 중앙값끼리, 12/01 #61·#62 리뷰)
                 로 보고 아직 이상이면 "닫기 보류" + close_s 뒤 다시, 둘 다 확인 불가면 닫음(baseline 없음·점 부족 → 그 지표 확인 불가), 열린 뒤 escalated_max_open_s 넘으면 확인 없이 닫음.
                 executed_ok/action_executed = "실제 실행" 판정 한 곳
  llm.py         LLM 자리 (httpx 직접 호출, 새 라이브러리 없음). 환경변수 RCA_LLM_PROVIDER anthropic|openai|none(기본) · RCA_LLM_API_KEY · RCA_LLM_MODEL · RCA_LLM_TIMEOUT_S(30)
                 ask() 위에 pick_cause(규칙 동점 후보 안에서만, 밖이면 None) · explain(원인·조치 설명, pipeline._explain_later 가 create_task 로 뒤에서, task 는 incident.llm_task — 게이트 뒤와 원인 있는 escalated(_escalate_to_human)) · report(닫힌 뒤 markdown, get_incident.report 만)
                 report 는 pipeline.write_report 가 쓴다 — explain 을 최대 REPORT_WAIT_EXPLAIN_S=20초 기다린 뒤. server._finish(검증 카드)와 _escalated_close(cause 있을 때)가 부른다. cause None escalated·expired 는 LLM 호출 없음
                 max_tokens 는 기능별 MAX_TOKENS {pick_cause 512, explain 2048, report 2048}. 잘리면(stop_reason max_tokens) "llm 응답 잘림" 로그 + JSON 기능은 None
                 실패·타임아웃·키 없음 → None + "llm 확인 불가" 한 줄, 예외는 밖으로 안 나감. incident.llm {provider, model, picked, reason, cause_reason, action_reason}
  prompts/       pick_cause.md explain.md report.md — `## system` · `## user` 절, string.Template ($glossary = cause_rules.yaml ev_codes·causes 한글 설명)
rules/
  cause_rules.yaml  원인 9종 required/supporting/refuting(+ ev12_segment: EV-12 를 자기 구간/하위 구간으로 — network_delay·downstream_dependency) + confidence(strong_prediction: EV-17 확률 ≥ 0.7 이면 0.2)   action_catalog.yaml  조치 속성   action_policy.yaml  자동/승인
  policy.yaml       α·cooldown·approval(mode·wait_s), 타이머(verification_timeout_s·escalated_close_s·escalated_recheck_window_s·escalated_max_open_s·rediagnose_s·diagnosing_close_s·relink_s·evidence_reuse_s·rollout_timeout_s),
                    닫기 전 확인 기준(escalated_recheck: metrics·ratio·min_abs), 점수표 초기값, 게이트 2 대체 규칙 값(impact_check), dry-run <value>(action_params)
data/            (gitignore) scoreboard.json, score_history.jsonl, gate_decisions.jsonl, approvals.jsonl, incident_seq.json(마지막 INC 번호), rca.log — 테스트는 tmp_path 만 쓴다
../../common/mocks/
  mock_server.py 공통 mock 서버. 레포 루트에서 `python common/mocks/mock_server.py metric 8101` 처럼 실행
  <agent>/<tool>.json   파일 하나 = 도구 하나, 내용이 그대로 응답
tests/           pytest. 서버를 띄우지 않고 도구 함수를 직접 호출해 검증. run_scenario.py 는 mock 4개 상대로 SPEC 6절 대본
```

## 규칙

- Python 3.11+, `mcp>=1.10,<2` (FastMCP. 2.x는 FastMCP가 없어 안 됨), pydantic v2, pytest. 다른 라이브러리는 추가 전에 물어볼 것.
- MCP 도구 등록 이름에는 점이 없다. 문서의 `rca.report_evidence` = 코드의 `report_evidence`.
- 봉투는 카드(먼저 보내는 것)와 응답(돌려주는 것)에만 쓴다. 조회·명령 도구의 **입력은 인자만**.
  → `report_evidence(card: dict)`, `report_verification(card: dict)`는 봉투를 받고,
    `get_incident(incident_id, service)`와 RCA가 부르는 `metric.start_verification` 등은 인자만.
- `card`는 `dict`로 받아 `common.envelope.parse_card()`로 직접 검증한다 (거절 응답 모양을 우리가 정하기 위해).
- 모르는 필드는 오류(`unknown_field`)다. 조용히 버리지 않는다.
- 같은 `msg_id`가 두 번 오면 한 번만 처리하고 `duplicate: true`로 앞 결과를 돌려준다.
- 다른 에이전트 호출은 5초 타임아웃, 실패하면 `None`을 돌려주고 "확인 불가"로 로그만 남기고 진행한다.
  RCA는 상대 서버가 없어도 죽지 않는다.
- `observed_at` 형식 검증은 아직 하지 않는다(문자열이면 통과). 통합 뒤에 엄격하게.
- LLM 은 `rca/llm.py` 자리에서만 (11/24). 규칙이 결정하고 LLM 은 (a) 규칙이 동점으로 못 가른 후보 **안에서** 하나 고르기 (b) 원인·조치 설명 (c) 닫힌 뒤 사람용 보고서.
  사람에게 넘기는 장애(원인은 있는데 조치가 못 나간 escalated)에도 (b)·(c) 를 붙인다 — 설명이 가장 필요한 자리. 로그는 전부 `rca.logline.say` (print 금지).
  LLM 이 고른 원인은 게이트가 auto 를 줘도 실행하지 않고 승인 대기(`pipeline.LLM_PICK_HOLD`), 후보·증거가 같으면 pick_cause 답을 재사용(`incident.llm_pick_cache`) — #45 리뷰.
  `RCA_LLM_PROVIDER` 가 none(기본)이거나 키가 없으면 호출 자체가 없고 동작은 규칙만일 때와 100% 같다. 실패·타임아웃이면 규칙 결과 그대로.
  cause.py·gate.py·actuator.py 판단에 LLM 을 넣지 않는다. 새 라이브러리 없이 httpx 로 직접. 프롬프트는 `rca/prompts/*.md` (코드에 긴 문자열 금지).
- 상태는 메모리(dict)에만. DB는 다음 주.
- 커밋 메시지는 한국어로, "무엇을 왜"가 한 줄에 보이게.

## level.py 사용법 (수정 금지)

```python
from rca.level import LevelJudge
judge = LevelJudge()                     # 서비스마다 하나 (히스테리시스 때문)
j = judge.judge(
    current={"burn_rate": {"1h": 1.2, "6h": 0.8, "3d": 0.3}, "no_response": False},
    forecasts=[{"source": "metric", "horizon_min": 10, "probability": 0.78}],
)
j.level  # 0~4
```
카드에서 `burn_rate.availability` → `current.burn_rate`, `probability`+`horizon_min`+`source` → `forecasts` 항목 하나.
burn_rate가 없는 카드(Log 예측 등)는 `current={"burn_rate": {}, "no_response": False}`로.

## 완료 기준 (토요일 끝)

1. `pytest` 통과: 모르는 필드 거절 · 예측 카드로 장애 열림 · 같은 서비스 두 번째 카드는 attached · 중복 msg_id
2. `python -m rca.server` 띄우고 `tests/smoke_client.py`로 HTTP 호출 → incident_id 받음
3. mock 4개 띄우고 `clients.call("metric", "get_burn_rate", service="ts-order-service")` → fixture JSON 받음
4. mock 하나 끄고 같은 호출 → 5초 뒤 None, 서버 안 죽음
