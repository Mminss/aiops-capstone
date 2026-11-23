# Knowledge Agent (:8104)

통합 연동 명세 v1의 Knowledge 1차 뼈대다.

## 이번 PR 범위

- Structured DB 6개 테이블: `service`, `resource`, `incident`,
  `environment_observation`, `action`, `knowledge_record`
- `search_cases`: 서비스·증상·버전·설정 버전 기반 조건 검색, EV-15 최대 3건
- `store_evaluation`: RCA 최종 평가 저장, 같은 `incident_id` 재호출 시 정정
- 공통 봉투 v2, `IdGen`, `evidence`, `make_card` 사용

## 잘못된 입력

두 도구 모두 잘못된 입력은 MCP 도구 오류(`isError`)가 아니라 RCA 명세 2절 거절 모양으로 답한다.
재시도해도 같은 결과이므로 RCA가 어느 칸이 틀렸는지 바로 볼 수 있게 한다.

```json
{ "accepted": false, "msg_id": "knowledge-20261118-...", "reply_to": "rca-req-...",
  "error": { "code": "invalid_value", "field": "cause", "message": "unsupported cause: oom" } }
```

code: `invalid_value`. 검사하는 칸: `incident_id` 형식 · `service` 빈 값 · `cause`와 `refuted_causes`가 원인 8종인지 ·
`outcome`과 `actions[].outcome`이 −1/0/1인지(`actions` 안은 bool 불가. 최상위 `outcome: true`는 MCP가 1로 바꿔 넘긴다) · `opened_at` `resolved_at` `actions[].t0`가 ISO 8601인지 ·
`resolved_at ≥ opened_at` · `confidence` 0~1. `action_id` 범위는 아직 검사하지 않는다
(명세 1차 6종과 RCA `action_catalog.yaml`의 A18 등 합의 전).
필수 인자가 빠졌거나 타입이 틀린 경우(예: `outcome: "x"`, `action_id: null`)는 우리 코드 전에
MCP 인자 검증에서 막혀 여전히 도구 오류(`isError`)로 나간다. `missing_field`는 `KnowledgeAgent`를
직접 부를 때만 나온다.

## 장애 종료 후 정리 자료 수집

`store_evaluation`을 저장하고 응답한 뒤, 뒤에서 Log·Metric·Trace를 불러
`environment_observation`에 저장한다 (`knowledge_agent/peers.py`).

| observation_type | 도구 | 구간 |
|---|---|---|
| `log_templates` | `log.get_templates` | 사례의 template_ids (없으면 skipped) |
| `log_weak_precursors` | `log.get_weak_precursors` | [opened_at − 15분, resolved_at) (명세 5절. 사후 조회 범위, Log 예측 horizon 5분과 별개) |
| `metric_baseline` | `metric.get_baseline` | at = opened_at |
| `trace_summary` | `trace.get_incident_summary` | [opened_at, resolved_at) |

호출은 타임아웃 5초(상한 10초),
1회 재시도, 실패하면 `unavailable`로 남기고 계속한다. 같은 장애가 정정되면 다시 모아 덮어쓴다.
주소는 `LOG_MCP_URL` · `METRIC_MCP_URL` · `TRACE_MCP_URL`.

원본 응답은 `environment_observation`에 그대로 두고, 다음 검색에 쓸 핵심만 `knowledge_record.content`에 합친다
(연동 명세 4절 저장 구조).

| content 키 | 내용 |
|---|---|
| `templates` | `{template_id: 원문}` (원문이 있는 것만) |
| `precursors` | Log 전조 `[{template_id, text, first_seen_at}]` |
| `trace_summary` | Trace 요약 핵심: status · association_status · dependency(최대 10) · request_path(최대 3) · representative_trace_ids(최대 5) |

`search_cases`는 증상 문장 · 원인에 더해 이 템플릿 · 전조 원문과 Trace 호출 관계(caller · callee)까지 보고 점수를 매긴다.
그래서 다음 장애 때 로그 문장으로 온 query도 과거 사례에 닿는다. RCA에 주는 `data` 필드는 바꾸지 않았다.

샘플 사례는 11건이다 (원인 8종 모두, 조치는 RCA `action_catalog.yaml`의 원인별 `main_actions`).

## 저장소

기본 로컬 DB는 `agents/knowledge/data/knowledge_structured.db`다. 배포 환경에서는
PostgreSQL URL을 지정한다.

```bash
export KNOWLEDGE_DB_URL='postgresql+psycopg://user:password@host:5432/knowledge'
```

## 실행

레포 루트에서:

```bash
PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.server
```

기본 MCP 주소는 `http://127.0.0.1:8104/mcp`다.

요청마다 로그 한 줄을 남긴다 (통합 테스트 기록용). 받은·보낸 시각은 UTC, 앞머리 시각은 서버 시계다.

```
[knowledge] search_cases 받음=2026-11-25T10:00:01.174Z 보냄=2026-11-25T10:00:01.177Z (3ms) ts-auth-service INC-20261125-001 msg_id=rca-req-1 → kn-… 사례 3건 INC-…,INC-…
[knowledge] store_evaluation 받음=… 보냄=… (2ms) ts-auth-service INC-20261125-001 msg_id=rca-req-2 → - 저장 KN-0012
```

거절은 WARNING `거절 <칸>: <이유>`로 남는다. 필수 인자 누락처럼 MCP 인자 검증에서 막힌 요청은 우리 코드까지 오지 않아 로그가 없다.
뽑을 때: `grep "\[knowledge\] \(search_cases\|store_evaluation\)" <로그 파일>`

## 테스트

```bash
.venv/bin/python -m pytest -q
```
