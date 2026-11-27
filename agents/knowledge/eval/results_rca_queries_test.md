# Knowledge 검색 평가 — test (16문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"evidence": 9.0, "service": 3.5, "case_similarity": 4.0, "case_min": 0.5, "keyword": 0.5, "evidence_boost": 0.5, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 12/16 (75%) | 16/16 (100%) |
| 하이브리드 | 12/16 (75%) | 16/16 (100%) |

## 런북 검색 (정답 문서)

search_cases 응답과 같이 상위 2개 문서만 본다.

| 방식 | Recall@1 | Recall@2 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 1/16 (6%) | 3/16 (19%) | 0.125 | 0/0 (0%) |
| 하이브리드 (EV 가점 없음) | 5/16 (31%) | 8/16 (50%) | 0.4062 | 0/0 (0%) |
| 하이브리드 | 7/16 (44%) | 10/16 (62%) | 0.5312 | 0/0 (0%) |

EV 가점: query 증거 종류 중 런북 머리말 `ev_codes`가 다루는 비율 × evidence_boost. 랭킹 보조 신호로만 쓴다 (원인 추측 아님).

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@2 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 9/16 | R03, R07, R08, R15, R19, R23, R27, R28, R31 |
| 틀림 | 맞음 | 1/16 | R16 |
| 맞음 | 틀림 | 3/16 | R11, R12, R24 |
| 틀림 | 틀림 | 3/16 | R04, R20, R32 |

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 7/8 (88%) | 7/8 (88%) |
| other | 3/6 (50%) | 3/6 (50%) |
| same | 2/2 (100%) | 2/2 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| R04 | new | p99_ms 240ms → 1180ms, 20분간 우상향 · mem_mib 300MiB → 690MiB, 20분간 우상향 · cpu_cores 1코어 → 2코어, 20분간 우상향 · ts-food-service-9a1-c3d OOMKilled 1회 (처음 2026-11-25T10:05:12.000Z) · T0042 "Connection pool exhausted <*>" 10분 12회 (평소 3회) | memory_leak → connection_pool_exhaustion, connection_pool_exhaustion, memory_leak | RB-CAUSE-memory_leak → RB-CAUSE-connection_pool_exhaustion, RB-ACTION-A1 |
| R07 | other | p99_ms 240ms → 1180ms, 20분간 우상향 · ts-ui-dashboard -> ts-auth-service p95 2100ms (baseline 190ms, 11.05배) · cpu_cores 1코어 → 3코어, 20분간 우상향 · 10분 안 SLO 위반 예측 (확률 0.81) | resource_shortage → resource_shortage, deploy_regression, connection_pool_exhaustion | RB-CAUSE-resource_shortage → RB-ACTION-A1, RB-CAUSE-resource_shortage |
| R08 | new | 지연 1h 소진율 15.2배 (경계 14.4) · rps 150rps → 260rps, 20분간 우상향 · cpu_cores 1코어 → 2코어, 20분간 우상향 · ts-ui-dashboard -> ts-contacts-service p95 1200ms (baseline 160ms, 7.50배) · T0057 "Read timed out <*>" 5분 9회 (평소 1회) | resource_shortage → resource_shortage, downstream_dependency, connection_pool_exhaustion | RB-CAUSE-resource_shortage → RB-ACTION-A1, RB-CAUSE-resource_shortage |
| R11 | other | p99_ms 240ms → 1180ms, 20분간 우상향 · ts-route-service -> ts-station-service p95 2600ms (baseline 140ms, 18.57배) · T0057 "Read timed out <*>" 5분 33회 (평소 1회) · 10분 안 SLO 위반 예측 (확률 0.81) | downstream_dependency → downstream_dependency, connection_pool_exhaustion, node_issue | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-resource_shortage |
| R12 | new | 지연 1h 소진율 15.2배 (경계 14.4) · ts-basic-service -> ts-price-service p95 3100ms (baseline 260ms, 11.92배) · T0070 "I/O error on GET request for http://ts-price-service <*>" 10분 18회 (평소 0회) · 재시작 20분간 1회 · mem_mib 300MiB → 380MiB, 20분간 우상향 | downstream_dependency → downstream_dependency, connection_pool_exhaustion, memory_leak | RB-CAUSE-downstream_dependency → RB-CAUSE-resource_shortage, RB-CAUSE-memory_leak |
| R16 | other | 지연 1h 소진율 15.2배 (경계 14.4) · T0045 "Unable to acquire JDBC Connection <*>" 10분 37회 (평소 0회) · T0057 "Read timed out <*>" 5분 20회 (평소 1회) · mem_mib 410MiB → 470MiB, 20분간 우상향 · ts-payment-service -> ts-inside-payment-service p95 900ms (baseline 300ms, 3.00배) | connection_pool_exhaustion → downstream_dependency, connection_pool_exhaustion, connection_pool_exhaustion | RB-CAUSE-connection_pool_exhaustion → RB-CAUSE-connection_pool_exhaustion, RB-ACTION-A1 |
| R20 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · 10분 안 SLO 위반 예측 (확률 0.81) · ts-seat-service-77c-k2m NodeNotReady 1회 (처음 2026-11-25T10:05:12.000Z) · 재시작 20분간 3회 · mem_mib 600MiB → 640MiB, 20분간 우상향 | node_issue → memory_leak, memory_leak, node_issue | RB-CAUSE-node_issue → RB-CAUSE-memory_leak, RB-ACTION-A3 |
| R24 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · rps 120rps → 1600rps, 20분간 우상향 · T0715 "too many login attempts from 203.0.113.9 <*>" 10분 800회 (평소 3회) · p99_ms 240ms → 1180ms, 20분간 우상향 · cpu_cores 1코어 → 2코어, 20분간 우상향 | abnormal_traffic → abnormal_traffic, resource_shortage, deploy_regression | RB-CAUSE-abnormal_traffic → RB-CAUSE-resource_shortage, RB-ACTION-A1 |
| R31 | new | 가용성 1h 소진율 18.0배 (경계 14.4) · T0122 "Error creating bean with name 'dataSource': invalid value for property url" 5분 9회 (평소 0회) · ts-news-service-1a2-b3c CrashLoopBackOff 3회 (처음 2026-11-25T10:05:12.000Z) | config_error → config_error, deploy_regression, deploy_regression | RB-CAUSE-config_error → RB-CAUSE-deploy_regression, RB-CAUSE-config_error |
| R32 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · T0123 "Missing property: payment.gateway.key <*>" 5분 15회 (평소 0회) · 재시작 20분간 3회 · ts-payment-service-8e1-f4g BackOff 3회 (처음 2026-11-25T10:05:12.000Z) · mem_mib 410MiB → 450MiB, 20분간 우상향 | config_error → memory_leak, config_error, memory_leak | RB-CAUSE-config_error → RB-CAUSE-memory_leak, RB-ACTION-A3 |
