# Knowledge 검색 평가 — test (16문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"cause": 12.0, "service": 5.0, "case_similarity": 4.0, "case_min": 0.5, "keyword": 0.5, "cause_boost": 0.75, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 14/16 (88%) | 16/16 (100%) |
| 하이브리드 | 13/16 (81%) | 16/16 (100%) |

## 런북 검색 (정답 문서)

| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 8/16 (50%) | 13/16 (81%) | 0.6792 | 4/4 (100%) |
| 하이브리드 | 11/16 (69%) | 15/16 (94%) | 0.8177 | 4/4 (100%) |

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 13/16 | Q02, Q04, Q06, Q10, Q12, Q14, Q16, Q18, Q20, Q22, Q24, Q26, Q30 |
| 틀림 | 맞음 | 2/16 | Q08, Q28 |
| 맞음 | 틀림 | 0/16 | - |
| 틀림 | 틀림 | 1/16 | Q32 |

## Context Builder (LLM 입력, 9단계)

실제 search_cases 응답(사례 3건 · 런북 2개)을 build_context 로 정리했을 때 정답이 남는지와 크기.

| | 검색 응답 | LLM 입력 |
|---|---|---|
| 정답 원인 사례 포함 | 16/16 (100%) | 16/16 (100%) |
| 정답 런북 문서 포함 | 14/16 (88%) | 14/16 (88%) |

- 정리하면서 잃은 정답: 없음
- 토큰(어림값): 평균 409 · 최대 500 (예산 3000, 넘은 문항 0)
- 예산 · 개수 상한으로 뺀 항목: 0개

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 4/4 (100%) | 4/4 (100%) |
| other | 6/8 (75%) | 5/8 (62%) |
| same | 4/4 (100%) | 4/4 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| Q02 | new | java.lang.OutOfMemoryError: Java heap space, GC overhead limit exceeded | memory_leak → memory_leak, memory_leak | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| Q08 | other | 트래픽이 몰릴 때 replica를 늘려도 되는지, 늘리면 생기는 부작용 | resource_shortage → abnormal_traffic, resource_shortage, memory_leak | RB-ACTION-A1 → RB-CAUSE-resource_shortage, RB-ACTION-A1, RB-CAUSE-abnormal_traffic |
| Q10 | new | NullPointerException in ContactsController.create, first seen right after the v1.3.0 rollout | deploy_regression → deploy_regression, deploy_regression, memory_leak | RB-CAUSE-deploy_regression → RB-ACTION-A12, RB-CAUSE-deploy_regression, RB-ACTION-A11 |
| Q14 | same | Read timed out while calling ts-inside-payment-service, upstream request timeout | downstream_dependency → downstream_dependency, connection_pool_exhaustion, connection_pool_exhaustion | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-downstream_dependency |
| Q28 | other | 의심 트래픽을 NetworkPolicy로 막아도 되는지 | abnormal_traffic → resource_shortage, abnormal_traffic, memory_leak | RB-CAUSE-abnormal_traffic, RB-POLICY-action_approval → RB-CAUSE-abnormal_traffic, RB-ACTION-A1, RB-CAUSE-resource_shortage |
| Q32 | other | 설정만 바꿨는데 rollout undo를 해도 고쳐지지 않음 | config_error → deploy_regression, deploy_regression, config_error | RB-CAUSE-config_error → RB-ACTION-A11, RB-CAUSE-deploy_regression, RB-ACTION-A12 |
