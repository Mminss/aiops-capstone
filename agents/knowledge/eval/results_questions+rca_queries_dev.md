# Knowledge 검색 평가 — dev (34문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"cause": 12.0, "service": 2.0, "case_similarity": 8.0, "case_min": 0.5, "keyword": 0.5, "cause_boost": 0.75, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 33/34 (97%) | 33/34 (97%) |
| 하이브리드 | 33/34 (97%) | 33/34 (97%) |

## 런북 검색 (정답 문서)

| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 7/34 (21%) | 16/34 (47%) | 0.4101 | 1/1 (100%) |
| 하이브리드 | 27/34 (79%) | 32/34 (94%) | 0.8676 | 1/1 (100%) |

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 31/34 | Q01, Q03, Q05, Q09, Q11, Q13, Q15, Q17, Q19, Q21, Q23, Q25, Q27, Q29, Q31, R01, R02, R05, R06, R09, R10, R13, R14, R17, R18, R21, R22, R25, R26, R33, R34 |
| 틀림 | 맞음 | 1/34 | Q07 |
| 맞음 | 틀림 | 2/34 | R29, R30 |
| 틀림 | 틀림 | 0/34 | - |

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 3/4 (75%) | 3/4 (75%) |
| other | 12/12 (100%) | 12/12 (100%) |
| same | 18/18 (100%) | 18/18 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| Q01 | same | 메모리가 몇 시간째 조금씩 늘다가 컨테이너가 재시작됨 | memory_leak → memory_leak, memory_leak, connection_pool_exhaustion | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| Q07 | new | 요청이 평소의 두 배로 늘면서 메모리와 CPU가 함께 오름 | resource_shortage → memory_leak, memory_leak, abnormal_traffic | RB-CAUSE-resource_shortage, RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| Q09 | same | 새 버전 롤아웃 5분 뒤부터 5xx 비율이 올라감 | deploy_regression → deploy_regression, deploy_regression | RB-CAUSE-deploy_regression → RB-ACTION-A12, RB-CAUSE-deploy_regression, RB-ACTION-A11 |
| R01 | same | 10분 안 SLO 위반 예측 (확률 0.81) · mem_mib 412MiB → 810MiB, 20분간 우상향 · 재시작 20분간 3회 · ts-order-service-7c9f-x2k OOMKilled 2회 (처음 2026-11-25T10:05:12.000Z) | memory_leak → memory_leak, memory_leak, deploy_regression | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| R09 | same | 지연 1h 소진율 15.2배 (경계 14.4) · ts-payment-service -> ts-inside-payment-service p95 2400ms (baseline 300ms, 8.00배) · T0057 "Read timed out <*>" 5분 40회 (평소 1회) | downstream_dependency → downstream_dependency, connection_pool_exhaustion, resource_shortage | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-downstream_dependency, RB-CAUSE-connection_pool_exhaustion |
| R29 | same | 가용성 1h 소진율 18.0배 (경계 14.4) · T0120 "Failed to bind properties under 'spring.datasource.url' <*>" 5분 12회 (평소 0회) · ts-seat-service-77c-k2m BackOff 5회 (처음 2026-11-25T10:05:12.000Z) | config_error → config_error | RB-CAUSE-config_error → RB-CAUSE-memory_leak, RB-ACTION-A3, RB-CAUSE-connection_pool_exhaustion |
| R30 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · T0121 "APPLICATION FAILED TO START <*>" 5분 8회 (평소 0회) · ts-order-service-7c9f-x2k BackOff 4회 (처음 2026-11-25T10:05:12.000Z) · 재시작 20분간 4회 · T0057 "Read timed out <*>" 5분 5회 (평소 1회) | config_error → config_error, connection_pool_exhaustion, downstream_dependency | RB-CAUSE-config_error → RB-ACTION-A1, RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-downstream_dependency |
