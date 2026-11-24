# Knowledge 검색 평가 — test (16문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"cause": 12.0, "service": 5.0, "case_similarity": 4.0, "case_min": 0.5, "keyword": 0.5, "cause_boost": 0.75, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 13/16 (81%) | 15/16 (94%) |
| 하이브리드 | 13/16 (81%) | 15/16 (94%) |

## 런북 검색 (정답 문서)

| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 1/16 (6%) | 5/16 (31%) | 0.2413 | 0/0 (0%) |
| 하이브리드 | 8/16 (50%) | 13/16 (81%) | 0.6687 | 0/0 (0%) |

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 11/16 | R03, R07, R08, R11, R12, R15, R19, R23, R27, R28, R31 |
| 틀림 | 맞음 | 2/16 | R04, R16 |
| 맞음 | 틀림 | 2/16 | R24, R32 |
| 틀림 | 틀림 | 1/16 | R20 |

## Context Builder (LLM 입력, 9단계)

실제 search_cases 응답(사례 3건 · 런북 2개)을 build_context 로 정리했을 때 정답이 남는지와 크기.

| | 검색 응답 | LLM 입력 |
|---|---|---|
| 정답 원인 사례 포함 | 15/16 (94%) | 15/16 (94%) |
| 정답 런북 문서 포함 | 13/16 (81%) | 13/16 (81%) |

- 정리하면서 잃은 정답: 없음
- 토큰(어림값): 평균 439 · 최대 499 (예산 3000, 넘은 문항 0)
- 예산 · 개수 상한으로 뺀 항목: 0개

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 7/8 (88%) | 7/8 (88%) |
| other | 4/6 (67%) | 4/6 (67%) |
| same | 2/2 (100%) | 2/2 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| R03 | same | mem_mib 500MiB → 980MiB, 20분간 우상향 · T0311 "OOMKilled container <*>" 10분 1회 (평소 0회) · 재시작 20분간 4회 · 10분 안 SLO 위반 예측 (확률 0.81) | memory_leak → memory_leak, memory_leak, downstream_dependency | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| R04 | new | p99_ms 240ms → 1180ms, 20분간 우상향 · mem_mib 300MiB → 690MiB, 20분간 우상향 · cpu_cores 1코어 → 2코어, 20분간 우상향 · ts-food-service-9a1-c3d OOMKilled 1회 (처음 2026-11-25T10:05:12.000Z) · T0042 "Connection pool exhausted <*>" 10분 12회 (평소 3회) | memory_leak → connection_pool_exhaustion, memory_leak, memory_leak | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| R07 | other | p99_ms 240ms → 1180ms, 20분간 우상향 · ts-ui-dashboard -> ts-auth-service p95 2100ms (baseline 190ms, 11.05배) · cpu_cores 1코어 → 3코어, 20분간 우상향 · 10분 안 SLO 위반 예측 (확률 0.81) | resource_shortage → resource_shortage, deploy_regression, memory_leak | RB-CAUSE-resource_shortage → RB-ACTION-A1, RB-CAUSE-resource_shortage, RB-CAUSE-memory_leak |
| R08 | new | 지연 1h 소진율 15.2배 (경계 14.4) · rps 150rps → 260rps, 20분간 우상향 · cpu_cores 1코어 → 2코어, 20분간 우상향 · ts-ui-dashboard -> ts-contacts-service p95 1200ms (baseline 160ms, 7.50배) · T0057 "Read timed out <*>" 5분 9회 (평소 1회) | resource_shortage → resource_shortage, connection_pool_exhaustion, downstream_dependency | RB-CAUSE-resource_shortage → RB-ACTION-A1, RB-CAUSE-resource_shortage, RB-CAUSE-connection_pool_exhaustion |
| R11 | other | p99_ms 240ms → 1180ms, 20분간 우상향 · ts-route-service -> ts-station-service p95 2600ms (baseline 140ms, 18.57배) · T0057 "Read timed out <*>" 5분 33회 (평소 1회) · 10분 안 SLO 위반 예측 (확률 0.81) | downstream_dependency → downstream_dependency, connection_pool_exhaustion, node_issue | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-downstream_dependency, RB-CAUSE-connection_pool_exhaustion |
| R16 | other | 지연 1h 소진율 15.2배 (경계 14.4) · T0045 "Unable to acquire JDBC Connection <*>" 10분 37회 (평소 0회) · T0057 "Read timed out <*>" 5분 20회 (평소 1회) · mem_mib 410MiB → 470MiB, 20분간 우상향 · ts-payment-service -> ts-inside-payment-service p95 900ms (baseline 300ms, 3.00배) | connection_pool_exhaustion → downstream_dependency, connection_pool_exhaustion, connection_pool_exhaustion | RB-CAUSE-connection_pool_exhaustion → RB-CAUSE-connection_pool_exhaustion, RB-ACTION-A1, RB-CAUSE-downstream_dependency |
| R20 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · 10분 안 SLO 위반 예측 (확률 0.81) · ts-seat-service-77c-k2m NodeNotReady 1회 (처음 2026-11-25T10:05:12.000Z) · 재시작 20분간 3회 · mem_mib 600MiB → 640MiB, 20분간 우상향 | node_issue → memory_leak, memory_leak, config_error | RB-CAUSE-node_issue → RB-CAUSE-memory_leak, RB-ACTION-A3, RB-ACTION-A7 |
| R24 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · rps 120rps → 1600rps, 20분간 우상향 · T0715 "too many login attempts from 203.0.113.9 <*>" 10분 800회 (평소 3회) · p99_ms 240ms → 1180ms, 20분간 우상향 · cpu_cores 1코어 → 2코어, 20분간 우상향 | abnormal_traffic → abnormal_traffic, resource_shortage, deploy_regression | RB-CAUSE-abnormal_traffic → RB-ACTION-A1, RB-CAUSE-resource_shortage, RB-CAUSE-deploy_regression |
| R32 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · T0123 "Missing property: payment.gateway.key <*>" 5분 15회 (평소 0회) · 재시작 20분간 3회 · ts-payment-service-8e1-f4g BackOff 3회 (처음 2026-11-25T10:05:12.000Z) · mem_mib 410MiB → 450MiB, 20분간 우상향 | config_error → config_error, memory_leak, memory_leak | RB-CAUSE-config_error → RB-CAUSE-memory_leak, RB-ACTION-A3, RB-ACTION-A7 |
