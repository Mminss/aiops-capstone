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
