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

**다시 돌리기 (12/01, 팀장 리뷰)**: 새로 열렸거나 단계가 오르면 파이프라인을 다시 돌린다 (`awaiting_approval`·`executing`·`verifying` 중엔 카드만 붙는다). 단 **실제로 적용된 조치가 있는 열린 장애**
(`actions[0].executed.ok` true — 롤아웃 미완료 · `start_verification` 확인 불가 · 검증 응답 없음으로 열린 `escalated`)는 단계가 올라도 다시 돌리지 않는다 — 다시 돌면 A3가 한 번 더 자동 실행되고(한도가 또 1.5배,
롤아웃 대기 600초면 게이트 4의 10분 반복 창에서도 빠질 수 있다) `actions`가 새 조치로 바뀌어 처음 값의 `rollback_command`가 사라진다. 카드는 붙고 닫기 타이머만 다시 건다,
로그 `재실행 안 함 — 이미 적용된 조치 A3 있음, 사람 확인 필요`. dry-run까지만인 장애(적용 없음 — `executed` null·`ok` null)와 "실행 실패"(`ok` false)는 지금처럼 다시 돈다.
**조치 기록은 덮어쓰지 않는다 (12/02, #68)**: 다시 돌아 `actions`가 새로 정해질 때 앞 바퀴의 `actions`는 버리지 않고 `action_history`에 `{…조치 그대로(rollback_command 포함), superseded_at}`으로 쌓는다
(`get_incident.action_history`, 로그 `앞 조치 A3 를 action_history 에 보존 (누적 1개) — 다시 진단`). 이번 바퀴가 조치 없이 끝나도(승인 거절·후보 없음) 앞 기록은 남는다.

### report_verification(card: 봉투) — Metric이 부름, type = verification
`context`에 `action_id, t0, outcome(+1/0/−1), decided_at_s, confidence, method, revised, before, after, side_effect`.
응답 `{accepted: true, reply_to}`. 모르는 incident_id → `unknown_incident`. `outcome`이 +1/0/−1이 아니면 `invalid_envelope`(field `context.outcome`).

처리 (11/17): `context.outcome`으로 장애를 **닫는다** — 세 경우 모두 `closed_at`을 채운다. 아래 표는 **조치가 실제로 적용됐을 때**(`actions[0].executed.ok` true — 11/30).

| outcome | status | note |
|---|---|---|
| +1 | `resolved` | null |
| 0 | `escalated` | `조치 효과 없음 — 사람 확인` |
| −1 (`RCA_EXECUTE=1`이고 카탈로그 `rollback_cmd`가 있으면) | 롤백 실행 → `rolled_back` (롤백 실패면 `escalated`) | null / `롤백 실패: …` |
| −1 (그 밖에: 검증 시점에 RCA_EXECUTE 없음, A11처럼 rollback_cmd 없음) | `escalated` | `악화 — 수동 롤백 필요` |

−1 롤백은 뒤에서 돈다(kubectl subprocess, to_thread). 도는 동안 `status: executing`, `note: 악화 — 롤백 실행 중`, `closed_at: null`이고 끝나면 닫힌다.
롤백 결과는 `actions[0].rolled_back = {ok, command, output, at}`. 8절 참고.

닫힌 뒤 뒤에서(응답은 기다리지 않음) ① 보상 계산 `reward.compute`(9절) → 점수표 `planner.update(cause, level, action_id, reward)` → `actions[0].reward = {reward, terms}`
② `knowledge.store_evaluation`(3절 payload, `executed: true`). ②가 실패하면 "확인 불가"로 남기고 장애는 닫힌 채로 (`evaluation: null`).

**실제 실행이 아닌 장애 (11/30, #51)**: "실제 실행" = `(actions[0].get("executed") or {}).get("ok") is True` (`pipeline.executed_ok` 한 곳 — dry-run까지면 `executed`가 null,
가정값 때문에 안 돌렸으면 `{ok: null, reason}`, 실패면 `ok false`: 전부 아님). 11/29 서버는 `RCA_EXECUTE`가 꺼져 A3가 dry-run이었는데 +1로 `resolved`·점수표 갱신·Knowledge validated 저장까지 갔다 — 바뀐 것이 없으니 틀린 기록.
이제 실제 실행이 아닌 장애에 검증 카드가 오면 **닫지 않고** outcome 과 **무관하게** `escalated`로 둔다(PR #58 리뷰 — `pipeline.escalate` 경유라 아래 `escalated_close_s` 닫기 타이머와 닫기 전 확인을 그대로 탄다. 바로 닫으면 "열림 → dry-run → 검증 → 닫힘 → 다음 카드에 새 INC"가 반복된다).
note `dry-run 까지만 — 실제 적용 안 됨. 검증 결과(+1)는 참고. 조치 A3 확인 필요` (가정값이면 `… 실제 적용 안 됨(가정값 있음 — 실행 안 함: memory_limit). …`). `outcome`은 참고로만 남고(`get_incident.outcome`), 검증 대기 타이머는 취소, 보상·점수표 갱신이 없다(`actions[0].reward` 없음, `score_history.jsonl`에도 안 씀).
`store_evaluation`은 **보내지 않는다** (열린 장애라 `resolved_at`이 없어 Knowledge가 `missing_field`로 거절하고, 보내도 #56이 저장하지 않는다) — 로그 `store_evaluation 안 보냄 — 실제 실행 아님`, `evaluation: null`. 그 사이 같은 서비스 카드는 이 장애에 붙는다(닫기 타이머 다시).
타이머로 닫힐 때(원인 있음)의 LLM 보고서는 `_escalated_close` 경로 그대로. 정정(`revised`) 카드는 열려 있든 닫혔든 `outcome`·note(`정정 — dry-run 까지만 …`)만 고친다 — 닫지도 다시 열지도 않는다 (응답 note `revised (dry-run 참고 — outcome −1, 열림|닫힘 그대로)`; 정정이 아닌 두 번째 카드는 `already_escalated (…, dry-run 참고)` / `already_closed (…, dry-run 참고)`).
실제 실행된 장애는 위 표 그대로(`store_evaluation` `executed: true`). dry-run 뒤 `start_verification`을 보내 검증 카드를 기다리는 것 자체는 바꾸지 않았다. CI scenario job(kubectl 없음)과 `run_scenario.py`는 dry-run이라 기대값이 "열린 `escalated`, `closed_at` null, `evaluation` null".
닫힌 장애에는 같은 서비스의 다음 카드가 붙지 않는다 → 새 INC. 이미 닫힌 장애에 검증 카드가 오면 기록만 하고 `note: "already_closed (…)"`.
`metric.start_verification` 뒤 `rules/policy.yaml verification_timeout_s`(180초) 안에 검증 카드가 안 오면 `escalated` note `검증 응답 없음` + 닫음
(store_evaluation은 보내지 않는다). 단 조치가 **실제로 적용됐으면**(12/01, 팀장 리뷰) 닫지 않고 **열린** `escalated` note `검증 응답 없음 (180초) — 적용된 조치 A3 확인 필요`
(`escalated_close_s` 타이머·닫기 전 확인을 탄다) — 닫아 버리면 같은 서비스의 다음 카드가 새 INC를 열어 조치를 또 실행할 수 있다. 열린 채라 위 "다시 돌리기" 규칙으로 재실행도 막힌다.

**정정 카드 (11/19, #12)**: 닫힌 장애에 `context.revised: true` 검증 카드가 오면 Metric의 정정으로 본다.

| revised outcome | 처리 | 응답 note |
|---|---|---|
| −1, 조치가 실제 적용됐고(`executed.ok true`) 아직 안 되돌림 + `RCA_EXECUTE=1` + rollback_command | 롤백 실행 → `rolled_back` (실패면 `escalated` "롤백 실패") | `revised (<이전 status> → rolling back)` |
| −1, 그 밖에 | `escalated` note `정정 — 악화, 수동 롤백 필요` | `revised (<이전> → escalated)` |
| 0 | `escalated` note `정정 — 조치 효과 없음` | `revised (<이전> → escalated)` |
| +1 | 기록만 (상태·closed_at 그대로) | `already_closed (…)` |
| 실제 실행이 아닌 장애 (11/30), outcome 무관 | 닫지도 다시 열지도 않고 `outcome`·note `정정 — dry-run 까지만 — … 검증 결과(−1)는 참고. 조치 A3 확인 필요`만, 점수표·`store_evaluation` 없음 | `revised (dry-run 참고 — outcome −1, 열림\|닫힘 그대로)` |

−1·0 은 `closed_at`을 지금으로 다시 채우고 뒤에서 점수표를 정정 reward로 한 번 더 갱신 + `knowledge.store_evaluation`을 **같은 incident_id**로 다시 보낸다 (Knowledge가 upsert).
열린(verifying) 장애에 온 `revised: true`는 보통 검증 카드와 같다.

**파이프라인 escalated 의 닫힘 (11/19, #12)**: 원인 없음(L2+)·후보 없음·auto 후보 없음·승인 거절/시간 초과 뒤 남은 후보 없음·실행 실패·start_verification 확인 불가·파이프라인 실패로 `escalated`가 되면
그 자리에서 닫지 않고(사람이 볼 시간) **마지막 카드**에서 `policy.yaml escalated_close_s`(600초) 조용하면 `closed_at`을 채운다 (note 유지, store_evaluation 없음). 그 뒤 같은 서비스 카드는 새 INC.
카드가 붙을 때마다 닫기 타이머를 다시 건다 (11/26 — 고정 600초라 카드가 계속 오는 장애가 auth 4건·route 5건으로 쪼개졌던 문제).
그 안에 카드가 와서 파이프라인이 다시 돌면 타이머는 취소하고, 다시 `escalated`가 되면 같은 기준(마지막 카드)으로 다시 건다 — 아래 재진단이 닫힘을 미루지 않는다.

**닫기 전 확인 (11/30, #51 2번 · 12/01, #61)**: 장애가 이어지는 동안에는 카드가 잘 오지 않는다 (Metric은 같은 예측을 10분 안에 다시 안 보내고 Trace는 지연 시작 때만 카드를 만든다) — 11/29 route 지연 중 INC-007(network_delay 0.8)이
"마지막 카드 뒤 600초"로 닫히고 이어 열린 INC-008·009는 원인 불명이었다. 이제 닫기 타이머가 끝나면 바로 닫지 않고 **최근 구간**(`policy.yaml escalated_recheck_window_s`, 300초)을 본다:
- `trace.get_evidence`(`from`=now−300초, `to`=now)에 `ev_code` 증거가 있으면 이상.
- Metric 쪽 (12/01, #61 — 전에는 `get_burn_rate`의 1h·6h 단계였는데 1h 소진율은 지난 1시간 **누적**이라 회복 뒤에도 최대 1시간 높게 남아 12/01 auth·route가 최대 시간 3600초까지 "닫기 보류"였다. burn rate는 이 확인에서 더는 쓰지 않는다):
  `metric.get_series(service, [p99_ms, error_rate], from=now−300초, to=now, step_s=5)`의 지표별 null 아닌 점들의 **중앙값**(점이 `min_points`(12 — step 5초로 1분치, 점 하나가 Metric의 60초 창 값이라 그 아래면 한 점짜리 중앙값)보다 적으면 그 지표는 확인 불가)을
  `metric.get_baseline(service, at=장애 opened_at, incident_id)`의 평소 **p50**과 비교한다. 이상 = 최근 중앙값 ≥ p50 × `ratio`(2.0) **이고** 최근 중앙값 − p50 ≥ `min_abs`(p99_ms 100ms · error_rate 0.01) — 지표·최소 점 수·배수·최소 차이는 `policy.yaml escalated_recheck`(값을 고른 이유는 주석).
  (#62 리뷰 — 처음 구현은 마지막 한 점 vs p95 × 1.5 였다. 한 점은 흔들려서 정상인데 보류되거나 장애 중 한 점만 잠깐 정상이면 닫혔고, p95는 평소에도 5%는 넘는 값인 데다 baseline 기준 기간(at 30분 전부터 앞 6시간, `common/policy.yaml baseline`)에 같은 서비스의 앞 장애가 섞이면 p95가 같이 올라 아직 이상한데 정상으로 봤다.
  중앙값끼리 비교하면 앞 장애가 기준 기간의 절반을 넘지 않는 한 p50은 그대로다. ratio는 p50 기준에 맞춰 2.0 — p99_ms는 정상일 때도 점마다 중앙값 위아래로 흔들려 상위 5%가 중앙값의 1.3~1.8배쯤이라 2배면 흔들림 밖.)
  `get_series`·`get_baseline` 중 하나라도 실패(None)거나 그 지표의 p50이 null이면 그 지표는 **확인 불가**(이상으로 세지 않음) — Metric 쪽 전체가 확인 불가면 Trace만으로 판단(로그 `닫기 전 확인 metric 확인 불가 (metric.get_baseline 응답 없음) — trace 만으로 판단`).
  로그에 최근 중앙값·점 개수·p50·기준이 남는다: `닫기 전 확인 metric (최근 300초 중앙값, 점 12개 이상, 평소 p50 ×2 이고 +min_abs 이상이면 이상): p99_ms 최근 중앙값 420 (점 60개) / 평소 p50 80 (기준 ≥ 180) 이상 · error_rate 최근 중앙값 0 (점 60개) / 평소 p50 0 (기준 ≥ 0.01) 정상` / `p99_ms 확인 불가 (최근 점 3개 < 최소 12개)`.

이상이면 닫지 않고 `escalated_close_s` 뒤 다시 확인 — 로그 `닫기 보류 — 아직 이상: trace 최근 300초 증거 EV-12 (600초 뒤 다시 확인)` / `… p99_ms 최근 중앙값 420 (점 60개) ≥ 평소 p50 80 × 2 (+100 이상) …`. 보류 시각은 닫기 타이머 기준에 마지막 카드와 함께 들어가(`close_held_at`) 재진단으로 다시 `escalated`가 돼도 바로 확인을 돌지 않는다.
Metric·Trace가 **모두** 확인 불가면 지금처럼 닫는다 (`닫기 전 확인 불가`). 열린 뒤(`opened_at`) `escalated_max_open_s`(3600초)를 넘으면 아직 이상이어도 확인 없이 닫는다 (끝없이 열려 있지 않게). `escalated_recheck_window_s: null`이면 확인 자체가 없다(11/29 동작).
닫힘 로그는 `escalated 닫음 (마지막 카드 뒤 600초 경과 · 최근 300초 정상)` / `(… · 열린 뒤 3601초 ≥ 최대 3600초, 확인 없이 닫음)`.

**원인 불명 장애의 재진단 · 만료 (11/26)**: 원인이 없는 채 열려 있는 장애(`diagnosing`, 또는 `escalated`인데 `cause: null`)는 `policy.yaml rediagnose_s`(120초) 뒤
파이프라인(수집 → 진단 → 계획 → 게이트)을 다시 돈다 — 반복. Metric 예측 카드가 10분에 한 장만 오므로(#38) 카드만 기다리면 Log·Trace가 뒤에 내놓은 증거(타임아웃 로그 등)를 못 보기 때문.
단계가 안 오른 카드가 붙을 때도 직전 실행에서 60초 지났으면 바로 다시 돈다. 재진단으로 원인이 나오면 정상 흐름(계획·게이트·실행). 겹쳐 돌지 않는다(pipeline_running·rerun).
L1 `diagnosing`("원인 불명 — 추가 증거 대기" · "조치 가능 단계 대기")은 열린 뒤 `policy.yaml diagnosing_close_s`(1800초) 안에 조치 단계로 못 가면
`status: expired`, note `예측 뒤 추가 증거 없음 (1800초)`로 닫는다 (store_evaluation 없음). 그 뒤 같은 서비스 카드는 새 INC.

**직전 장애 연결 (11/26)**: 새 장애가 열릴 때 같은 서비스의 직전 장애가 `policy.yaml relink_s`(600초) 안에 닫혔으면 `previous_incident_id`에 그 id를 둔다 (`get_incident`에 보임, 아니면 null).
(11/29) 앞 장애의 **카드 증거를 이어받는다**: 진단 때 앞 장애의 카드 중 RCA가 받은 시각이 **앞 장애의 마지막 카드**(`last_card_at`)부터 `policy.yaml evidence_reuse_s`(600초) 안인 것의 evidence를 함께 본다 (같은 증거 id는 한 번만). 더 오래된 카드는 안 본다 — 11/26 route INC-005가 "필수 EV-12 없음"으로 되돌아가던 문제.
(11/30, #51) 기준을 "지금부터 600초"에서 "앞 장애의 마지막 카드부터 600초"로 — `escalated_close_s`도 600이라 앞 장애가 닫힌 시점에는 카드가 전부 범위 밖이었다(INC-008·009 원인 불명). 이어받은 증거는 `get_incident.inherited_evidence`
`[{source, evidence_id, ev_code, msg_id, from_incident}]`와 로그 `직전 장애 INC-… 카드 3장의 증거를 이어받는다 (앞 장애 마지막 카드 기준 600초 안): 3개 EV-01, EV-12`에. 원인 이름은 복사하지 않는다 — 증거만 이어받고 판정은 규칙이 (route 지연이면 EV-12 두 장 + EV-01로 `network_delay` 0.8을 다시 낸다).

**증거 재사용 (11/29)**: 재진단마다 도구 6개를 다시 부르는데 한 번 실패(5초 타임아웃 → None)하면 직전에 받은 증거까지 사라졌다. 이제 도구별 **마지막 성공 응답**을 장애 안에 두고(`evidence_cache`, `get_incident`에는 안 보임),
이번 호출이 None이면 그 응답이 `evidence_reuse_s` 안이면 대신 쓴다 — 로그 `trace.get_evidence 확인 불가 — 직전 응답(130초 전) 사용`. 이때 그 에이전트는 `silent_agents`(신뢰도 −0.1)에 넣지 않는다. 캐시가 없거나 오래됐으면 지금처럼 "확인 불가"·silent.

**RCA가 만드는 증거 EV-13 (11/29)**: Trace는 EV-13(장애 전파 경로)을 보내지 않는다. 수집이 끝난 뒤 EV-12들의 `data.caller`/`data.callee`를 보고 **같은 callee로 향하는 서로 다른 caller가 2개 이상**이면 RCA가 EV-13 하나를 만든다 —
`source: "rca"`, `id: rca-ev13-<callee>`, detail `ts-route-service 로 향하는 2개 호출자(ts-gateway-service, ts-basic-service)에서 구간 지연 — 전파`, data `{callee, callers, derived_from: "EV-12"}`. caller/callee 없는 EV-12는 세지 않고, 같은 caller가 여러 번이면 하나로 본다.
`evidence_refs`(store_evaluation)에 `{source: "rca", evidence_id: "rca-ev13-…"}`로 들어간다. `cause_rules.yaml downstream_dependency.supporting`은 `[EV-13, EV-01]` — EV-12 두 장(두 caller) + EV-10 + EV-01이면 0.8(min_to_act), EV-12 한 장이면 0.7.
(12/02) RCA가 만드는 EV-13의 `data.basis`로 근거를 구분한다 — 위의 것은 `fan_in`. RCA가 만든 증거는 `get_incident.derived_evidence` `[{evidence_id, ev_code, basis, detail, data}]`에 보인다.

**호출자가 하나뿐인 서비스의 network_delay (12/02, #67)**: 12/02 INC-20261201-002(auth)는 gateway→auth p95 1519ms(평소 183ms, 8.3배)·p99 248→2485ms로 증상이 분명했지만 caller가 gateway 하나라 EV-13이 없어 0.7에서 멈췄다.
EV-13이 확인해 주는 것은 "한 caller만의 문제가 아니다"이므로, 자기 구간 EV-12의 서로 다른 caller가 **정확히 1곳**이면 그 caller의 **다른 하위 구간**(caller가 같고 callee가 다른 EV-12)이 느린지 세 곳에서 본다(`evidence.check_single_caller`):
① 이미 모은 증거 ② `trace.get_evidence(service=<caller>)`를 같은 조회 구간으로 한 번 더(캐시는 `(trace, get_evidence, <caller>)`로 따로, 실패해도 `silent_agents`에 넣지 않는다) ③ 같은 구간에 RCA가 **다른 서비스**로 받은 Trace 카드(열린·닫힌 장애의 카드 + Level 0 보관함, `IncidentStore.trace_ev12_received`).
③이 있는 이유 — **Trace가 실제로 주는 모양** (`agents/trace` 코드로 확인): 실환경(`tempo_live`, `trace_agent/live.py`)은 카드 `service`를 **callee**로 보내고(`service_scope: "callee"`, `live_state`가 `service == data.callee`를 강제) `get_evidence`의 service 필터도 그 열이라,
②는 "<caller>로 들어오는 구간"만 돌려주고 caller의 하위 구간은 안 보인다(gateway는 들어오는 구간이 없어 늘 빈 응답). 데모 모드(`trace_agent/evidence.py`, README "service는 호출하는 쪽")는 `service = caller`라 ②가 본다. 양쪽을 다 주는 모드는 없다.
실환경에서 gateway→route도 느리면 그 EV-12는 `service=route` 카드로 RCA에 와 있으므로 ③에서 잡힌다.
- 다른 하위 구간 EV-12가 하나라도 있으면 **caller 자체가 느림** → 보강 없음(0.7). `single_caller_check.result: "caller_slow"`, reason `caller ts-gateway-service 자체가 느림 — ts-gateway-service → ts-route-service 도 EV-12 (ts-route-service 카드 tr-ev-… (Level 0 보관)), 보강 없음`.
- ②가 None(확인 불가, 캐시도 없음)이면 보강 없음(0.7) — `result: "unavailable"`, 감점은 없다.
- 둘 다 아니면 "caller의 다른 구간은 정상 — 지연이 이 구간에 한정"으로 EV-13 하나를 만든다 — 같은 `id: rca-ev13-<callee>`, `source: "rca"`, `data.basis: "single_caller"`, `data.callers: [<caller>]`, `data.checked: {trace_query: {status, ev12, ev12_as_caller}, received_cards}`,
  detail `ts-auth-service 로 향하는 호출자 1곳(ts-gateway-service) — caller 의 다른 구간은 정상, 지연이 이 구간에 한정`. 코드가 같으니 `network_delay.supporting`의 EV-13 자리(+0.1)에 들어가고 EV-13이 이미 있으면 한 번만 센다 → auth 모양 0.6 + 0.1(EV-13) + 0.1(EV-01) = 0.8. `result: "isolated"`.
- 장애 서비스가 caller인 하위 구간 EV-12가 있으면 확인 자체를 건너뛴다(`result: "skipped"`) — 아래 반증 대상이라서.
결과는 `get_incident.single_caller_check` `{caller, result, reason, trace_query, received_cards, other_segments: [{caller, callee, from}], recent_s, stale_segments}`(확인하지 않았으면 null)와 로그 `단일 호출자 확인 (isolated): caller ts-gateway-service 의 다른 구간은 정상 — 지연이 ts-gateway-service → ts-auth-service 구간에 한정 (EV-13 자리 보강) · trace_query={…} 받은 Trace 카드 0장`에 — 어떤 근거로 0.8이 됐는지(또는 0.7에 머물렀는지) 여기서 본다.

**다른 구간 EV-12는 "최근"일 때만 반증 (12/03, #79)**: ③은 `opened_at − 20분` 이후 받은 카드를 얼마나 오래됐든 반증으로 썼다 — 12/03 INC-20261203-005(auth)는 17:38에 20초만 튄 gateway→route 카드 한 장(tr-ev-535) 때문에 25분 내내 `caller_slow`, 0.7에 멈췄다.
Trace는 지연이 **시작될 때만** 카드를 보내고, 이어지는 동안의 구간은 저장해 두고 `trace.get_evidence(service=<callee>, from, to)`로(구간이 겹치는 것) 돌려준다. 그래서 caller의 다른 하위 구간 EV-12는 다음 기준을 지날 때만 "caller 자체가 느림"의 반증이 된다 (`policy.yaml single_caller_recent_s: 180`, 코드에 숫자 없음):
- **최근** = EV-12 `data.window.to`가 `now − single_caller_recent_s` 이후. `window`가 없으면 받은 카드는 `received_at`으로, 그것도 없으면(①·②로 모은 증거) 최근으로 본다. 최근인 다른 구간이 하나라도 있으면 지금처럼 `caller_slow`.
- 최근이 아닌 다른 구간(stale)만 있으면, 그 구간의 callee마다 한 번씩 `trace.get_evidence(service=<callee>, from=now − recent_s, to=now)`로 **다시 확인**한다 — 이 조회는 `evidence_cache`를 쓰지도 남기지도 않는다(옛 응답으로 "최근"을 판단하면 안 된다, `silent_agents`에도 넣지 않는다).
  · 응답에 같은 caller → callee의 EV-12가 있으면 반증(`caller_slow`, `other_segments[].from` = `trace.get_evidence(service=ts-route-service, 최근 180초) tr-ev-…`, `stale_segments[].recheck: "confirmed"`).
  · 응답이 ok인데 없으면 그 옛 카드는 제외(`recheck: "excluded"`)하고 로그 `단일 호출자 확인: 오래된 구간 제외 — ts-gateway-service → ts-route-service (ts-route-service 카드 tr-ev-535 (Level 0 보관), 구간 끝 2026-12-03T08:38:20.000Z, 360초 전) 최근 180초 재확인(trace.get_evidence(service=ts-route-service)) 에 없음`. 제외된 뒤 남는 반증이 없으면 `isolated`로 EV-13을 만든다 — reason 끝에 `, 오래된 구간 1개 제외`.
  · 조회가 안 되면(`recheck: "unavailable"`) `result: "unavailable"`, reason `옛 구간 ts-gateway-service → ts-route-service (…) 의 최근 180초 재확인 불가 — caller 의 다른 구간이 아직 느린지 몰라 보강 없음 (0.7 유지)`. EV-13은 만들지 않는다.
- `single_caller_check`에 `recent_s`(쓴 값)와 `stale_segments: [{caller, callee, from, window_to, recheck: confirmed|excluded|unavailable|null}]`(null = 최근 구간이 이미 있어 재확인하지 않음)이 더해져 무엇을 제외했는지 보인다. 기존 키는 그대로. 나머지 판정(`isolated` · `skipped` · EV-13 생성)은 그대로.
- 1203b 재현(`tests/test_pipeline.py`): auth 장애, caller gateway 한 곳, 6분 전 구간의 gateway→route 카드, 재확인 응답 ok·빈 값 → `isolated`, EV-13, network_delay 0.8. 같은 카드가 180초 안이면 `caller_slow` / 옛 카드인데 재확인 응답에 최근 gateway→route EV-12가 있으면 `caller_slow` / 재확인 조회 실패 → `unavailable`, EV-13 없음 (`tests/test_evidence.py`).
**반증 추가**: 장애 서비스가 caller인 하위 구간 EV-12(callee가 다른 서비스)가 있으면 `network_delay`에서 제외 — 이 서비스가 부르는 쪽이 느려 자기 구간이 느려진 것(전파)이라 들어오는 길의 네트워크 지연이 아니다. `cause_rules.yaml network_delay.refuting_ev12_segment: downstream`,
이유 `하위 구간 EV-12 있음 (ts-auth-service → ts-auth-mysql) — 자기 구간 지연은 하위 지연의 전파 (downstream_dependency 쪽)`.
오탐 확인(이슈 요청, `tests/test_pipeline.py`): 정상 구간(EV-12 없음) → 후보 아님 / gateway 자체가 느림(gateway→auth·gateway→route 모두 EV-12, 조회로 보든 받은 카드로 보든) → auth 0.7 / route 지연 중인데 auth 자기 구간 EV-12 없음 → auth 후보 아님(다른 서비스 카드가 새지 않음) / order 메모리 누수 → memory_leak 그대로(caller 쪽 조회 없음) / route 모양(caller 2곳) → 0.8 그대로(`fan_in`) / auth 모양 → 0.8(`single_caller`).

**EV-12 구간 구분과 network_delay (11/29, #44 리뷰 합의)**: EV-12(구간 지연)는 `data.callee`로 둘로 나눠 본다 — callee가 장애 서비스 자신이면 **자기 구간**(이 서비스로 들어오는 길이 느림), 다른 서비스거나 callee가 없으면 **하위 구간**. Knowledge(#41)의 EV-12s/EV-12d와 같은 기준.
`cause_rules.yaml`의 `ev12_segment: self | downstream`이 있는 원인은 그 구간의 EV-12·EV-13만 센다. `downstream_dependency`는 downstream(EV-12가 전부 자기 구간이면 제외, 이유 `EV-12 가 전부 자기 구간 (callee=…)`), 9번째 원인 **`network_delay`(네트워크 지연)**는 self —
필수 `[EV-12]`(자기 구간), 보강 `[EV-13, EV-01]`, 반증 `[EV-04, EV-05]`, `main_actions: []`. route에 건 NetworkChaos delay 모양(gateway→route·basic→route EV-12 두 장 + EV-01, EV-10 없음 — #46)이면 0.6 + 0.1 + 0.1 = 0.8.
조치가 정의돼 있지 않으므로 단계와 상관없이 `escalated`, note `원인 network_delay — 자동 조치 없음(정의된 조치 없음), 사람 확인 필요`. 조치를 시도하지 않으니 `store_evaluation`은 부르지 않는다. 다만 다른 장애의 `refuted_causes`에 `network_delay` 이름이 들어가므로 Knowledge가 이 이름을 받아야 한다(`knowledge_agent.agent.REPORTABLE_CAUSES`).

**자동 조치가 없는 원인 (11/29)**: 원인은 나왔는데 `main_actions`가 전부 카탈로그에 실행 정의가 없어(`implemented_first` 밖 — downstream_dependency의 A15·A17·A16 등) 제외됐으면 단계와 상관없이(L1 포함) `escalated`,
note `원인 downstream_dependency — 자동 조치 없음(미구현 A15, A17, A16), 사람 확인 필요`. 단계가 올라도 조치가 생기지 않으므로 L1 "조치 가능 단계 대기"(30분)로 기다리지 않는다. 단계 때문에 제외된 후보(`action_plan[].kind: "level"`)가 하나라도 있으면 기존 동작.
`cause`·`confidence`·`action_plan`은 그대로 `get_incident`에 남고, `action_plan[]`의 제외 항목에 `kind` (`level` 단계 때문 · `unimplemented` 구현 없음)가 붙는다. `escalated_close_s` 뒤 닫힘(마지막 카드 기준)은 같다.

### approve_action(incident_id, action_id, decision, approver, note?) — 인자만 (11/19, 승인 대기)
사람(운영자·시연자)이 부른다. `decision` ∈ `approve` `reject`. 봉투가 아니라 인자만. `awaiting_approval`(아래 **승인 모드** `wait`, 또는 `recommend`에서 auto 후보가 없을 때)에만 받는다.
```json
{ "accepted": true, "incident_id": "INC-20261119-001", "action_id": "A11", "decision": "approve", "status": "executing" }
```
`status`는 접수 직후 값 — `approve`면 `executing`, `reject`면 `planned`. 이어 도는 결과는 `get_incident`로 (verifying / 다시 awaiting_approval / escalated).
거절: 모르는 incident → `unknown_incident`(field `incident_id`) · 대기 중이 아니거나(`status != awaiting_approval`) `action_id`가 `pending_approval.action_id`와 다르면
`invalid_envelope`(field `action_id`) · decision이 둘 중 하나가 아니면 `invalid_envelope`(field `decision`) · `pending_approval.kind`가 `recommendation`이면(recommend 모드에서
auto 후보가 이미 진행) `invalid_envelope`(field `action_id`, message `A3 진행 중 — A11은 추천만, 승인 대기 아님 (status '…')`). 거절은 상태를 바꾸지 않는다.
한 번 접수되면 상태가 바로 바뀌므로 겹쳐 온 두 번째 approve_action은 "대기 중 아님"으로 거절된다. 시연 스크립트 `tests/approve.py`.
접수 뒤 이어 도는 동안(승인 뒤 dry-run 재확인·다음 후보 게이트)은 `pipeline_running` — 그 사이 온 카드는 붙기만 하고(rerun 플래그) 겹쳐 돌지 않는다. 끝이 `verifying`·`awaiting_approval`이면 그대로, `escalated` 등이면 한 바퀴 더.

**승인 모드 (11/20, #20)**: `rules/policy.yaml approval.mode`, 환경변수 `RCA_APPROVAL_MODE`가 있으면 그것이 우선. 모르는 값은 추측하지 않고 파이프라인 실패(`escalated` "파이프라인 실패 (ValueError: …)").

| mode | 후보 순회에서 `require_approval`을 만나면 |
|---|---|
| `recommend` (기본) | `pending_approval = {kind: "recommendation", action_id, gate, reason, requested_at, cards_since, last_card_at}`로 **기록만** 하고 다음 후보를 계속 본다. `auto` 후보가 나오면 즉시 실행(승인 대기·타이머 없음 — 추천은 `get_incident`에 그대로 남는다). `auto` 후보가 하나도 없을 때만 첫 `require_approval` 후보로 아래 승인 대기(`kind: "waiting"`) |
| `wait` | 첫 `require_approval`에서 멈춰 승인 대기 (11/19 동작 그대로) |

6절 대본의 memory_leak(A11 require_approval → A3 auto)은 기본(recommend)에서 **A3 즉시 실행 + A11 추천**, `wait`에서 A11 승인 대기. `run_scenario.py --approve`는 `RCA_APPROVAL_MODE=wait`를 켜고 돈다 (`--inproc`에서. HTTP는 서버 쪽 환경변수).

**awaiting_approval 전이 (파이프라인, `wait` 모드 또는 `recommend`에서 auto 후보 없음)**: 후보를 점수순으로 게이트에 넣다가 **첫 `require_approval`**을 만나면(그 앞에 `auto` 후보가 없을 때) 거기서 멈춘다 —
`status: awaiting_approval`, `pending_approval = {kind: "waiting", action_id, gate, reason, requested_at, expires_at, cards_since, last_card_at}`, `policy.yaml approval.wait_s`(600초, 옛 키 `approval_wait_s`도 읽힘) 타이머.
앞에 `auto` 후보가 있으면 그것을 실행하고 승인은 묻지 않는다. `block`·`hold`는 건너뛴다. 대기 중에 온 카드는 붙기만 하고 파이프라인은 다시 돌지 않는다 (단계가 올라도) —
대신 `pending_approval.cards_since`(대기 시작 뒤 붙은 카드 수)와 `last_card_at`을 카드가 붙을 때마다 올린다 (사람이 급한지 보게. `recommendation`에도 같은 칸).

| 답 | 처리 |
|---|---|
| `approve` | 먼저 Deployment snapshot과 **그 후보의 dry-run을 다시 돌린다** (대기 동안 클러스터가 바뀔 수 있으니). 기준은 모드에 따라 — `RCA_EXECUTE=1`이면 새 dry-run이 `ok True`가 아니면(False·None), dry-run 모드면 `ok False`일 때만(None은 게이트 3처럼 경고 통과) 실행하지 않고 reject와 같은 경로(다음 후보), note `승인 뒤 dry-run 실패 (A11: …) — 다음 후보`. `ok True`면 그 후보로 기존 실행 경로 그대로 (8절: 가정값 금지 · `RCA_EXECUTE` · dry-run `ok True` 확인 전부, 새 snapshot·dry-run 기준) → `metric.start_verification` → `verifying`. `gate_decisions`의 그 판정에 `approved_by`·`approved_at`·`rechecked_at`·`recheck_dry_run`(새 dry-run 결과) |
| `reject` · 시간 초과 | 그 후보를 빼고 **다음 후보부터 다시 게이트 순회** — `auto`면 실행, 또 `require_approval`이면 다시 대기(새 `pending_approval`), 남은 후보가 없으면 `escalated` note `승인 거절/시간 초과 — 남은 후보 없음 (…)` (escalated_close_s 뒤 닫힘) |

시간 초과는 `escalated_close_s`처럼 뒤에서 돈다. 멈춘 자리(증거·원인·후보·state)를 들고 있다가 이어 돌므로 다시 수집·진단하지 않는다 —
snapshot과 dry-run만 승인 시점에 새로 돈다 (`ok None`은 dry-run 모드면 경고 통과, `RCA_EXECUTE=1`이면 다음 후보 — 클러스터 없는 mock 통합에서도 `--approve`로 A11 경로를 보기 위해).
대기 시작·approve·reject·timeout은 `data/approvals.jsonl`에 한 줄씩 `{incident_id, action_id, event, approver, note, gate, reason, expires_at, at}`.
memory_leak의 첫 후보 A11은 `schema_changed`를 몰라 늘 `require_approval` → 6절 대본은 이제 A11 승인 대기에서 멈추고, 답에 따라 A11(approve) 또는 A3(reject) 경로로 간다.

### get_incident(incident_id?: str, service?: str) — 인자만
```json
{ "found": true, "incident_id": "INC-20261109-001", "previous_incident_id": null, "service": "ts-order-service", "status": "diagnosing",
  "level": 2, "cause": null, "confidence": null, "actions": [], "opened_at": "...", "closed_at": null,
  "symptom": null, "outcome": null, "evaluation": null, "pending_approval": null, "llm": null, "report": null }
```
status 값: `received diagnosing planned awaiting_approval executing verifying resolved rolled_back escalated expired`
(11/26 `expired`: L1 `diagnosing`이 `diagnosing_close_s` 안에 조치 단계로 못 감 · `previous_incident_id`: 같은 서비스의 직전 장애가 `relink_s` 안에 닫힌 뒤 열렸으면 그 id, 아니면 null)
11/19 추가(승인 대기): `pending_approval`(`awaiting_approval`일 때 `{kind: "waiting", action_id, gate, reason, requested_at, expires_at, cards_since, last_card_at}`,
recommend 모드에서 추천만 남았으면 `{kind: "recommendation", …(expires_at 없음)}`, 아니면 null — 11/20 `kind`·`cards_since`·`last_card_at`) ·
`gate_decisions[].approved_by`·`approved_at`(승인된 판정에만) · `actions[].gate`가 `require_approval`이면 사람이 승인해 실행된 조치.
11/29 추가: `action_plan[]` 제외 항목(`excluded: true`)에 `kind` — `level`(카탈로그 levels에 현재 단계가 없음) · `unimplemented`(implemented_first 밖·상세 없음). 후보 항목(`score`)에는 없다.
11/30 추가: `inherited_evidence`(직전 장애 카드에서 이어받은 증거 목록, 없으면 `[]`) · 실제 실행이 아닌 장애는 검증 카드 뒤에도 열린 `escalated`(note `dry-run 까지만 …`, `outcome`은 참고값, `actions[].reward` 없음, `evaluation` null, `closed_at`은 닫기 타이머가 채움).
12/02 추가: `action_history`(파이프라인이 다시 돌아 `actions`가 바뀔 때 앞 조치들 `{…, superseded_at}`, 없으면 `[]` — #68) · `derived_evidence`(RCA가 EV-12를 모아 만든 EV-13 `[{evidence_id, ev_code, basis: fan_in|single_caller, detail, data}]`, 없으면 `[]`)
· `single_caller_check`(자기 구간 호출자가 1곳일 때의 확인 `{caller, result: isolated|caller_slow|unavailable|skipped, reason, trace_query, received_cards, other_segments, recent_s, stale_segments}`, 확인하지 않았으면 null — #67 · 12/03 #79 `recent_s`·`stale_segments`).
`incident_id`의 번호는 `data/incident_seq.json`(`{day, seq}`)에 남겨 RCA를 다시 띄워도 그날 안에서 이어 간다 (11/30 — 재시작 뒤 001부터 다시 시작해 결과 파일이 덮어써지던 문제. 파일이 없거나 깨졌으면 001부터, 날짜가 바뀌면 001).
11/17 추가 필드: `symptom`(진단 때 search_cases에 보낸 query 문장) · `outcome`(검증 카드 값) · `evaluation`(store_evaluation 응답, 확인 불가면 null)
· `actions[].target`(dry-run에 채운 값. A3면 `{value, current_memory, assumed}`) · `actions[].parameters`(start_verification에 보낸 것).
11/17 추가(실행 주): `actions[].executed`(실제 적용 결과 `{ok, command, output, at}`, dry-run까지만이면 null) · `actions[].rollback_command`(실행 때 채운 롤백 명령, 없으면 null)
· `actions[].rolled_back`(outcome −1 롤백 결과, 같은 모양. 안 돌렸으면 null). 8절.
11/17 추가(보상): `max_level`(열린 뒤 가장 높았던 단계) · `opened_by`(장애를 연 카드의 type) · `actions[].reward`(`{reward, terms}`, 검증 뒤 채움, 그 전엔 없음). 9절.
11/24 추가(LLM, 10절): `llm`(`{provider, model, picked?, reason?, cause_reason?, action_reason?}` — LLM 이 후보 안에서 골랐으면 `picked`·`reason`과 `cause_reason`이
`"LLM 선택: …"`, 게이트 뒤 설명이 붙으면 `cause_reason`·`action_reason`) · `report`(장애가 닫힌 뒤 LLM 이 쓴 markdown 보고서 문자열). 키가 없으면(`RCA_LLM_PROVIDER` none) 둘 다 null.
`report`는 get_incident 에만 — `store_evaluation` payload 에는 넣지 않는다 (Knowledge 봉투가 모르는 필드를 거절할 수 있음).
service로 조회하면 열린 장애, 없으면 가장 최근 것.

### 거절 응답 (네 도구 공통)
```json
{ "accepted": false, "msg_id": "rca-res-20261109-052200-1", "reply_to": "met-...",
  "error": { "code": "unknown_field", "field": "severity", "message": "..." } }
```
code: `invalid_envelope`(형식) · `unknown_field` · `unknown_incident` · 중복은 거절 아님 → `{accepted: true, duplicate: true}`

## 3. RCA가 부르는 도구 (입력은 인자만, 응답은 봉투 또는 단순 dict)

| 에이전트 :포트 | 도구 | 입력(인자) | 응답 요점 | 상태 |
|---|---|---|---|---|
| metric :8101 | get_burn_rate | service | burn_rate | 확정 |
| metric | get_series | service, metrics, from, to, step_s | 시계열 (context.<metric> = [값…], 빈 칸 null). 진단(cpu_cores·mem_mib)과 닫기 전 확인(p99_ms·error_rate, 12/01) | 확정 |
| metric | get_baseline | service, at(장애 opened_at), incident_id | context.metrics = [{metric, p50, p95}…] — 닫기 전 확인의 "평소" = **p50** (12/01, #61 · #62 리뷰). mock fixture 없음 → mock 통합에서는 확인 불가(Trace만으로) | 확정 (Metric 코드 기준) |
| metric | start_verification | incident_id, service, action_id, target(`deployment/<service>`), parameters(A3 `{memory: "3072Mi"}` — dry-run에 쓴 값), t0, **action_started_at**(12/01 #62 — 실행 직전 시각. 롤아웃을 기다린 조치는 t0 = 롤아웃 완료 시각이라 둘이 다르고, 그 밖엔 같다. Metric은 아직 이 인자를 읽지 않는다 — FastMCP가 모르는 인자를 버린다, 제안), affected_services(`[service]` + Trace EV-12 `data.callee`, 중복 제거), level | `{accepted, max_wait_s: 120}` | 제안 |
| log :8102 | get_evidence | incident_id, service, from, to | evidence[] (template_id·원문·count·baseline) | 확정 |
| log | get_templates | template_ids | 원문 사전 | 확정 |
| log | get_k8s_reasons | service, from, to | OOMKilled 등 | 동의 |
| trace :8103 | get_evidence | service, incident_id, from, to, top_n? (창은 [from,to)) | 봉투. evidence[] = EV-12 상위 N개(p95 비율 큰 edge부터), 없으면 `[]`, context.status | 확정 |
| trace | check_action_impact | **Trace 명세에 없음 — 1차에는 호출하지 않는다.** RCA 대체 규칙(남은 replica CPU < 60%, 하위 서비스 EV-12 없음)으로 안전 게이트 2번을 통과시킨다 | — | 2차 요청 |
| trace | report_feedback | Trace 명세에 없음 — 1차에는 호출하지 않는다 | — | 제안·이후 |
| knowledge :8104 | search_cases | service, incident_id, query, version?, config_version? | 봉투, evidence[] 최대 3건 (data에 사례) | 확정 |
| knowledge | store_evaluation | 아래 | `{accepted, knowledge_id}` | 확정 |

**store_evaluation 입력** (Knowledge 필수 7 + RCA 추가 + `symptom` + `executed`):
```json
{ "incident_id": "INC-20261109-001", "service": "ts-order-service", "status": "resolved",
  "opened_at": "...", "resolved_at": "...", "cause": "memory_leak", "action_id": "A3", "outcome": 1,
  "executed": true,
  "confidence": 0.87, "recovery_s": 95, "refuted_causes": ["resource_shortage"],
  "actions": [ { "action_id": "A3", "t0": "...", "outcome": 1, "reward": 0.364, "side_effect": false } ],
  "evidence_refs": [ { "source": "log", "evidence_id": "log-ev-77", "usage": "selected", "template_id": "T0042" } ],
  "version": null, "ground_truth_cause": null,
  "symptom": "OutOfMemory 경고 증가 (전조 패턴) · 10분 안 SLO 위반 예측 (확률 0.78) · mem_mib 412MiB → 810MiB, 20분간 우상향 · …" }
```
- 필수 7 = `incident_id service opened_at resolved_at cause action_id outcome`. `resolved_at` = 장애 `closed_at`.
- `symptom`: 진단 때 `knowledge.search_cases`에 보낸 `query` 문장과 **같은 것** (증거 detail을 ` · `로 이은 것). Knowledge가 사례 검색과 평가를 같은 문장으로 잇기 위해.
- `actions[].side_effect`: 검증 카드 `context.side_effect` 값 그대로 (목록이든 null이든). `actions[].reward`: 9절 보상 공식 값 ([−1, 1], 소수 4자리).
- `recovery_s`: 검증 카드 `decided_at_s`, 없으면 t0 → closed_at 초. `version`·`ground_truth_cause`: 1차엔 null.
- `status` (11/19, #12): 보낼 때의 장애 status (`resolved` / `escalated` / `rolled_back`). 정정 카드(2절 revised)로 다시 보낼 때 같은 incident_id 에 바뀐 status·outcome 이 간다.
- `executed` (11/30, Knowledge #56): 조치가 실제로 적용됐는지(`pipeline.executed_ok`). `true`일 때만 Knowledge가 validated 사례로 저장한다 (아니면 `{accepted: true, stored: false, reason: "action_not_executed"}`). RCA는 실제 실행이 아닌 장애에는 `store_evaluation`을 아예 보내지 않으므로(2절) 지금은 늘 `true`로 간다.
타임아웃: 기본 5초, 상한 10초, 1회 재시도. 초과·실패 → None, "확인 불가"로 기록하고 진행.

## 4. 단계 판정 입력 (level.py)
- Metric detection/burn_rate: `burn_rate.availability` → 1h ≥ 14.4 → L3, 6h ≥ 6 → L2, 3d ≥ 1 → L1
- 예측: probability ≥ 0.6 and horizon ≤ 10 → L2, ≤ 20 → L1. Log 예측은 L1까지. Trace 예측은 안 씀.
- burn_rate가 availability·latency 두 벌이면 나쁜 쪽(값이 큰 쪽).

## 5. 값 목록
- 원인 코드: `resource_shortage memory_leak deploy_regression downstream_dependency connection_pool_exhaustion node_issue abnormal_traffic config_error network_delay` (9종 — network_delay는 11/29 추가, 조치 없음)
- 1차 액션: `A1` 스케일 아웃 · `A3` 메모리 한도 상향 · `A6` 파드 재시작 · `A7` 롤링 재시작 · `A11` 롤백 · `A12` 배포 중단
- 검증 outcome: `+1` 성공 · `0` 실패 · `-1` 악화

## 6. 11/9 통합 대본 (RCA 줄만)
T+1m Log 예측 카드 → L1, INC 발급 · T+2m Metric 예측 카드 → attached, L2 · T+2m RCA → metric.get_burn_rate, get_series, log.get_evidence · T+2m knowledge.search_cases(query=증상 문장) · T+3m trace.check_action_impact(A3) → 없으면 대체 규칙 · dry-run · metric.start_verification · T+5m report_verification 수신(outcome +1) → **resolved**, closed_at · 뒤에서 점수표 갱신 + knowledge.store_evaluation(symptom = 같은 증상 문장) → get_incident `evaluation`에 응답
11/19 승인 대기: T+3m 게이트에서 첫 후보 A11이 `require_approval` → **awaiting_approval** (`pending_approval` A11) → 사람이 `approve_action`(A11 approve → A11 dry-run·start_verification, reject → A3 auto) → 그 뒤는 같다. 600초 안에 답이 없으면 reject와 같다.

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

## 8. 실제 적용 · 롤백 (11/17, RCA 내부 — 다른 에이전트와의 메시지는 바뀌지 않는다)

환경변수 세 개 (`.env.example`):

| 변수 | 기본 | 뜻 |
|---|---|---|
| `RCA_NAMESPACE` | `default` | RCA가 돌리는 **모든** kubectl 명령 끝에 `-n <값>`을 붙인다 (현재 한도 읽기·dry-run·실행·롤백·rollout status). 카탈로그 템플릿에는 쓰지 않는다 |
| `RCA_KUBE_CONTEXT` | 없음 | (12/01, #59) 있으면 **모든** kubectl 명령에 `--context <값>`을 붙인다 — `KUBECONFIG`가 빠지면 kubectl 기본 컨텍스트(다른 사람 클러스터)로 명령이 나가던 문제. `RCA_EXECUTE=1`인데 이 값이 없으면 실제 적용·롤백을 **거부**한다 (`executed = {ok: null, reason: "RCA_KUBE_CONTEXT 없음 — 실제 실행 거부"}`, 롤백은 "악화 — 수동 롤백 필요", 로그 한 줄). dry-run까지는 그대로 |
| `RCA_EXECUTE` | 없음 | `1`일 때만 실제 적용·롤백 (+ `RCA_KUBE_CONTEXT` 필요). 없으면 dry-run까지 (actions[0].executed null) |

서버 시작 로그에 세 값이 한 줄로 찍힌다: `kubectl: namespace=train-ticket context=kind-aiops-mins RCA_EXECUTE=1` (컨텍스트 없이 `RCA_EXECUTE=1`이면 `… — 실제 적용·롤백은 거부됨 (…), dry-run 까지만`).

조치 한 번의 순서 (pipeline.run): 게이트 5단계 → 첫 `auto` 후보 → **`RCA_EXECUTE=1`이고 `RCA_KUBE_CONTEXT`가 있고 가정값이 없고 dry-run `ok`가 `True`(진짜 `--dry-run=server` 성공)일 때만** 카탈로그 `execute`를 돌린다.
dry-run `ok`가 `None`(kubectl·클러스터 없음)이면 `RCA_EXECUTE=1`이어도 실행하지 않는다. 실행 결과는 `actions[0].executed = {ok, command, output(마지막 줄), at}`.
실패하면 `escalated` note `실행 실패: …` 이고 `metric.start_verification`은 보내지 않는다. 성공하면 `start_verification` → `verifying` — 단, 아래 롤아웃 대기 조치는 완료를 기다린 뒤.

**롤아웃 대기 (12/01, #62)**: 12/01 A3 실행(00:58:55) 직후 `start_verification`을 보내 새 파드가 Ready(01:03) 되기 전에 +1(00:59:53)이 나왔다. 파드가 새로 뜨는 조치는 카탈로그 `actions.<id>.rollout_wait: true`
(A1 scale_out · A3 raise_memory_limit · A6 restart_pod · A7 rolling_restart · A11 rollback — A12 pause는 파드가 안 바뀌어 false, 이유는 카탈로그 주석) — `execute`가 ok면 `kubectl rollout status deployment/<name> --timeout=<policy rollout_timeout_s>s`(600초 — 12/01 롤아웃이 약 4분)로 완료를 기다린 다음
`start_verification`을 보낸다. **t0 = 롤아웃 완료 시각**, `action_started_at` = 실행 직전 시각. 기다리지 않는 조치와 dry-run은 두 값이 같다(파이프라인 시각). `actions[0]`에 `started_at`과 `rollout = {ok, waited_s, output, command, reason}`(안 기다리면 null)이 남는다.
시간 안에 안 끝나거나 실패하면 `escalated` note `롤아웃 미완료 — 시간 초과 (601.2초, 최대 600초): error: timed out waiting for the condition (검증 안 함, 자동 롤백 없음, 사람 확인 필요)` — `start_verification`을 보내지 않고 자동 롤백도 하지 않는다 (적용은 된 상태, `executed.ok true`).
기다리는 동안 `status: executing` — 같은 서비스 카드는 이 장애에 붙기만 하고(NO_RERUN), kubectl은 스레드(to_thread)라 다른 장애 처리는 막히지 않는다.
로그: `rollout status 대기 A3 deployment/ts-order-service (최대 600초) — 끝난 뒤 검증 시작` → `rollout 완료 A3 (243.5초): deployment "ts-order-service" successfully rolled out` / `rollout 시간 초과 A3: …`.
**가정값 금지 (11/19, #12)**: `state.assumed`(replicas·cpu_limit_cores)나 `actions[0].target.assumed`(memory_limit)가 비어 있지 않으면 `RCA_EXECUTE=1`이어도 실행하지 않는다 —
dry-run까지만, `executed = {ok: null, reason: "가정값 있음 — 실행 안 함: memory_limit"}`. limit이 없는 Deployment가 그 예 (현재 한도를 모르니 되돌릴 값도 모름).

dry-run 명령: 카탈로그 `actions.<id>.dry_run`(있으면 그것, `--dry-run=server` 포함) 아니면 `execute + --dry-run=server`.
`kubectl rollout restart`(A7)·`rollout pause`(A12)는 `--dry-run` 플래그가 없어 같은 효과의 `kubectl patch … --dry-run=server`를 `dry_run`에 둔다 (`<now>` = dry-run 시각 ISO).
명령 문자열은 shlex로 쪼개 리스트로 subprocess에 넘긴다 — Windows에서도 `-p '{"spec":…}'`의 JSON이 그대로 간다.

롤백: 카탈로그 `rollback_cmd`를 **실행 때의 target**으로 채워 `actions[0].rollback_command`에 둔다. 채울 값이 `null`이면(한도를 못 읽음) 명령을 만들지 않는다 (`null`, `--limits=memory=None` 같은 명령 없음).

| 조치 | rollback_cmd | 채우는 값 |
|---|---|---|
| A1 scale_out | `kubectl scale deployment/<name> --replicas=<current>` | `<current>` = 실행 전 replicas: Metric 응답 → Deployment `.spec.replicas`(kubectl) → policy 가정값 `assume_replicas`(가정값 표시) |
| A3 raise_memory_limit | `kubectl set resources deployment/<name> --limits=memory=<current_memory>` | `<current_memory>` = 실행 전에 kubectl로 읽은 한도 (예 `2Gi`) |
| A12 pause_rollout | `kubectl rollout resume deployment/<name>` | — |
| A11 rollback | 없음 — `rollout undo` 자체가 롤백 | −1이면 `escalated` 수동 롤백 |
| A6 · A7 | 없음 (되돌릴 수 없음) | −1이면 `escalated` 수동 롤백 |

검증 카드 outcome −1 → 2절 표. 롤백 뒤 `rolled_back`으로 닫고 점수표 갱신(reward −1 고정, 9절) + `knowledge.store_evaluation`(outcome −1)은 그대로 나간다.
kind 확인 결과(11/17): A3 2Gi → 실행 `3072Mi`(k8s 표기 `3Gi`) → −1 → 롤백 → `2Gi`, status `rolled_back`. admin kubeconfig와 SA `rca-actuator`(deploy/) 둘 다.

게이트 2·A3 입력(11/17 오후): 파이프라인 한 바퀴에 `kubectl get deployment/<service> -o json` **한 번**(`actuator.deployment_snapshot`)으로
`{replicas, cpu_limit_cores, memory_limit}`를 읽는다. `replicas` = Metric 응답 → snapshot `.spec.replicas` → `policy.yaml assume_replicas`(가정값 표시),
`cpu_limit_cores` = snapshot `limits.cpu`("2"·"500m" → 코어) → `policy.yaml cpu_limit_cores`(가정값 표시), A3 현재 한도 = snapshot `limits.memory` → `default_value`(가정값 표시).
snapshot을 못 읽으면(kubectl·클러스터 없음) 전부 가정값 경로. 둘 다 Deployment에서 읽히면 게이트 2 reason에 "(가정값)"이 없다.

**게이트 2 조건은 조치별 (11/30, #51)**: `rules/action_catalog.yaml actions.<id>.impact_check`에 게이트 2가 볼 값 목록(`replicas`·`cpu_ratio` 중에서). 키가 없으면 지금처럼 둘 다.
`A3`(메모리 한도 상향)는 `[replicas]` — 11/29 INC-004에서 A3가 "cpu_ratio 0.99 < 0.6 불만족"으로 보류됐는데(OOM 뒤 JVM 재시작으로 CPU가 높았던 것), cpu_ratio 조건은 남은 파드가 부하를 떠안는 조치(스케일·재시작)를 위한 것이라 A3에는 맞지 않는다.
안 보는 값은 None이어도 `insufficient_data`로 보류하지 않고, 그 값의 가정값("(가정값)")도 표시하지 않는다. reason: `대체 규칙 만족: replicas 2 ≥ 1, cpu_ratio 조건 제외 (A3 impact_check)`. 모르는 이름은 ValueError(파이프라인 실패).

## 9. 보상 공식 (11/17, `rca/reward.py` — 검증 카드 한 장으로 점수표에 넘길 reward 를 만든다)

```
R = w_slo·ΔSLO + w_lat·Δlat − w_res·C_res − w_dis·I_dis − w_rec·T_rec + w_pro·proactive      → [−1, 1] 로 자른다
```

| 항 | 재료 | 계산 | 없으면 |
|---|---|---|---|
| ΔSLO | 검증 카드 `context.before.error_rate`, `after.error_rate` | `(b − a) / b`, b = max(before, `normal_error_rate`), a = max(after, `normal_error_rate`), [−1, 1] | 0 |
| Δlat | `before.p99_ms`, `after.p99_ms` | `(b − a) / b`, b = max(before, `normal_p99_ms`), a = max(after, `normal_p99_ms`), [−1, 1] | 0 |

(12/02, #75) ΔSLO·Δlat 은 정상 기준(`normal_p99_ms` 500 · `normal_error_rate` 0.001 — `common/policy.yaml normal` 과 같은 값, Metric is_normal 기준) 아래를 기준값으로 올려서 본다.
비율만 보면 조치 전·후가 둘 다 정상인데 후가 2배라 −1 이 됐다 (INC-007: A3 resolved 인데 lat −1.00, reward −0.13). 정상 안의 움직임은 0, 비정상 → 정상 이득은 기준값까지만.
| C_res | 카탈로그 `actions.<id>.cost` (0~1) | 그대로 | 0 |
| I_dis | 카탈로그 `disruption` (0~1) + `context.side_effect` | `disruption + len(side_effect) × side_effect_penalty`, 최대 1. side_effect 가 `false`·null 이면 더하지 않음 | disruption 만 |
| T_rec | `context.decided_at_s`, `start_verification` 응답 `max_wait_s` | `decided_at_s / max_wait_s`, [0, 1]. `max_wait_s` 없으면 `max_wait_s_default` | 0 |
| proactive | 장애 `opened_by`, `max_level` | 예측 카드(`type=prediction`)로 열렸고 닫힐 때까지 단계가 `proactive_level`(3) 이상으로 간 적이 없으면 1 | 0 |

outcome 별: **+1** 식 그대로 · **0** 이득 항(ΔSLO·Δlat·proactive)은 0, 비용 항만 → 0 이하 · **−1** → −1 고정.

1차 6종 cost / disruption (`rules/action_catalog.yaml`): A1 0.3/0.0 · A3 0.2/0.3 · A6 0.0/0.5 · A7 0.1/0.5 · A11 0.0/0.3 · A12 0.0/0.0.
가중치·ε·`side_effect_penalty`(0.2)·`max_wait_s_default`(120)·`proactive_level`(3)은 전부 `rules/policy.yaml reward:` — 코드에 숫자 없음.
기본 가중치 `w_slo 0.3 · w_lat 0.3 · w_res 0.1 · w_dis 0.2 · w_rec 0.1 · w_pro 0.3`.

결과 `{reward, terms: {slo, lat, res, dis, rec, pro}}` — terms 는 가중치를 곱하기 전 값, 부호는 식에 들어가는 대로(res·dis·rec 는 0 이하).
`planner.update(reward=…)`와 `store_evaluation actions[].reward`, `get_incident actions[0].reward` 에 같은 값. 로그:
```
[rca] INC-… 점수표 memory_leak/L2/A3 outcome=+1 reward=+0.36 (slo +0.00 lat +0.74 res -0.20 dis -0.30 rec -0.79 pro +1) → 0.528
```
6절 대본 값(p99 820→210, error_rate 없음, decided 95s/120, side_effect false, 예측으로 열려 L2, A3)이면 R = 0.3·0.744 − 0.1·0.2 − 0.2·0.3 − 0.1·0.792 + 0.3·1 = **0.364**.
`policy.yaml`에 `reward:` 절이 없으면 계산하지 않고 1차 방식(reward = outcome)으로 대신하고 로그에 "보상 계산 실패"를 남긴다.

## 10. LLM 역할 (11/24, `rca/llm.py` — 다른 에이전트와의 메시지는 바뀌지 않는다)

**규칙이 결정하고 LLM 은 보조만 한다.** 원인은 `cause_rules.yaml`(cause.py), 조치 순서는 점수표(planner.py), 실행 여부는 게이트 5단계(gate.py)가 정하고
LLM 은 그 결정을 바꾸지 못한다. 하는 일은 세 가지:

| 기능 | 언제 | 입력 | 결과 | 실패하면 |
|---|---|---|---|---|
| `pick_cause` | `cause.infer` 가 1·2위 동점(`tie_margin`)으로 "원인 불명"을 남기고 후보가 2개 이상일 때 | 후보 `[{cause, confidence, matched, missing}]` + 증거 `[{source, ev_code, detail}]` + 증거 코드 한글 설명 | 후보 **안의** 이름 하나 + 이유. 고른 후보의 confidence 가 `min_to_act` 이상일 때만 cause 로 쓴다 (`cause_reason: "LLM 선택: …"`, `llm.picked`) | 규칙 결과 그대로 (escalated "원인 없음 (원인 불명)") |
| `explain` | 게이트 뒤 (조치가 나가기 전·승인 대기 시작), 그리고 (11/29) 원인은 정해졌는데 조치가 못 나가 사람에게 넘기는 escalated(미구현만 남음 · 단계 후보 없음 · auto 후보 없음 · 남은 후보 없음) — `asyncio.create_task` 로 뒤에서, 파이프라인 시간에 붙지 않음. 아직 도는 explain 이 있으면 취소하고 새 것으로 | `get_incident` 응답 그대로 | `llm.cause_reason`(어떤 증거가 결정적이었는지) · `llm.action_reason`(조치 순서·게이트 판정 이유), 각 2~3문장 한국어 | `llm` 에 설명 없음 |
| `report` | 장애가 닫힌 뒤 — 검증 카드로 닫힐 때(`store_evaluation` 다음)와 (11/29) 원인 있는 escalated 가 `escalated_close_s` 타이머로 닫힐 때. 뒤에서 도는 `explain` 이 아직이면 최대 20초 기다려 설명을 입력에 담는다 — 넘으면 설명 없이. 조치가 없는 장애는 '조치와 게이트 판정' 절에 조치가 나가지 않은 이유, '다음에 할 것'에 사람이 확인할 것 | `get_incident` 응답 그대로 | `report`: markdown 전체 700자 이내(절마다 1~3줄) — 요약 / 타임라인 / 원인과 증거 / 조치와 게이트 판정 / 결과 / 다음에 할 것 | `report` null |

- 후보 밖 이름·JSON 아님·빈 응답은 전부 "확인 불가"(None) 로 보고 규칙만으로 간다. 로그 `[rca] llm 확인 불가 (이유)` 한 줄.
- cause 가 None 인 escalated("원인 없음")와 expired 에는 설명·보고서를 쓰지 않는다 — 쓸 내용이 없고 호출 비용만 든다. 재진단으로 파이프라인이 다시 돌면 `llm` 은 리셋된다.
- **LLM 이 고른 원인은 자동 실행하지 않는다 (11/29, #45 리뷰)**: `pick_cause` 로 cause 가 정해진 실행에서는 게이트가 `auto` 를 줘도 실행하지 않고 그 후보에서 `awaiting_approval`.
  `pending_approval` 은 `{kind: "waiting", action_id, reason: "LLM 이 고른 원인 — 자동 실행하지 않음 (게이트 판정 auto: …)", expires_at}`, `gate_decisions` 에는 게이트 결과 `auto` 그대로.
  `approve_action` 으로 승인하면 실행(그 판정에 `approved_by`·`approved_at`), 거절·시간 초과면 다음 후보 — 다음 auto 후보도 같은 이유로 다시 대기, 없으면 escalated. 승인 모드(recommend·wait)와 무관. 규칙만으로 정해진 원인은 그대로 auto 실행.
- **pick_cause 재사용 (11/29, #45 리뷰)**: 후보(cause·confidence)와 증거(source·ev_code 집합)가 직전에 물었을 때와 같으면 LLM 을 다시 부르지 않고 앞 답을 쓴다 (`[rca] … LLM 선택 재사용`, `llm.reused: true`).
  원인 불명으로 재진단(`rediagnose_s`)이 반복될 때 매번 최대 타임아웃만큼 파이프라인이 서는 것을 막는다. `min_to_act` 미달이라 안 쓴 답도 재사용. 실패·타임아웃·후보 밖 답은 캐시하지 않고 다음 재진단에서 다시 묻는다.
- 응답 상한(max_tokens)은 기능별: pick_cause 512 · explain 2048 · report 2048. 상한에 걸려 잘리면(anthropic `stop_reason: max_tokens`, openai `finish_reason: length`)
  `[rca] llm 응답 잘림(max_tokens N) — 길이, 끝 40자` 로그. JSON 기능(pick_cause·explain)은 잘린 응답을 버리고(None), report 는 잘린 채로 쓴다.
- 설정은 환경변수만: `RCA_LLM_PROVIDER`(anthropic | openai | none, 기본 none) · `RCA_LLM_API_KEY` · `RCA_LLM_MODEL`(기본 anthropic `claude-sonnet-5-5`, openai `gpt-4o-mini`) · `RCA_LLM_TIMEOUT_S`(기본 30).
  provider none 이거나 키가 없으면 **호출 자체가 없다** — `llm`·`report` 는 null 이고 나머지 동작은 LLM 이 없을 때와 같다.
- 호출은 httpx 로 messages API 직접 (anthropic `/v1/messages`, openai `/v1/chat/completions`). 프롬프트는 `rca/prompts/*.md`.
- Knowledge 로 가는 `store_evaluation` 에는 `llm`·`report` 를 넣지 않는다 (3절 입력 그대로).
