# Knowledge 검색 평가 — dev (16문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"case_similarity": 8.0, "case_min": 0.5, "keyword": 1.0, "cause_boost": 0.15, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 13/16 (81%) | 15/16 (94%) |
| 하이브리드 | 14/16 (88%) | 15/16 (94%) |

## 런북 검색 (정답 문서)

| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 7/16 (44%) | 12/16 (75%) | 0.623 | 1/1 (100%) |
| 하이브리드 | 12/16 (75%) | 16/16 (100%) | 0.875 | 1/1 (100%) |

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 14/16 | Q01, Q03, Q05, Q09, Q11, Q13, Q15, Q17, Q19, Q21, Q23, Q25, Q27, Q29 |
| 틀림 | 맞음 | 2/16 | Q07, Q31 |
| 맞음 | 틀림 | 0/16 | - |
| 틀림 | 틀림 | 0/16 | - |

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 2/4 (50%) | 3/4 (75%) |
| other | 4/5 (80%) | 4/5 (80%) |
| same | 7/7 (100%) | 7/7 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| Q01 | same | 메모리가 몇 시간째 조금씩 늘다가 컨테이너가 재시작됨 | memory_leak → memory_leak, memory_leak, connection_pool_exhaustion | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| Q07 | new | 요청이 평소의 두 배로 늘면서 메모리와 CPU가 함께 오름 | resource_shortage → memory_leak, resource_shortage, memory_leak | RB-CAUSE-resource_shortage, RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-resource_shortage, RB-CAUSE-memory_leak |
| Q13 | other | 우리 서비스 자원은 멀쩡한데 payment 호출 구간에서만 시간이 오래 걸림 | downstream_dependency → downstream_dependency, memory_leak, connection_pool_exhaustion | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-downstream_dependency, RB-POLICY-action_approval |
| Q15 | new | p99 상승 · 자기 CPU 정상 · 하위 ts-station-food-service span 지연 · 연결 실패 로그 증가 | downstream_dependency → downstream_dependency, resource_shortage, connection_pool_exhaustion | RB-CAUSE-downstream_dependency → RB-CAUSE-resource_shortage, RB-CAUSE-downstream_dependency, RB-CAUSE-connection_pool_exhaustion |
| Q31 | other | pods fail at startup after an env var change and keep restarting | config_error → deploy_regression, connection_pool_exhaustion, node_issue | RB-CAUSE-config_error → RB-CAUSE-config_error, RB-ACTION-A12, RB-ACTION-A7 |
