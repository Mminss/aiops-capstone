# Knowledge 검색 평가 — dev (22문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"cause": 12.0, "service": 2.0, "case_similarity": 8.0, "case_min": 0.5, "keyword": 0.5, "cause_boost": 0.75, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 20/22 (91%) | 21/22 (95%) |
| 하이브리드 | 20/22 (91%) | 21/22 (95%) |

## 런북 검색 (정답 문서)

| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 2/22 (9%) | 8/22 (36%) | 0.3246 | 0/0 (0%) |
| 하이브리드 | 17/22 (77%) | 20/22 (91%) | 0.8333 | 0/0 (0%) |

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 18/22 | R01, R02, R05, R06, R09, R10, R13, R14, R17, R18, R21, R22, R25, R26, R33, R34, R35, R36 |
| 틀림 | 맞음 | 2/22 | R37, R38 |
| 맞음 | 틀림 | 2/22 | R29, R30 |
| 틀림 | 틀림 | 0/22 | - |

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| other | 7/7 (100%) | 7/7 (100%) |
| same | 13/15 (87%) | 13/15 (87%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| R01 | same | 10분 안 SLO 위반 예측 (확률 0.81) · mem_mib 412MiB → 810MiB, 20분간 우상향 · 재시작 20분간 3회 · ts-order-service-7c9f-x2k OOMKilled 2회 (처음 2026-11-25T10:05:12.000Z) | memory_leak → memory_leak, memory_leak, deploy_regression | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| R09 | same | 지연 1h 소진율 15.2배 (경계 14.4) · ts-payment-service -> ts-inside-payment-service p95 2400ms (baseline 300ms, 8.00배) · T0057 "Read timed out <*>" 5분 40회 (평소 1회) | downstream_dependency → downstream_dependency, connection_pool_exhaustion, resource_shortage | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-downstream_dependency, RB-CAUSE-connection_pool_exhaustion |
| R29 | same | 가용성 1h 소진율 18.0배 (경계 14.4) · T0120 "Failed to bind properties under 'spring.datasource.url' <*>" 5분 12회 (평소 0회) · ts-seat-service-77c-k2m BackOff 5회 (처음 2026-11-25T10:05:12.000Z) | config_error → config_error | RB-CAUSE-config_error → RB-CAUSE-memory_leak, RB-ACTION-A3, RB-CAUSE-connection_pool_exhaustion |
| R30 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · T0121 "APPLICATION FAILED TO START <*>" 5분 8회 (평소 0회) · ts-order-service-7c9f-x2k BackOff 4회 (처음 2026-11-25T10:05:12.000Z) · 재시작 20분간 4회 · T0057 "Read timed out <*>" 5분 5회 (평소 1회) | config_error → config_error, connection_pool_exhaustion, downstream_dependency | RB-CAUSE-config_error → RB-ACTION-A1, RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-downstream_dependency |
| R37 | same | p99_ms 25ms → 4940ms, 20분간 우상향 · p99_ms 25ms → 5312ms, 20분간 우상향 · p99_ms 25ms → 4933ms, 20분간 우상향 · p99_ms 25ms → 7357ms, 20분간 우상향 · 지연 1h 소진율 14.43배 (경계 14.4) · p99_ms 25ms → 7372ms, 20분간 우상향 · T0072 "at <*>" 23분 13회 (평소 0회) · T0070 "[otel.javaagent <TIME>:<NUM> +<NUM>] [OkHttp http://otel-collector-opentelemetry" 23분 1회 (평소 0회) · T0071 "java.io.InterruptedIOException: timeout" 23분 1회 (평소 0회) · T0073 "Caused by: java.io.IOException: Canceled" 23분 1회 (평소 0회) · T0074 "... <NUM> more" 23분 1회 (평소 0회) · ts-gateway-service -> ts-route-service p95 321.837ms (baseline 14.4194ms, 22.32배) · ts-basic-service -> ts-route-service p95 145.218ms (baseline 10ms, 14.52배) | resource_shortage → connection_pool_exhaustion, resource_shortage, downstream_dependency | RB-CAUSE-resource_shortage → RB-CAUSE-resource_shortage, RB-ACTION-A1, RB-CAUSE-connection_pool_exhaustion |
| R38 | same | p99_ms 2456ms → 10000ms, 20분간 우상향 · T0072 "at <*>" 20분 162회 (평소 0회) · T0074 "... <NUM> more" 20분 12회 (평소 0회) · T0070 "[otel.javaagent <TIME>:<NUM> +<NUM>] [OkHttp http://otel-collector-opentelemetry" 20분 11회 (평소 0회) · T0071 "java.io.InterruptedIOException: timeout" 20분 11회 (평소 0회) · T0073 "Caused by: <*> <*>" 20분 11회 (평소 0회) | resource_shortage → connection_pool_exhaustion, connection_pool_exhaustion, downstream_dependency | RB-CAUSE-resource_shortage → RB-ACTION-A1, RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-resource_shortage |
