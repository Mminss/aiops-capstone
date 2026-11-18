# RCA 연동 규격 요약 (연동 명세 v1, 11/6 저녁 Trace 명세 반영) — 코드의 기준 문서

전체 문서는 상위 폴더의 `RCA_에이전트_연동명세_v1.pdf`. 이 파일은 코드에 필요한 부분만 옮긴 것.
[확정] 팀 합의 · [제안] RCA 제안(합의 전) · [대기] 상대 명세 없음. 코드는 [제안]도 그대로 구현한다.

## 1. 봉투 (카드·응답에 쓰는 메시지 형식)

| 필드 | 형식 | 비고 |
|---|---|---|
| msg_id | str, 전역 유일 | 같은 값 두 번 오면 한 번만 처리 |
| reply_to | str \| null | 응답이면 요청의 msg_id |
| type | `detection` `prediction` `evidence` `request` `none` `verification` | 응답은 `none` |
| source | `metric` `log` `trace` `knowledge` `rca` | 이 다섯만 |
| incident_id | `INC-YYYYMMDD-NNN` \| null | RCA가 발급. 첫 카드는 null |
| service | str | 예 `ts-order-service` |
| observed_at | ISO 8601 UTC 밀리초 `2026-11-09T05:20:00.000Z` | 지금은 문자열이면 통과 |
| basis | str \| null | `pattern` `case` 등 |
| horizon_min | int \| null | 예측 구간(분) |
| probability | 0~1 \| null | 예측 확률 |
| burn_rate | `{availability: {1h, 6h, 3d}, latency?: {...}}` \| null | 배수. [제안] 봉투에 추가 |
| context | dict | 자유 |
| evidence | list[Evidence] | 아래 |
| hypothesis, recommendation | 항상 null 허용 | RCA는 읽지 않음 |

**Evidence** = `{id, ev_code?, detail, data}`
- `id`: `met-ev-516` `log-ev-77` `kn-ev-1` 형식. 같은 장애 안에서 유일해야 함
- `ev_code`: `EV-01`~`EV-18` 또는 null
- `detail`: 사람용 한 줄 (문자열)
- `data`: 구조화 값 객체 [제안]. Log `{template_id, count, baseline}`, Metric `{metric, value, baseline}`, Knowledge `{knowledge_id, past_incident_id, validation_status, cause, refuted_causes, action_id, outcome, recovery_s, template_ids, context_match}`

**모르는 필드 = 오류.** pydantic `extra="forbid"`.

## 2. RCA가 제공하는 도구 (서버 :8105, 경로 /mcp)

### report_evidence(card: 봉투) — Metric·Log·Trace가 부름, type ∈ detection·prediction·evidence
처리: 검증 → msg_id 중복 확인 → 단계 판정(level.py) → 같은 서비스에 열린 장애 있으면 붙이고, 없고 Level≥1이면 새로 열고, Level 0이면 보관만.
```json
{ "accepted": true, "msg_id": "rca-res-20261109-052100-1", "reply_to": "met-20261109-052100-ts-order",
  "incident_id": "INC-20261109-001", "service": "ts-order-service", "level": 2, "attached": false }
```
Level 0: `"incident_id": null, "level": 0, "attached": false, "note": "kept_as_supporting_evidence_600s"`

### report_verification(card: 봉투) — Metric이 부름, type = verification
`context`에 `action_id, t0, outcome(+1/0/−1), decided_at_s, confidence, method, revised, before, after, side_effect`.
응답 `{accepted: true, reply_to}`. 모르는 incident_id → `unknown_incident`. `outcome`이 +1/0/−1이 아니면 `invalid_envelope`(field `context.outcome`).

처리 (11/17): `context.outcome`으로 장애를 **닫는다** — 세 경우 모두 `closed_at`을 채운다.

| outcome | status | note |
|---|---|---|
| +1 | `resolved` | null |
| 0 | `escalated` | `조치 효과 없음 — 사람 확인` |
| −1 | `escalated` | `악화 — 수동 롤백 필요` |

닫힌 뒤 뒤에서(응답은 기다리지 않음) ① 점수표 `planner.update(cause, level, action_id, reward=outcome)` (1차는 reward = outcome 그대로)
② `knowledge.store_evaluation`(3절 payload). ②가 실패하면 "확인 불가"로 남기고 장애는 닫힌 채로 (`evaluation: null`).
닫힌 장애에는 같은 서비스의 다음 카드가 붙지 않는다 → 새 INC. 이미 닫힌 장애에 검증 카드가 오면 기록만 하고 `note: "already_closed (…)"`.
`metric.start_verification` 뒤 `rules/policy.yaml verification_timeout_s`(180초) 안에 검증 카드가 안 오면 `escalated` note `검증 응답 없음` + 닫음
(store_evaluation은 보내지 않는다).

### get_incident(incident_id?: str, service?: str) — 인자만
```json
{ "found": true, "incident_id": "INC-20261109-001", "service": "ts-order-service", "status": "diagnosing",
  "level": 2, "cause": null, "confidence": null, "actions": [], "opened_at": "...", "closed_at": null,
  "symptom": null, "outcome": null, "evaluation": null }
```
status 값: `received diagnosing planned awaiting_approval executing verifying resolved rolled_back escalated`
11/17 추가 필드: `symptom`(진단 때 search_cases에 보낸 query 문장) · `outcome`(검증 카드 값) · `evaluation`(store_evaluation 응답, 확인 불가면 null)
· `actions[].target`(dry-run에 채운 값. A3면 `{value, current_memory, assumed}`) · `actions[].parameters`(start_verification에 보낸 것).
service로 조회하면 열린 장애, 없으면 가장 최근 것.

### 거절 응답 (세 도구 공통)
```json
{ "accepted": false, "msg_id": "rca-res-20261109-052200-1", "reply_to": "met-...",
  "error": { "code": "unknown_field", "field": "severity", "message": "..." } }
```
code: `invalid_envelope`(형식) · `unknown_field` · `unknown_incident` · 중복은 거절 아님 → `{accepted: true, duplicate: true}`

## 3. RCA가 부르는 도구 (입력은 인자만, 응답은 봉투 또는 단순 dict)

| 에이전트 :포트 | 도구 | 입력(인자) | 응답 요점 | 상태 |
|---|---|---|---|---|
| metric :8101 | get_burn_rate | service | burn_rate | 확정 |
| metric | get_series | service, metric, from, to | 시계열 | 확정 |
| metric | start_verification | incident_id, service, action_id, target(`deployment/<service>`), parameters(A3 `{memory: "3072Mi"}` — dry-run에 쓴 값), t0, affected_services(`[service]` + Trace EV-12 `data.callee`, 중복 제거), level | `{accepted, max_wait_s: 120}` | 제안 |
| log :8102 | get_evidence | incident_id, service, from, to | evidence[] (template_id·원문·count·baseline) | 확정 |
| log | get_templates | template_ids | 원문 사전 | 확정 |
| log | get_k8s_reasons | service, from, to | OOMKilled 등 | 동의 |
| trace :8103 | get_evidence | service, incident_id, from, to, top_n? (창은 [from,to)) | 봉투. evidence[] = EV-12 상위 N개(p95 비율 큰 edge부터), 없으면 `[]`, context.status | 확정 |
| trace | check_action_impact | **Trace 명세에 없음 — 1차에는 호출하지 않는다.** RCA 대체 규칙(남은 replica CPU < 60%, 하위 서비스 EV-12 없음)으로 안전 게이트 2번을 통과시킨다 | — | 2차 요청 |
| trace | report_feedback | Trace 명세에 없음 — 1차에는 호출하지 않는다 | — | 제안·이후 |
| knowledge :8104 | search_cases | service, incident_id, query, version?, config_version? | 봉투, evidence[] 최대 3건 (data에 사례) | 확정 |
| knowledge | store_evaluation | 아래 | `{accepted, knowledge_id}` | 확정 |

**store_evaluation 입력** (Knowledge 필수 7 + RCA 추가 + `symptom`):
```json
{ "incident_id": "INC-20261109-001", "service": "ts-order-service",
  "opened_at": "...", "resolved_at": "...", "cause": "memory_leak", "action_id": "A3", "outcome": 1,
  "confidence": 0.87, "recovery_s": 95, "refuted_causes": ["resource_shortage"],
  "actions": [ { "action_id": "A3", "t0": "...", "outcome": 1, "reward": 1, "side_effect": false } ],
  "evidence_refs": [ { "source": "log", "evidence_id": "log-ev-77", "usage": "selected", "template_id": "T0042" } ],
  "version": null, "ground_truth_cause": null,
  "symptom": "OutOfMemory 경고 증가 (전조 패턴) · 10분 안 SLO 위반 예측 (확률 0.78) · mem_mib 412MiB → 810MiB, 20분간 우상향 · …" }
```
- 필수 7 = `incident_id service opened_at resolved_at cause action_id outcome`. `resolved_at` = 장애 `closed_at`.
- `symptom`: 진단 때 `knowledge.search_cases`에 보낸 `query` 문장과 **같은 것** (증거 detail을 ` · `로 이은 것). Knowledge가 사례 검색과 평가를 같은 문장으로 잇기 위해.
- `actions[].side_effect`: 검증 카드 `context.side_effect` 값 그대로 (목록이든 null이든). `actions[].reward`: 1차는 outcome 그대로 (보상 공식은 튜닝 주).
- `recovery_s`: 검증 카드 `decided_at_s`, 없으면 t0 → closed_at 초. `version`·`ground_truth_cause`: 1차엔 null.
타임아웃: 기본 5초, 상한 10초, 1회 재시도. 초과·실패 → None, "확인 불가"로 기록하고 진행.

## 4. 단계 판정 입력 (level.py)
- Metric detection/burn_rate: `burn_rate.availability` → 1h ≥ 14.4 → L3, 6h ≥ 6 → L2, 3d ≥ 1 → L1
- 예측: probability ≥ 0.6 and horizon ≤ 10 → L2, ≤ 20 → L1. Log 예측은 L1까지. Trace 예측은 안 씀.
- burn_rate가 availability·latency 두 벌이면 나쁜 쪽(값이 큰 쪽).

## 5. 값 목록
- 원인 코드: `resource_shortage memory_leak deploy_regression downstream_dependency connection_pool_exhaustion node_issue abnormal_traffic config_error`
- 1차 액션: `A1` 스케일 아웃 · `A3` 메모리 한도 상향 · `A6` 파드 재시작 · `A7` 롤링 재시작 · `A11` 롤백 · `A12` 배포 중단
- 검증 outcome: `+1` 성공 · `0` 실패 · `-1` 악화

## 6. 11/9 통합 대본 (RCA 줄만)
T+1m Log 예측 카드 → L1, INC 발급 · T+2m Metric 예측 카드 → attached, L2 · T+2m RCA → metric.get_burn_rate, get_series, log.get_evidence · T+2m knowledge.search_cases(query=증상 문장) · T+3m trace.check_action_impact(A3) → 없으면 대체 규칙 · dry-run · metric.start_verification · T+5m report_verification 수신(outcome +1) → **resolved**, closed_at · 뒤에서 점수표 갱신 + knowledge.store_evaluation(symptom = 같은 증상 문장) → get_incident `evaluation`에 응답

## 7. mock 응답 샘플 (fixtures에 넣을 것)
다른 팀 명세의 샘플 JSON을 그대로 쓴다. 상위 폴더의 `Metric_에이전트_연동명세_v1.pdf`, `Log_에이전트_연동명세_v1.pdf`, Knowledge 명세 5절, Trace 명세 6절(11/6, 상위 폴더에 PDF 있음).

### Trace (명세 v1 6절)
`trace/get_evidence.json` — 정상(사례 없음) 응답. 샘플 ②:
```json
{ "msg_id":"tr-res-INC-20261106-003-1", "reply_to":"rca-req-INC-20261106-003-4",
  "type":"none", "source":"trace", "incident_id":"INC-20261106-003",
  "service":"ts-order-service", "observed_at":"2026-11-06T05:20:01.120Z",
  "basis":null, "context":{"status":"normal"}, "evidence":[] }
```
이상일 때 evidence 항목은 샘플 ①의 EV-12 모양 (detection 카드와 같은 evidence 형식):
```json
{ "id": "tr-ev-17", "ev_code": "EV-12",
  "detail": "ts-order-service -> ts-payment-service p95 latency 증가",
  "data": { "caller":"ts-order-service", "callee":"ts-payment-service",
    "p95_ms":620, "p99_ms":870, "error_span_count":3, "sample_count":134,
    "baseline":{"p95_ms":85,"p99_ms":130,"median_ms":52,"mad_ms":11,"source":"static_config"},
    "window":{"from":"2026-11-06T05:19:00.000Z","to":"2026-11-06T05:20:00.000Z"},
    "representative_trace_id":"4bf92f3577b34da6a3ce929d0e0e4736",
    "metric_context":{"cpu_cores":1.72,"mem_mib":810,"job_type":"service"} } }
```
`trace/check_action_impact.json`, `trace/report_feedback.json`은 **지운다** (Trace가 제공하지 않음). clients.py에서 부르는 코드가 있으면 1차에는 호출하지 않도록.

### Trace가 RCA에 보내는 카드 (tests/cards.py에 추가할 것)
Trace detection 카드 = 위 EV-12 evidence를 담은 봉투, type `detection`, burn_rate·probability 없음 → level.py는 0을 돌려준다.
RCA 처리: 열린 장애가 있으면 attached, 없으면 Level 0 보관(note). 단계는 올리지 않는다.
Trace는 **이미 `data` 객체·`tr-ev-n` 지속 증가·같은 msg_id 재시도**를 쓴다 (1절 제안과 동일).
