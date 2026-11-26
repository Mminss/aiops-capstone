# Knowledge 검색 평가 — test (16문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"case_similarity": 8.0, "case_min": 0.5, "keyword": 1.0, "cause_boost": 0.15, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 13/16 (81%) | 15/16 (94%) |
| 하이브리드 | 13/16 (81%) | 15/16 (94%) |

## 런북 검색 (정답 문서)

| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 8/16 (50%) | 13/16 (81%) | 0.6792 | 4/4 (100%) |
| 하이브리드 | 13/16 (81%) | 16/16 (100%) | 0.9062 | 4/4 (100%) |

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 13/16 | Q02, Q04, Q06, Q10, Q12, Q14, Q16, Q20, Q22, Q24, Q26, Q28, Q30 |
| 틀림 | 맞음 | 3/16 | Q08, Q18, Q32 |
| 맞음 | 틀림 | 0/16 | - |
| 틀림 | 틀림 | 0/16 | - |

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 4/4 (100%) | 4/4 (100%) |
| other | 5/8 (62%) | 5/8 (62%) |
| same | 4/4 (100%) | 4/4 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| Q08 | other | 트래픽이 몰릴 때 replica를 늘려도 되는지, 늘리면 생기는 부작용 | resource_shortage → memory_leak, deploy_regression, abnormal_traffic | RB-ACTION-A1 → RB-CAUSE-resource_shortage, RB-ACTION-A1, RB-ACTION-A3 |
| Q10 | new | NullPointerException in ContactsController.create, first seen right after the v1.3.0 rollout | deploy_regression → deploy_regression, deploy_regression, memory_leak | RB-CAUSE-deploy_regression → RB-ACTION-A12, RB-CAUSE-deploy_regression, RB-ACTION-A11 |
| Q18 | other | DB 연결을 기다리는 요청이 쌓이면서 지연이 늘어남 | connection_pool_exhaustion → config_error, connection_pool_exhaustion, connection_pool_exhaustion | RB-CAUSE-connection_pool_exhaustion → RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-resource_shortage, RB-ACTION-A1 |
| Q32 | other | 설정만 바꿨는데 rollout undo를 해도 고쳐지지 않음 | config_error → deploy_regression, deploy_regression, config_error | RB-CAUSE-config_error → RB-ACTION-A11, RB-CAUSE-config_error, RB-CAUSE-deploy_regression |
