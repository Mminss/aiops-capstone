# Knowledge 검색 평가 — dev (16문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"evidence": 9.0, "service": 3.5, "case_similarity": 4.0, "case_min": 0.5, "keyword": 0.5, "evidence_boost": 0.5, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 14/16 (88%) | 16/16 (100%) |
| 하이브리드 | 15/16 (94%) | 16/16 (100%) |

## 런북 검색 (정답 문서)

search_cases 응답과 같이 상위 2개 문서만 본다.

| 방식 | Recall@1 | Recall@2 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 7/16 (44%) | 10/16 (62%) | 0.5312 | 1/1 (100%) |
| 하이브리드 (EV 가점 없음) | 9/16 (56%) | 12/16 (75%) | 0.6562 | 1/1 (100%) |
| 하이브리드 | 13/16 (81%) | 15/16 (94%) | 0.875 | 1/1 (100%) |

EV 가점: query 증거 종류 중 런북 머리말 `ev_codes`가 다루는 비율 × evidence_boost. 랭킹 보조 신호로만 쓴다 (원인 추측 아님).

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@2 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 14/16 | Q01, Q03, Q05, Q07, Q09, Q11, Q17, Q19, Q21, Q23, Q25, Q27, Q29, Q31 |
| 틀림 | 맞음 | 1/16 | Q15 |
| 맞음 | 틀림 | 1/16 | Q13 |
| 틀림 | 틀림 | 0/16 | - |

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 2/4 (50%) | 3/4 (75%) |
| other | 5/5 (100%) | 5/5 (100%) |
| same | 7/7 (100%) | 7/7 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| Q01 | same | 메모리가 몇 시간째 조금씩 늘다가 컨테이너가 재시작됨 | memory_leak → memory_leak, memory_leak, connection_pool_exhaustion | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak |
| Q13 | other | 우리 서비스 자원은 멀쩡한데 payment 호출 구간에서만 시간이 오래 걸림 | downstream_dependency → downstream_dependency, connection_pool_exhaustion, memory_leak | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-resource_shortage |
| Q15 | new | p99 상승 · 자기 CPU 정상 · 하위 ts-station-food-service span 지연 · 연결 실패 로그 증가 | downstream_dependency → resource_shortage, downstream_dependency, connection_pool_exhaustion | RB-CAUSE-downstream_dependency → RB-CAUSE-resource_shortage, RB-CAUSE-downstream_dependency |
