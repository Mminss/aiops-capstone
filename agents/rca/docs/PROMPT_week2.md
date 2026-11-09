# Claude Code 2주차 지시문 (11/10~16) — 원인 추론 · 조치 후보 · 안전 게이트 · dry-run

> 통합(11/9) 끝난 뒤 붙여넣는다. 0단계는 통합에서 받은 진짜 응답이 `docs/integration-1109/`에 있을 때만.
> 단계마다 pytest 통과 → 커밋. 모르면 추측하지 말고 물어볼 것. LLM 호출·실제 kubectl 적용·DB는 이번 주도 하지 않는다.

CLAUDE.md, docs/SPEC.md, 그리고 새로 들어온 `rules/cause_rules.yaml`, `rules/action_catalog.yaml`, `rules/action_policy.yaml`을 먼저 읽어. 이번 주 목표는 "카드가 들어오면 RCA가 혼자서 원인 → 조치 후보 → 게이트 → dry-run → 검증 요청까지 돌리는 것"이고, 판단 기준은 전부 rules/ 파일에서 읽는다(코드에 숫자를 박지 말 것).

## 0. 통합 결과 반영 (있을 때만)
- `docs/integration-1109/` 안의 JSON은 11/9에 다른 에이전트가 실제로 돌려준 응답이다. `mocks/fixtures/`의 같은 도구 파일을 이걸로 교체. 모양이 SPEC.md와 다르면 **바꾸지 말고 나한테 목록으로 알려줘** (SPEC을 고칠지 상대에게 말할지는 내가 정한다).
- 거절된 카드 원문이 있으면 `tests/cards.py`에 `rejected_*()`로 추가하고, 지금 코드가 같은 이유로 거절하는지 테스트.

## 1. Trace 정리 (금요일에 못 한 것)
- `mocks/fixtures/trace/get_evidence.json`을 SPEC.md 7절 Trace 샘플 ②로 교체.
- `mocks/fixtures/trace/check_action_impact.json`, `report_feedback.json` 삭제 (Trace가 제공하지 않음). `tests/test_mocks.py`의 SPEC_TOOLS도 맞춰.
- `tests/cards.py`에 `trace_detection()` 카드 추가 — SPEC 7절 EV-12 evidence, burn_rate·probability 없음. 테스트: 열린 장애 없으면 `level 0, incident_id null`, 열린 장애 있으면 `attached: true`이고 level은 그대로.

## 2. 증거 모으기 — `rca/evidence.py`
- `collect(incident) -> EvidenceSet`: 장애에 붙은 카드들의 evidence 전부 + 필요하면 도구 호출로 보강.
- 도구 호출 순서(싼 것부터): `metric.get_burn_rate` → `log.get_evidence` → `trace.get_evidence` → `metric.get_series` → `knowledge.search_cases`. 각 응답은 `adapters.parse_response`로 읽고 evidence[]를 합친다. 실패(None)한 에이전트 이름은 `silent_agents`에 모은다.
- `knowledge.search_cases`의 `query`는 채택 증거의 `detail`을 " · "로 이어 붙인 문장. 응답 사례마다 `validation_status == "validated"`인 것만 EV-15로 넣고 `data.cause`를 보관(원인 후보 가중에 쓴다).
- `EvidenceSet.codes() -> set[str]` (ev_code가 있는 것만), `by_code(code) -> list`. ev_code가 없는 증거는 세지 않되 `uncoded` 목록에 둔다 — 몇 개가 ev_code 없이 오는지 DEVLOG에 적을 것.
- 테스트: 카드 3장(metric prediction EV-17+EV-05, log detection EV-10, trace EV-12)으로 codes()가 {EV-17, EV-05, EV-10, EV-12}; mock 하나 꺼졌을 때 silent_agents에 이름이 들어가고 나머지는 모임.

## 3. 원인 규칙 필터 — `rca/cause.py`
- `infer(evidence_set, incident) -> CauseResult` — `rules/cause_rules.yaml`만 읽는다.
- 절차: 원인 8종마다 ① refuting 코드가 하나라도 있으면 제외(이유: "반증 EV-xx") ② required가 하나라도 없으면 제외(이유: "필수 EV-xx 없음") ③ 남은 후보는 supporting 매칭 수로 점수.
- `deploy_regression`은 required EV-14가 있어도 `EV-14.data.deployed_at`이 장애 `opened_at`보다 10분 이상 앞이면 제외 (시각 조건). `resource_shortage`는 EV-12의 `data.callee`가 장애 서비스가 아니면 제외 (병목이 하위면 downstream 쪽).
- 신뢰도 = `confidence.base + per_supporting × 보강 수`, cap, `− per_silent_agent × silent_agents 수`. Knowledge 사례(EV-15)의 `data.cause`가 이 후보와 같으면 보강 1개로 더 센다.
- 결과: 1위 후보가 `min_to_act` 이상이고 2위와 `tie_margin` 이상 차이 나면 `cause`, 아니면 `cause = None, reason = "원인 불명" | "신뢰도 부족"`. 제외된 후보와 이유 전부를 `rejected[]`에 남긴다 — 평가 레코드의 `refuted_causes`가 된다.
- 테스트(최소 6개): 메모리 누수 시나리오(EV-05+EV-17+EV-15 memory_leak) → memory_leak, confidence ≥ 0.8 / EV-03 추가 → memory_leak 제외(반증) / 필수 없음 → 후보 0 → 원인 불명 / silent 2개 → 0.2 감점 / 1·2위 근접 → 원인 불명 / deploy_regression 시각 조건.

## 4. 조치 후보 순서 — `rca/planner.py`
- 점수표: 원인 8 × 단계 5 = 40칸, 각 칸은 `{action_id: score}` dict. 초기값은 `action_catalog.yaml causes.<cause>.main_actions` 순서대로 1.0, 0.8, 0.6 … (0.2씩 감소). 메모리 dict + `data/scoreboard.json`에 저장/로드 (없으면 초기화).
- `plan(cause, level) -> list[ActionCandidate]`: 그 칸의 조치를 점수순으로. 단 ① `implemented_first`에 없는 조치 제외 ② 카탈로그 `levels`에 현재 단계가 없으면 제외. 제외 이유도 남긴다.
- `update(cause, level, action_id, reward)`: `score = (1-α)·score + α·reward`, α는 `rules/policy.yaml`의 `alpha`(기본 0.3) — 파일이 없으면 만들고 `alpha: 0.3`, `cooldown_s: 300`, `approval_wait_s: 600`을 넣어. 갱신 이력은 `data/score_history.jsonl`에 한 줄씩. **이번 주엔 update를 부르는 코드는 없다**, 함수와 테스트만.
- 테스트: memory_leak Level 2 → [A3, A11]? 아니다 — main_actions 순서 [A11, A7, A3]에서 A7은 levels [3,4]라 제외 → [A11, A3] 순. update 한 번 뒤 순서 바뀌는지.

## 5. 안전 게이트 — `rca/gate.py`
- `check(incident, cause_result, candidate, state) -> GateDecision` 5단계, 순서대로. 하나라도 막히면 거기서 멈추고 어느 게이트가 왜 막았는지 기록.
  1. 단계 허용: 카탈로그 levels (planner에서 이미 걸렀지만 다시 확인)
  2. 영향 검토: **Trace 도구가 없으므로 RCA 대체 규칙** — `state.replicas ≥ 2`이고 `state.cpu_ratio < 0.6`이면 통과, 아니면 보류. state는 `metric.get_series(cpu_cores)` 마지막 값 / 없으면 `insufficient_data`로 보류. 코드 주석에 "2차에 trace.check_action_impact로 교체" 명시.
  3. dry-run: `actuator.dry_run(candidate)` 결과 ok면 통과
  4. 반복 제한: 같은 서비스·같은 조치가 10분 안에 3번째면 승인 필요 (`action_policy.yaml global_rules.repeat_limit`)
  5. 정책: `action_policy.yaml`의 `global_rules` 위에서부터 → `actions.<id>.auto_if` 조건 전부 만족하면 `auto`, 아니면 `defaults.otherwise`. 조건 키(`reversible`, `min_confidence`, `replicas_gte`, `stateless`, `level_gte`, `schema_changed`, `kill_switch_on`, `level_in_catalog_levels`)는 **비교만** 한다 — 값은 catalog·incident·state에서 가져온다. 모르는 값(stateless, schema_changed)은 `state`에 없으면 False로 보고 승인 필요 쪽으로.
- 모든 판정을 `data/gate_decisions.jsonl`에 기록 (incident_id, action_id, gate, result, reason, at).
- 테스트: A3 memory_leak L2 confidence 0.87 replicas 3 cpu 0.41 → auto / confidence 0.7 → require_approval / cpu 0.8 → 게이트 2 보류 / 같은 조치 3번째 → require_approval / kill_switch_on → block.

## 6. 액추에이터 dry-run — `rca/actuator.py`
- `dry_run(candidate, target) -> {ok, command, output}`: 카탈로그 `execute` 템플릿의 `<name>`, `<value>` 등을 채워 `kubectl ... --dry-run=server`로 `subprocess.run`. `kubectl`이 없거나 클러스터가 없으면 `ok: None, output: "kubectl 없음"`으로 돌려주고 게이트 3은 **경고로 통과**(이번 주 개발 환경엔 클러스터가 없다).
- 실제 실행 함수 `execute()`는 만들되 환경변수 `RCA_EXECUTE=1`이 아니면 무조건 거부하고 로그만. 기본은 거부.
- 테스트: 템플릿 채우기, kubectl 없을 때 None.

## 7. 파이프라인 — `rca/pipeline.py` + server.py 연결
- `run(incident_id)`: evidence.collect → cause.infer → planner.plan → 후보마다 gate.check → 첫 `auto` 후보를 actuator.dry_run → `metric.start_verification(incident_id, service, action_id, t0)` 호출 → incident에 `cause, confidence, action_plan[], gate_decisions[], status` 기록. 원인 불명이거나 auto 후보가 없으면 `status = escalated` (사람에게).
- server.py `report_evidence`에서: 장애가 **새로 열리거나 단계가 올라갈 때만** `asyncio.create_task(pipeline.run(...))`. 같은 장애에 카드가 붙기만 하면 돌리지 않는다. 실행 중이면 또 돌리지 않는다(incident에 `pipeline_running` 플래그).
- 응답은 기존대로 즉시(1초 안) 돌려주고, 파이프라인은 뒤에서. `get_incident`가 결과(cause, actions, status)를 돌려주도록 채운다.
- 상태 전이: received → diagnosing(파이프라인 시작) → planned(후보 있음) → executing(dry-run) → verifying(start_verification 보냄) / escalated.
- `tests/run_scenario.py`: mock 4개 상대로 SPEC 6절 대본을 순서대로 보내는 스크립트. 끝에 `get_incident`로 cause == memory_leak, actions[0] == A3 또는 A11, status == verifying 확인하고 요약 출력.

## 8. 마무리
- `docs/DEVLOG.md`에 2주차 항목: 시킨 것 / 결과(run_scenario 출력 붙이기) / 부족했던 점 / 고친 방법. `cause_rules.yaml`의 1차 조정(memory_leak 필수 완화)과 ev_code 없이 온 증거 수를 꼭 적을 것.
- CLAUDE.md 구조 목록에 새 파일들 추가. README에 `run_scenario.py` 돌리는 법.

하지 말 것: LLM 호출, `kubectl` 실제 적용(`--dry-run=server` 없이 실행 금지), DB, level.py 수정, rules/ 파일의 값을 코드에 복사. 모르면 물어볼 것.
