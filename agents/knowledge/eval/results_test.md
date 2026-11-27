# Knowledge 검색 평가 — test (16문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"evidence": 9.0, "service": 3.5, "case_similarity": 4.0, "case_min": 0.5, "keyword": 0.5, "evidence_boost": 0.5, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 14/16 (88%) | 15/16 (94%) |
| 하이브리드 | 14/16 (88%) | 15/16 (94%) |

## 런북 검색 (정답 문서)

search_cases 응답과 같이 상위 2개 문서만 본다.

| 방식 | Recall@1 | Recall@2 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 8/16 (50%) | 11/16 (69%) | 0.5938 | 4/4 (100%) |
| 하이브리드 (EV 가점 없음) | 9/16 (56%) | 11/16 (69%) | 0.625 | 4/4 (100%) |
| 하이브리드 | 12/16 (75%) | 15/16 (94%) | 0.8438 | 4/4 (100%) |

EV 가점: query 증거 종류 중 런북 머리말 `ev_codes`가 다루는 비율 × evidence_boost. 랭킹 보조 신호로만 쓴다 (원인 추측 아님).

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@2 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 14/16 | Q02, Q04, Q06, Q10, Q12, Q14, Q16, Q18, Q20, Q22, Q24, Q26, Q28, Q30 |
| 틀림 | 맞음 | 1/16 | Q32 |
| 맞음 | 틀림 | 0/16 | - |
| 틀림 | 틀림 | 1/16 | Q08 |

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 4/4 (100%) | 4/4 (100%) |
| other | 6/8 (75%) | 6/8 (75%) |
| same | 4/4 (100%) | 4/4 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| Q02 | new | java.lang.OutOfMemoryError: Java heap space, GC overhead limit exceeded | memory_leak → memory_leak, memory_leak | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak |
| Q08 | other | 트래픽이 몰릴 때 replica를 늘려도 되는지, 늘리면 생기는 부작용 | resource_shortage → abnormal_traffic, memory_leak, deploy_regression | RB-ACTION-A1 → RB-CAUSE-resource_shortage, RB-CAUSE-abnormal_traffic |
| Q14 | same | Read timed out while calling ts-inside-payment-service, upstream request timeout | downstream_dependency → downstream_dependency, connection_pool_exhaustion, memory_leak | RB-CAUSE-downstream_dependency → RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-downstream_dependency |
| Q32 | other | 설정만 바꿨는데 rollout undo를 해도 고쳐지지 않음 | config_error → deploy_regression, config_error, deploy_regression | RB-CAUSE-config_error → RB-ACTION-A11, RB-CAUSE-config_error |
