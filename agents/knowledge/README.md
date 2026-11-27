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

## 문서 벡터 검색 (구현 6·7단계)

런북·정책 문서(`docs/runbooks/`)를 `##` 절 단위 조각으로 임베딩해 `doc_chunk` 테이블에 저장하고, query와 가까운 조각을 찾는다.
`search_cases` 연결은 아래 하이브리드 검색(8단계)에서 한다.

| 파일 | 역할 |
|---|---|
| `embedding.py` | 문장 → 벡터. `KNOWLEDGE_EMBED_MODEL`로 모델을 바꾼다 |
| `vectors.py` | `DocIndex.sync()` 바뀐 조각만 다시 임베딩, `DocIndex.search()` 가까운 조각 k개 |

- **임베딩 모델**: 기본 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384차원, 0.22GB, 한국어·영어 같은 공간, CPU로 충분).
  mpnet(1GB)과 비교했을 때 증상 query는 둘 다 정답 런북을 1위로 찾았고, 큰 모델이 확실히 낫지 않아 작은 쪽을 쓴다.
  `hash`는 모델 없이 단어 해시로 만든 벡터로, 테스트·CI용이다.
- **청크 = `##` 절 하나**: MiniLM은 입력을 128토큰 근처에서 잘라서, 명세 시작값(500~800토큰)으로 이어 붙이면 뒷부분이 버려진다.
- **저장**: `KNOWLEDGE_DB_URL`과 같은 DB. PostgreSQL이면 pgvector `vector` 열과 `<=>`(코사인 거리), SQLite면 파이썬 계산.
- **약한 점**: "롤백해도 되는 조건"처럼 조치 이름만 있는 짧은 query는 벡터만으로 잘 못 찾는다 → 하이브리드에서 단어 일치·조치 가점으로 보완.

```bash
pip install -e ".[rag]"                       # fastembed (처음 실행 때 모델 내려받음)
export KNOWLEDGE_EMBED_CACHE=~/mins/models    # 서버: 모델 파일 위치 (~/mins 안)
PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.vectors sync
PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.vectors search "메모리 계속 증가 후 OOMKilled" -k 3
```

pgvector는 서버에서 Docker로 `127.0.0.1:15432`에 띄운다 (서버 기존 PostgreSQL이 5432). 데이터는 `~/mins` 아래.

## 하이브리드 검색 (구현 8단계)

`search_cases`가 구조화 조건 검색에 벡터 유사도를 더한다 (`hybrid.py`).

1. **사례**: 과거 사례 문장(증상 · 원인 · 정리 자료)도 `doc_chunk`에 `doc_type: case`로 임베딩한다.
   점수 = 3 × 단어 겹침 + 12 × 원인 비중 + 같은 서비스 2 + validated 2 + 버전 1.5 + 설정 버전 0.5 + 8 × 의미 유사도.
   원인 비중과 단어 겹침은 아래 Query Understanding이 만든다. 유사도 0.5 이상이면 단어가 안 겹쳐도 후보에 넣는다.
   사례가 저장 · 정정되거나 정리 자료가 붙으면 다음 검색 때 바뀐 사례만 다시 임베딩된다.
2. **런북 조각 (최대 2개, 문서마다 하나)**: 벡터로 50개를 먼저 가져와 다시 매긴다.
   점수 = 벡터 유사도 + 0.5 × 단어 일치 비율 + 0.75 × 원인 비중(조각이 다루는 원인 중 가장 큰 것) + 조치 가점 0.2(query가 말한 조치, 예: "롤백" → A11). 0.45 미만은 내지 않는다.
   query에서 원인을 하나도 못 알아봤을 때만 1위 validated 사례의 원인을 쓴다.

가중치는 `weights.py`에 있고, 아래 평가의 두 질문셋 개발셋(34문항)에서 고른 값이다.

### Query Understanding (`query.py`)

RCA는 query를 짧은 질문이 아니라 **받은 증거 detail을 ` · `로 이어 붙여** 보낸다(`agents/rca/rca/evidence.py`).

```text
지연 1h 소진율 15.2배 (경계 14.4) · mem_mib 412MiB → 810MiB, 20분간 우상향 · T0042 "Connection pool exhausted <*>" 10분 52회 (평소 3회) · …
```

조각마다 가리키는 원인이 다르고(증거가 섞임), 에이전트 문장 틀(`20분간`, `우상향`, `평소`, 숫자, 파드 이름)이 모든 조각에 들어간다.
처음 점수 방식은 "원인 단어가 있나 없나"만 봐서, 섞인 증거에서 엉뚱한 원인이 1위가 됐다.
예: 11/24 로컬 RCA 대본에서 메모리 누수 장애인데 커넥션 풀 사례와 런북이 1위였다.
그래서 RCA가 원인을 판단하는 방식을 따라간다.

1. query를 증거 조각으로 나누고, **증상이 아닌 조각은 뺀다**(11/25 통합 테스트에서 실제로 받은 것):
   OTel 자바 에이전트의 트레이스 전송 로그(`otel.javaagent`, `otel-collector`), 스택 트레이스 줄(`"at <*>"`, `"... <NUM> more"`, `"Caused by: …"`),
   값이 안 오른 시계열(`cpu_cores 0코어 → 0코어, 20분간 우상향`). 앞의 둘은 `timeout` · `exception`이 들어 있어 하위 timeout(EV-10) · 새 예외(EV-09)로 잘못 읽혔다.
   남은 조각마다 증거 코드(EV)를 알아본다. 형식은 Log · Metric · Trace 코드의 detail 형식과 한국어 표현을 기준으로 한다.
   Trace `A -> B p95 …`는 B가 요청 서비스면 자기 구간 병목(자원 부족 쪽), 다른 서비스면 하위 구간(하위 의존성 쪽)으로 나눈다.
2. RCA 원인 규칙(`agents/rca/rules/cause_rules.yaml`)대로 원인마다 점수를 준다. 같은 증거 코드는 한 번만 센다.
   - **필수 증거가 하나도 없으면 0점**이다(후보가 아니다). 보강 · 반박도 보지 않는다.
   - 필수가 다 있으면 1, 일부만 있으면 0.5. RCA는 일부만 있어도 빼지만, Knowledge는 판단이 아니라 검색이라
     짧은 질문("커넥션 풀 고갈")처럼 필수 증거 하나만 말하는 경우를 살리려고 부분 점수를 준다.
   - 보강 +0.5, 반박 −0.5에 필수가 갖춰진 만큼(1 또는 0.5)을 곱한다. 그래서 "필수 전부"가 "필수 일부 + 보강"보다 항상 위다.
3. 원인 비중 = (원인 점수 / 가장 높은 점수) × min(가장 높은 점수, 1). 증거가 약하면 1.0으로 부풀리지 않는다
   (예: 재시작 하나만 있으면 설정 오류 비중 0.5). 사례 점수와 런북 원인 가점에 곱한다.
4. 검색어에서 숫자가 든 말, 문장 틀 말, 서비스 · 파드 이름을 빼고, 단어마다 사례에 얼마나 드문지(IDF)로 무게를 준다.
   단어 겹침은 조각마다 최대 3, 전체 최대 6까지만 센다. 같은 증거 조각이 반복되면(숫자만 다른 것 포함) 한 번만 쓴다.
5. 의미 검색은 조각마다 임베딩해 평균한다. 통째로 넣으면 모델이 128토큰 근처에서 잘라 뒤쪽 증거를 버린다.

런북 조각은 evidence가 아니라 `context.runbooks`에 넣는다. evidence는 명세대로 EV-15 사례 최대 3건 그대로다.
런북은 원인 판단 증거가 아니라 참고 문서이기 때문이다. 지금 RCA는 쓰지 않고, Knowledge 설명 생성(9·10단계)의 재료로 쓴다.

```json
{ "context": {
    "matched": 3, "retrieval": "hybrid", "latency_ms": 27,
    "runbooks": [
      { "chunk_id": "RB-CAUSE-memory_leak#증상 (Symptoms)", "doc_id": "RB-CAUSE-memory_leak",
        "doc_type": "runbook_cause", "title": "…", "section": "증상 (Symptoms)", "text": "…",
        "causes": ["memory_leak"], "actions": ["A11", "A7", "A3"], "score": 1.29, "similarity": 0.81, "keyword": 0.67 } ] },
  "evidence": [ { "id": "kn-ev-1", "ev_code": "EV-15", "data": { "validation_status": "validated", "…": "…" } } ] }
```

- `context.matched`: 사례 수(= evidence 수). `context.runbooks`: 런북 조각 목록(최대 2개, 문서마다 하나). 구조화 검색이면 `[]`.
- `context.retrieval`: `hybrid` 또는 `structured`.
- `KNOWLEDGE_RETRIEVAL`: `auto`(기본, 모델을 못 쓰면 구조화 검색만) · `hybrid`(못 쓰면 시작 실패) · `structured`(끔).
  검색 중 벡터 쪽이 실패해도 그 요청은 구조화 검색으로 답한다.
- 시간 (노트북, MiniLM): 서버 시작 때 모델 로딩 + 런북 · 사례 임베딩 약 6초, `search_cases` 한 번 약 27ms.

### 검색 평가 (`eval/`, `evaluate.py`)

질문셋은 두 개이고, 둘 다 dev와 test로 나눈다.

| 질문셋 | 문항 | 내용 |
|---|---|---|
| `eval/questions.json` | 32 (dev 16 · test 16) | 사람이 쓴 짧은 질문. 증상 · 로그 · 상황 · 조치 질문, 헷갈리는 질문 |
| `eval/rca_queries.json` | 38 (dev 22 · test 16) | **RCA가 실제로 보내는 모양**. 증거 detail을 이어 붙인 긴 query. 원인 8종 × 4(증거가 한 원인만 / 다른 원인 증거가 섞임), 11/24 로컬 대본에서 잡은 실제 query 2개, 11/25 통합 테스트에서 RCA가 보낸 실제 query 4개(R35~R38) |

서비스 조건(같은 서비스에 사례 있음 / 다른 서비스에만 / 시드에 없는 서비스)과 버전 일치 · 불일치를 섞었다.
정답 원인 · 문서 · 조치는 여러 개를 둘 수 있고, 그중 하나만 맞아도 맞은 것으로 센다.

- **dev**: 가중치 탐색에만 쓴다. 두 질문셋의 dev 34문항을 합쳐서 고른다. 사례 가중치(원인 · 서비스 · 유사도 배수 · 후보 기준)를 먼저 고르고, 그 위에서 런북 가중치를 고른다.
  순위 기준은 미리 고정했다. 사례는 Top-1 → Recall@3, 런북은 Recall@1 → MRR 순으로 보고, 동점이면 시작값에 가까운 쪽을 고른다.
  시작값과 비교해 바뀐 것: 원인 6 → 12, 같은 서비스 5 → 2, 런북 원인 가점 0.15 → 0.75. 근거는 `eval/weights.json`에 있다.
- **test**: 가중치를 고정한 뒤 질문셋마다 한 번만 돌린다. `--tune`과 같이 쓸 수 없다.
- 원인 정확도(사례 Top-1)와 문서 적중(런북 Hit@3)을 따로 센다. 정답 문서가 여럿이면 다른 원인의 문서만 찾아도 문서는 맞은 것이 되기 때문이다.

test 결과 (MiniLM). 고치기 전은 Query Understanding을 넣기 전 코드에 같은 질문을 넣은 결과다.

| test | RCA 모양 16문항: 고치기 전 → 지금 | 짧은 질문 16문항: 고치기 전 → 지금 |
|---|---|---|
| 사례 원인 Top-1 (구조화) | 8 → **13** | 13 → 14 |
| 사례 원인 Top-1 (하이브리드) | 9 → **13** | 13 → 14 |
| 사례 원인 Recall@3 (하이브리드) | 14 → 16 | 15 → 15 |
| 런북 Recall@1 (하이브리드) | 7 → 7 | 13 → **11** |
| 런북 Recall@3 (하이브리드) | 12 → 13 | 16 → 15 |
| 런북 MRR (하이브리드) | 0.617 → 0.627 | 0.906 → **0.807** |
| 조치 질문 1위 적중 | - | 4/4 → **3/4** |

- RCA가 실제로 보내는 모양에서 사례 원인 1위가 크게 좋아졌다(56% → 81%). 11/24 로컬 RCA 대본도 이제 memory_leak 사례와 메모리 누수 런북이 1위다.
- **짧은 질문의 런북 1위는 나빠졌다.** 원인을 맞힌 뒤 원인 문서 대신 같은 원인의 조치 문서(A3, A12)가 1위로 올라온다.
  원인 가점을 키우면서 조치 문서도 같은 가점을 받기 때문이다. dev에도 같은 모양(Q01, Q09, R01)이 있다.
  test를 보고 고치면 test가 공정하지 않아서 이번에는 고치지 않았다. 통합 테스트의 실제 query를 새 test로 삼아 확인한다.
- RCA 모양 런북은 거의 그대로다(1위 7/16). 원인 문서와 조치 문서 사이의 순서가 남은 과제다.
- 전체 표와 틀린 질문은 `eval/results_test.md`, `eval/results_rca_queries_test.md`에 있다.
- **11/25 통합 테스트 실제 query** (R35~R38, dev): 장애 구간 안에서 RCA가 보낸 auth 1개 · route 3개. 주입한 장애가 서비스 자체 지연이라
  8종 중 자원 부족(자기 구간 병목)을 정답으로 두었다. 사례 1위 2/4, 런북 Recall@3 4/4. 잡음 조각 규칙을 만들 때 본 query라 dev에 넣었다.
  틀린 R37 · R38은 `java.io.InterruptedIOException: timeout` 조각 때문에 커넥션 풀 사례가 1위다. 이 줄도 OTel 전송 실패의 스택 줄이지만
  글만으로는 진짜 하위 timeout과 구분할 수 없어 Knowledge에서 빼지 않았다. Log가 OTel 에이전트 로그를 템플릿에서 빼야 고쳐진다.
  가중치는 다시 탐색하지 않았다(test는 그대로 13/16).

한계:
- 두 질문셋 모두 Knowledge 담당이 만들었다. RCA 모양 질문은 각 에이전트 코드의 detail 형식을 그대로 썼지만, 증거 조합은 직접 골랐다.
  배포(EV-14) 조각은 아직 내는 에이전트가 없어 형식을 가정했다. 통합 테스트에서 RCA가 실제로 보낸 query를 평가셋에 더해 보완한다.
- 짧은 질문 test는 이전 버전에서 열어 본 적이 있다. RCA 모양 test는 리뷰 반영 전에 한 번, 반영 뒤에 한 번 돌렸다.
  리뷰 반영(필수 증거 없으면 0점, 반복 조각 제거)은 test가 아니라 리뷰 지적과 dev로 정했다.
- Q07 "요청이 두 배로 늘면서 메모리와 CPU가 함께 오름"은 정답을 자원 부족으로 두었지만, 지연 증거가 없어서
  RCA 규칙대로면 자원 부족이 후보가 될 수 없다(필수: p99 지연 + 자기 구간 병목). 지금은 틀리는 문항으로 남긴다.
- 런북은 지금 RCA가 읽지 않고, Knowledge 설명 생성(9 · 10단계)에서 쓴다.
- `case_similarity`가 요청마다 `sync_cases`(전체 사례 읽기 + 해시 비교)를 한다. 지금 규모(사례 수십 건, 요청 약 27ms)에서는 문제없다.
  사례가 수천 건이 되면 `store_evaluation` 때만 맞추도록 바꾼다.

```bash
PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.evaluate --split dev --tune \
    --questions agents/knowledge/eval/questions.json agents/knowledge/eval/rca_queries.json
PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.evaluate --split test --weights agents/knowledge/eval/weights.json
PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.evaluate --split test --weights agents/knowledge/eval/weights.json \
    --questions agents/knowledge/eval/rca_queries.json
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

벡터 검색의 PostgreSQL 경로와 실제 모델 품질은 선택 테스트다:

```bash
KNOWLEDGE_TEST_PG_URL=postgresql+psycopg://<user>@localhost/knowledge_vec_test \
KNOWLEDGE_TEST_EMBED=1 .venv/bin/python -m pytest -q tests/test_knowledge_vectors.py
```
