# Knowledge Agent (:8104)

통합 연동 명세 v1의 Knowledge 1차 뼈대다.

## 이번 PR 범위

- Structured DB 6개 테이블: `service`, `resource`, `incident`,
  `environment_observation`, `action`, `knowledge_record`
- `search_cases`: 서비스·증상·버전·설정 버전 기반 조건 검색, EV-15 최대 3건. 선택 인자 `ev_codes`(증거 코드 목록, 예 `["EV-05", "EV-17"]`)를 주면
  query 글에서 증거 종류를 짐작하지 않고 그 코드를 쓴다. 안 주면 지금처럼 글에서 알아본다. EV-12는 글의 Trace 조각에서 구간(자기 EV-12s / 하위 EV-12d)을 찾고, 못 찾으면 하위로 본다
- `search_cases` 응답의 사례 `detail`은 "유사 사례 INC-x: 증상 → 원인 → 조치 → 결과" 한 줄이다 (증상은 80자까지). `data`와 evidence id(`kn-ev-N`)는 그대로다.
- `search_cases` 응답 `context.brief`: RCA LLM 입력용 정리본 (`brief.py`, 11/29 RCA와 합의). 출처 라벨 `[사례1]` · `[런북1]`,
  결론(원인 · 조치 · 결과 · 검증 상태)이 같은 사례는 한 줄로 합침, validated 먼저, 토큰 예산 1500 안에서 앞에서부터.
  `context.sources`는 라벨 → 원본 ID (사례는 evidence id, 런북은 chunk_id). 원인별 건수 같은 집계는 넣지 않는다.
  **Knowledge는 LLM을 쓰지 않는다**: RCA 호출 제한 5초 안에 LLM 응답(4~7초)이 안 들어가고, 요약을 RCA LLM이 또 읽으면
  원본에 없는 말을 확인할 수 없고, 공용 서버라 키 보관 문제가 있어서다. 요약은 RCA LLM에서 한 번만 한다 (#45 뒤 RCA가 붙임).
- `store_evaluation`: RCA 최종 평가 저장, 같은 `incident_id` 재호출 시 정정. `executed: true`인 실제 실행 조치만 저장하며 false/null/누락은 `stored: false`로 답한다.
- 공통 봉투 v2, `IdGen`, `evidence`, `make_card` 사용

## 잘못된 입력

두 도구 모두 잘못된 입력은 MCP 도구 오류(`isError`)가 아니라 RCA 명세 2절 거절 모양으로 답한다.
재시도해도 같은 결과이므로 RCA가 어느 칸이 틀렸는지 바로 볼 수 있게 한다.

```json
{ "accepted": false, "msg_id": "knowledge-20261118-...", "reply_to": "rca-req-...",
  "error": { "code": "invalid_value", "field": "cause", "message": "unsupported cause: oom" } }
```

code: `invalid_value`. 검사하는 칸: `incident_id` 형식 · `service` 빈 값 · `cause`와 `refuted_causes`가 원인 9종인지(검색 · 런북 · 평가의 8종 + RCA에만 있는 `network_delay`, #47) ·
`outcome`과 `actions[].outcome`이 −1/0/1인지(`actions` 안은 bool 불가. 최상위 `outcome: true`는 MCP가 1로 바꿔 넘긴다) · `opened_at` `resolved_at` `actions[].t0`가 ISO 8601인지 ·
`resolved_at ≥ opened_at` · `confidence` 0~1 · `executed`가 bool/null인지 검사한다. `action_id` 범위는 아직 검사하지 않는다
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

**Knowledge는 원인을 판단하지 않는다.** query의 사실과 과거 사례의 사실만 비교하고, 원인 이름은 찾은 사례에 붙어 있는 값으로 돌려줄 뿐이다.
RCA는 Knowledge의 validated 사례(EV-15)를 "과거에 증상이 닮은 일이 있었다"는 보강 증거로 쓴다. 사례 원인과 같은 후보에 보강 1개(+0.1)를 더한다
(`agents/rca/rca/cause.py`, `agents/rca/rules/cause_rules.yaml` `per_supporting`).
Knowledge가 RCA 원인 규칙으로 원인을 추측해 그 원인 사례를 고르면, 검색 결과가 RCA가 이미 가진 원인 가설에 끌려가 독립된 증거가 아니게 된다.

1. **사례**: 과거 사례 문장(증상 · 정리 자료, **원인 이름은 넣지 않음**)도 `doc_chunk`에 `doc_type: case`로 임베딩한다.
   점수 = 3 × 단어 겹침 + 9 × 증거 종류 겹침 + 같은 서비스 3.5 + validated 2 + 버전 1.5 + 설정 버전 0.5 + 4 × 의미 유사도.
   - 단어 겹침: query 조각과 과거 사례 증상 문장에 같은 단어가 있나(드문 단어일수록 무겁게).
   - 증거 종류 겹침: 과거 사례 증상 문장을 query와 같은 표로 증거 종류(EV)로 나눠, 그중 지금 query에도 있는 비율.
     "그때 보였던 증거가 지금도 보이나"만 보고, 어떤 종류가 어떤 원인을 뜻하는지는 보지 않는다.
   - 의미 유사도 0.5 이상이면 단어가 안 겹쳐도 후보에 넣는다.
   사례가 저장 · 정정되거나 정리 자료가 붙으면 다음 검색 때 바뀐 사례만 다시 임베딩된다.
2. **런북 조각 (최대 2개, 문서마다 하나)**: 벡터로 50개를 먼저 가져와 다시 매긴다.
   점수 = 벡터 유사도 + 0.5 × 단어 일치 비율 + **0.5 × 증거 종류 적합도** + 조치 가점 0.2(query가 말한 조치, 예: "롤백" → A11). 0.45 미만은 내지 않는다.
   - 증거 종류 적합도(EV 가점) = query 증거 종류 중 문서 머리말 `ev_codes`가 다루는 비율 (`hybrid.document_fit`). "지금 증거를 다루는 문서인가"라는 문서 relevance다.
   - 지키는 경계 (11/27):
     - `cause_rules.yaml`로 원인을 추측하지 않는다. query 원인 비중 · 원인 가점은 없다.
     - EV 겹침은 런북 문서 머리말에 명시한 `ev_codes`로만 계산하고, 랭킹 가점으로만 쓴다(거르지 않는다).
     - 벡터 · 단어 점수는 그대로 두고 EV는 보조 신호다. 가점 상한 0.5(벡터 유사도보다 작게), 단어 가중치는 시작값 0.5 아래로 내리지 않는다.
       (단어 가중치가 0.25로 내려가자 "롤백해도 되는 조건"에서 A11 문서가 기준값 아래로 빠졌다)
     - 평가 결과에 "하이브리드 (EV 가점 없음)" 줄을 같이 남긴다.
   - 문서 `ev_codes`는 사람이 RCA 규칙을 보고 적은 목록이라 규칙이 일부 들어온다. 그래도 RCA는 런북(`context.runbooks`)을 읽지 않아 RCA 판단에는 영향이 없다.
     사례 점수에는 이 메타데이터를 쓰지 않는다.
   - 겹침 계산은 Dice(양쪽 크기)도 dev에서 비교했다. 증거 종류를 많이 적은 원인 문서를 깎아 조치 문서(A3)가 메모리 원인 문서보다 위로 가서 쓰지 않았다.

가중치는 `weights.py`에 있고, 아래 평가의 두 질문셋 개발셋(38문항)에서 고른 값이다.

### Query Understanding (`query.py`)

RCA는 query를 짧은 질문이 아니라 **받은 증거 detail을 ` · `로 이어 붙여** 보낸다(`agents/rca/rca/evidence.py`).

```text
지연 1h 소진율 15.2배 (경계 14.4) · mem_mib 412MiB → 810MiB, 20분간 우상향 · T0042 "Connection pool exhausted <*>" 10분 52회 (평소 3회) · …
```

증거가 섞여 오고, 에이전트 문장 틀(`20분간`, `우상향`, `평소`, 숫자, 파드 이름)이 모든 조각에 들어간다.
그래서 query를 **사실로만** 나눈다. 원인은 추측하지 않는다.

1. query를 증거 조각으로 나누고, **증상이 아닌 조각은 뺀다**(11/25 통합 테스트에서 실제로 받은 것):
   OTel 자바 에이전트의 트레이스 전송 로그(`otel.javaagent`, `otel-collector`), 스택 트레이스 줄(`"at <*>"`, `"... <NUM> more"`, `"Caused by: …"`),
   값이 안 오른 시계열(`cpu_cores 0코어 → 0코어, 20분간 우상향`). 앞의 둘은 `timeout` · `exception`이 들어 있어 timeout(EV-10) · 새 예외(EV-09) 종류로 잘못 나뉘었다.
2. 남은 조각마다 **증거 종류(EV 코드)**를 나눈다. "이 문장은 메모리 추세다"처럼 문장의 종류를 나누는 것이지 원인 판단이 아니다.
   형식은 Log · Metric · Trace 코드의 detail 형식과 한국어 표현을 기준으로 한다.
   Trace `A -> B p95 …`는 B가 요청 서비스면 자기 구간(EV-12s), 다른 서비스면 하위 구간(EV-12d)으로 나눈다.
   과거 사례의 증상 문장도 같은 표로 나눠 비교한다.
3. 검색어에서 숫자가 든 말, 문장 틀 말, 서비스 · 파드 이름을 빼고, 단어마다 사례에 얼마나 드문지(IDF)로 무게를 준다.
   단어 겹침은 조각마다 최대 3, 전체 최대 6까지만 센다. 같은 증거 조각이 반복되면(숫자만 다른 것 포함) 한 번만 쓴다.
4. 의미 검색은 조각마다 임베딩해 평균한다. 통째로 넣으면 모델이 128토큰 근처에서 잘라 뒤쪽 증거를 버린다.

런북 조각은 evidence가 아니라 `context.runbooks`에 넣는다. evidence는 명세대로 EV-15 사례 최대 3건 그대로다.
런북은 원인 판단 증거가 아니라 참고 문서이기 때문이다. 지금 RCA는 쓰지 않고, `context.brief` 정리본의 재료로 쓴다.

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

- **dev**: 가중치 탐색에만 쓴다. 두 질문셋의 dev 38문항을 합쳐서 고른다. 사례 가중치(증거 종류 · 서비스 · 유사도 배수 · 후보 기준)와 런북 가중치(단어 · EV 가점 · 조치 · 기준값)를 따로 고른다.
  순위 기준은 미리 고정했다. 사례는 Top-1 → Recall@3, 런북은 Recall@1 → MRR 순으로 보고, 동점이면 시작값에 가까운 쪽을 고른다.
  근거는 `eval/weights.json`에 있다.
- **test**: 가중치를 고정한 뒤 질문셋마다 한 번만 돌린다. `--tune`과 같이 쓸 수 없다.
- 사례 정답은 "찾은 사례의 실제 원인이 정답 원인과 같은가"로 잰다. 원인은 점수에 쓰지 않고, 증상이 닮은 사례를 찾았는지 확인하는 데만 쓴다.
- 원인 정확도(사례 Top-1)와 문서 적중(응답 런북 2개 안)을 따로 센다. 정답 문서가 여럿이면 다른 원인의 문서만 찾아도 문서는 맞은 것이 되기 때문이다.

test 결과 (MiniLM). "원인 추측"은 RCA 원인 규칙으로 원인을 추측해 가점을 주던 이전 방식이다(11/27에 뺐다).
"EV 가점 없음"은 지금 가중치에서 런북 EV 가점만 0으로 둔 것이다.

| test | RCA 모양 16문항: 원인 추측 → 지금 | 짧은 질문 16문항: 원인 추측 → 지금 |
|---|---|---|
| 사례 원인 Top-1 (구조화) | 13 → 12 | 14 → 14 |
| 사례 원인 Top-1 (하이브리드) | 13 → 12 | 14 → 14 |
| 사례 원인 Recall@3 (하이브리드) | 16 → 16 | 15 → 15 |
| 런북 Recall@1 (EV 가점 없음 → 있음) | 7 → 5 → **7** | 11 → 9 → **12** |
| 런북 Recall@2 (EV 가점 없음 → 있음) | 12 → 8 → **10** | 13 → 11 → **15** |
| 런북 MRR (EV 가점 없음 → 있음) | 0.594 → 0.406 → 0.531 | 0.750 → 0.625 → 0.844 |
| 조치 질문 1위 적중 | - | 3/4 → 4/4 |

런북은 `search_cases`가 내는 2개(`RUNBOOK_MAX`)까지만 본다(Recall@2, MRR도 2위까지). 11/27 전까지는 평가기가 응답에 없는 3위까지 세서(Recall@3)
실제 응답에서 재현되지 않는 숫자였다. 원인 추측 방식의 숫자도 저장된 순위에서 2위까지로 다시 셌다.

dev (RCA 모양 22문항)에서는 사례 Top-1이 20 → **16**으로 test보다 더 떨어졌다. 상위 3건은 21 → 22. 런북 Recall@1은 17 → 10(EV 가점 없음) → 14, Recall@2는 19 → 13 → 17.

- RCA가 쓰는 건 사례(EV-15)뿐이다. 상위 3건 안에는 정답 원인 사례가 그대로 들어가지만 1위는 떨어졌다.
- 사례 1위가 틀린 문항은 대부분 **query에 다른 원인의 증거가 실제로 섞인** 경우다. 예: 메모리 누수 query에
  `"Connection pool exhausted"` 로그가 있으면 커넥션 풀 사례가 1위다. 사실끼리 비교하면 그 사례도 닮았다고 나오고,
  어느 쪽이 원인인지는 RCA가 판단한다. 이걸 맞추려고 원인 규칙을 다시 넣지 않는다.
  사례 증거 종류 겹침을 Dice · Jaccard로 바꿔도 dev 사례 Top-1은 30 · 31(지금 31)로 나아지지 않았다.
- 런북은 EV 가점으로 짧은 질문은 이전보다 나아졌고(Recall@2 13 → 15), RCA 모양 query는 일부만 회복했다(Recall@2 12 → 8 → 10).
  런북은 지금 RCA가 읽지 않고 Knowledge 설명 생성(9 · 10단계)의 재료다.
- 전체 표와 틀린 질문은 `eval/results_test.md`, `eval/results_rca_queries_test.md`에 있다.
- **11/25 통합 테스트 실제 query** (R35~R38, dev): 장애 구간 안에서 RCA가 보낸 auth 1개 · route 3개. 주입한 장애가 서비스 자체 지연이라
  8종 중 자원 부족(자기 구간 병목)을 정답으로 두었다. 사례 1위 2/4(R35 · R36). 잡음 조각 규칙을 만들 때 본 query라 dev에 넣었다.
  틀린 R37 · R38은 `java.io.InterruptedIOException: timeout` 조각 때문에 커넥션 풀 사례가 1위다. 이 줄도 OTel 전송 실패의 스택 줄이지만
  글만으로는 진짜 하위 timeout과 구분할 수 없어 Knowledge에서 빼지 않았다. Log가 OTel 에이전트 로그를 템플릿에서 빼야 고쳐진다.

한계:
- 두 질문셋 모두 Knowledge 담당이 만들었다. RCA 모양 질문은 각 에이전트 코드의 detail 형식을 그대로 썼지만, 증거 조합은 직접 골랐다.
  배포(EV-14) 조각은 아직 내는 에이전트가 없어 형식을 가정했다. 통합 테스트에서 RCA가 실제로 보낸 query를 평가셋에 더해 보완한다.
- test는 이전 버전들에서도 열어 본 적이 있다. 이번 변경(원인 추측 제거, 런북 EV 가점)은 설계 원칙과 dev로 정했지만,
  11/27 작업 중 test를 여러 번 돌렸다(EV 가점 전 · Dice · 상한을 정한 뒤). 상한 0.5와 단어 가중치 하한은 test가 아니라
  경계 조건("EV는 보조 신호")과 실패한 단위 테스트(롤백 질문)로 정했다.
- 시드 사례가 11건(원인당 1~2건)이고 증상이 한 줄 요약이라, 하이브리드가 구조화 검색을 거의 이기지 못한다(dev 사례 Top-1 31 vs 30).
  검색 방식보다 사례 데이터가 모자란 게 크다.
- 시드 사례 11건은 증상이 짧은 한 줄 요약이라, 사례 쪽 증거 종류가 1~3개뿐이다. 종류가 하나뿐인 사례는 그 하나만 겹쳐도 겹침 100%가 된다.
  RCA가 저장하는 실제 사례(증상 · 정리 자료가 긴 것)가 쌓이면 나아진다.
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
[knowledge] search_cases 받음=2026-11-25T10:00:01.174Z 보냄=2026-11-25T10:00:01.177Z (3ms) ts-auth-service INC-20261125-001 msg_id=rca-req-1 → kn-… structured 사례 3건 INC-…,INC-…
[knowledge] store_evaluation 받음=… 보냄=… (2ms) ts-auth-service INC-20261125-001 msg_id=rca-req-2 → - 저장 KN-0012
```

사례 앞의 `structured` · `hybrid`는 그 요청을 어느 검색으로 답했는지다. 하이브리드로 답하면 같은 요청을 정형 검색으로만 매긴 상위 3건을 뒤에 붙인다(#70, 응답에는 넣지 않음).
`같음`(순서까지 같음) · `순서만 다름`(같은 3건) · `다름`(다른 사례가 들어옴) 중 하나다. 걸린 시간 `(…ms)`에는 이 비교 계산도 들어간다.

```
… → kn-… hybrid 사례 3건 INC-a,INC-b,INC-c | 정형 INC-a,INC-x,INC-b 다름
```

비교 집계: `grep "search_cases" <로그 파일> | grep -o "| 정형 .*" | awk '{print $NF}' | sort | uniq -c`

거절은 WARNING `거절 <칸>: <이유>`로 남는다. 필수 인자 누락처럼 MCP 인자 검증에서 막힌 요청은 우리 코드까지 오지 않아 로그가 없다.
뽑을 때: `grep "\[knowledge\] \(search_cases\|store_evaluation\)" <로그 파일>`

## 통합 테스트에서 하이브리드 켜기 (공용 서버, #70)

12/03까지 통합 테스트는 정형 검색으로만 돌았다. 실행 명령에 `KNOWLEDGE_RETRIEVAL`이 없어 기본값 `auto`가 되고,
서버 venv에 `fastembed`가 없어 자동으로 정형 검색으로 넘어갔기 때문이다(시작 로그에 `벡터 검색을 쓰지 않음` 경고 한 줄).

공용 서버 규칙: 파일은 모두 `~/mins` 안에만 둔다(숨은 캐시 포함), GPU 없음(CPU로 충분), 서버 주소는 `127.0.0.1`, 레포 pull은 팀장.

### 준비 (처음 한 번)

1. **fastembed 설치**: 팀 공용 venv를 바꾸므로 팀장과 먼저 맞춘다. 바뀌는 패키지를 `--dry-run`으로 먼저 본다.
   임시 파일과 캐시가 `~/mins` 밖(`/tmp`, `~/.cache/pip`)에 남지 않게 `TMPDIR` · `--no-cache-dir`를 쓴다.

   ```bash
   source ~/mins/env.sh && source ~/mins/aiops-capstone/.venv/bin/activate && cd ~/mins/aiops-capstone
   TMPDIR=$HOME/mins/tmp pip install --dry-run --no-cache-dir "fastembed>=0.4"   # Would install … 확인
   TMPDIR=$HOME/mins/tmp pip install --no-cache-dir "fastembed>=0.4"
   ```

2. **임베딩 모델 받기** (MiniLM, 디스크 약 240MB, `~/mins/models` 아래). 미리 받아 두면 서버 시작이 빨라지고 인터넷 연결도 확인된다.
   `HF_HOME`을 주지 않으면 내려받기 도구가 `~/.cache/huggingface`에 파일을 남길 수 있다. `384`가 나오면 성공.

   ```bash
   KNOWLEDGE_EMBED_CACHE=$HOME/mins/models HF_HOME=$HOME/mins/.cache/huggingface PYTHONPATH=.:agents/knowledge \
     python -c "from knowledge_agent.embedding import build_embedder; print(len(build_embedder().embed_query('테스트')))"
   ```

3. **인덱스는 따로 만들지 않는다.** 서버가 시작할 때 런북 조각과 저장된 사례를 임베딩해 같은 DB(`rehearsal.db`)의
   `doc_chunk` 테이블에 넣는다. 그 뒤에는 바뀐 사례만 다음 검색 때 다시 임베딩한다. 정형 검색은 이 테이블을 쓰지 않는다.
   DB는 SQLite 그대로 쓴다. 사례가 몇십 건이라 pgvector 없이 파이썬 유사도 계산으로 충분하다(검색 1건 수십 ms).

### 실행

지금 쓰는 실행 명령(`~/mins/integ_1125_start.md`)에 환경 변수 3개만 더한다. 나머지(주소 · DB · DATA_DIR)는 그대로다.

```bash
tmux send-keys -t knowledge 'source ~/mins/env.sh && cd ~/mins/aiops-capstone && \
  KNOWLEDGE_RETRIEVAL=hybrid KNOWLEDGE_EMBED_CACHE=$HOME/mins/models HF_HOME=$HOME/mins/.cache/huggingface \
  KNOWLEDGE_HOST=127.0.0.1 KNOWLEDGE_PORT=8104 DATA_DIR=$HOME/mins/knowledge-data \
  KNOWLEDGE_DB_URL=sqlite:////home/ubuntu244/mins/knowledge-data/rehearsal.db \
  PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.server' Enter
```

- `hybrid`는 모델을 못 쓰면 시작할 때 바로 실패한다. `auto`처럼 조용히 정형 검색으로 넘어가지 않아 켜졌는지 헷갈리지 않는다.
- 켜졌는지: 시작 로그에 `[knowledge] 하이브리드 검색 준비: … (sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2)` 한 줄.
  `tmux capture-pane -pt knowledge | grep "하이브리드 검색 준비"`
- 시작 때 모델 로딩과 임베딩에 수 초가 걸린다. 통합 테스트 시작 전에 띄워 두고 위 줄을 확인한다.
- 되돌리기: 같은 명령에서 `KNOWLEDGE_RETRIEVAL` · `KNOWLEDGE_EMBED_CACHE` · `HF_HOME` 세 개를 빼고 다시 띄운다. `doc_chunk` 테이블은 그대로 둬도 된다.

### 응답 시간과 정형 검색 비교 (통합 테스트 뒤)

RCA는 `knowledge.search_cases`를 5초 타임아웃으로 부른다(`agents/rca/rca/clients.py`). 요청 로그의 `(…ms)`가 서버 CPU에서의 실제 응답 시간이다.

```bash
L=<knowledge 요청 로그>   # integ_*_finish.sh 가 남기는 knowledge-requests.log
grep "search_cases" $L | grep -o "([0-9]*ms)" | tr -d '(ms)' | sort -n | awk '{a[NR]=$1} END {print "n="NR, "p50="a[int(NR/2)+1]"ms", "max="a[NR]"ms"}'
grep "search_cases" $L | grep -o "| 정형 .*" | awk '{print $NF}' | sort | uniq -c   # 같음 · 순서만 다름 · 다름
```

참고값 (노트북 CPU, RCA 모양 query 38개): 서버 시작 뒤 첫 검색 764ms(모델 첫 추론), 이후 p50 84ms · 최대 218ms, 비교 계산 추가 약 1ms.
하이브리드 vs 정형 상위 3건은 같음 29 · 다름 9.

## 테스트

```bash
.venv/bin/python -m pytest -q
```

벡터 검색의 PostgreSQL 경로와 실제 모델 품질은 선택 테스트다:

```bash
KNOWLEDGE_TEST_PG_URL=postgresql+psycopg://<user>@localhost/knowledge_vec_test \
KNOWLEDGE_TEST_EMBED=1 .venv/bin/python -m pytest -q tests/test_knowledge_vectors.py
```
