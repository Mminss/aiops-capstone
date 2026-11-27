# Knowledge 검색 평가 — dev (38문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"evidence": 9.0, "service": 3.5, "case_similarity": 4.0, "case_min": 0.5, "keyword": 0.5, "evidence_boost": 0.5, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 30/38 (79%) | 38/38 (100%) |
| 하이브리드 | 31/38 (82%) | 38/38 (100%) |

## 런북 검색 (정답 문서)

search_cases 응답과 같이 상위 2개 문서만 본다.

| 방식 | Recall@1 | Recall@2 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 9/38 (24%) | 17/38 (45%) | 0.3421 | 1/1 (100%) |
| 하이브리드 (EV 가점 없음) | 19/38 (50%) | 25/38 (66%) | 0.5789 | 1/1 (100%) |
| 하이브리드 | 27/38 (71%) | 32/38 (84%) | 0.7763 | 1/1 (100%) |

EV 가점: query 증거 종류 중 런북 머리말 `ev_codes`가 다루는 비율 × evidence_boost. 랭킹 보조 신호로만 쓴다 (원인 추측 아님).

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@2 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 26/38 | Q01, Q03, Q05, Q07, Q09, Q11, Q17, Q19, Q21, Q23, Q25, Q27, Q29, Q31, R01, R05, R06, R13, R14, R17, R18, R21, R25, R26, R35, R36 |
| 틀림 | 맞음 | 6/38 | Q15, R10, R33, R34, R37, R38 |
| 맞음 | 틀림 | 5/38 | Q13, R09, R22, R29, R30 |
| 틀림 | 틀림 | 1/38 | R02 |

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 2/4 (50%) | 3/4 (75%) |
| other | 10/12 (83%) | 10/12 (83%) |
| same | 18/22 (82%) | 18/22 (82%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| Q01 | same | 메모리가 몇 시간째 조금씩 늘다가 컨테이너가 재시작됨 | memory_leak → memory_leak, memory_leak, connection_pool_exhaustion | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak |
| Q13 | other | 우리 서비스 자원은 멀쩡한데 payment 호출 구간에서만 시간이 오래 걸림 | downstream_dependency → downstream_dependency, connection_pool_exhaustion, memory_leak | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-resource_shortage |
| Q15 | new | p99 상승 · 자기 CPU 정상 · 하위 ts-station-food-service span 지연 · 연결 실패 로그 증가 | downstream_dependency → resource_shortage, downstream_dependency, connection_pool_exhaustion | RB-CAUSE-downstream_dependency → RB-CAUSE-resource_shortage, RB-CAUSE-downstream_dependency |
| R02 | other | 지연 1h 소진율 15.2배 (경계 14.4) · mem_mib 380MiB → 760MiB, 20분간 우상향 · T0518 "java.lang.OutOfMemoryError: Java heap space" 10분 6회 (평소 0회) · T0057 "Read timed out <*>" 5분 40회 (평소 1회) · ts-route-service-5d8c-q7m BackOff 3회 (처음 2026-11-25T10:05:12.000Z) | memory_leak → downstream_dependency, connection_pool_exhaustion, memory_leak | RB-CAUSE-memory_leak → RB-ACTION-A1, RB-CAUSE-connection_pool_exhaustion |
| R09 | same | 지연 1h 소진율 15.2배 (경계 14.4) · ts-payment-service -> ts-inside-payment-service p95 2400ms (baseline 300ms, 8.00배) · T0057 "Read timed out <*>" 5분 40회 (평소 1회) | downstream_dependency → downstream_dependency, connection_pool_exhaustion, resource_shortage | RB-CAUSE-downstream_dependency → RB-ACTION-A1, RB-CAUSE-connection_pool_exhaustion |
| R10 | other | 지연 1h 소진율 15.2배 (경계 14.4) · p99_ms 240ms → 1180ms, 20분간 우상향 · ts-route-service -> ts-station-service p95 1800ms (baseline 150ms, 12.00배) · T0063 "Connection refused: ts-station-service:12345" 10분 25회 (평소 0회) · cpu_cores 1코어 → 2코어, 20분간 우상향 | downstream_dependency → resource_shortage, downstream_dependency, connection_pool_exhaustion | RB-CAUSE-downstream_dependency → RB-CAUSE-downstream_dependency, RB-CAUSE-connection_pool_exhaustion |
| R22 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · 지연 1h 소진율 15.2배 (경계 14.4) · rps 150rps → 1400rps, 20분간 우상향 · T0710 "429 Too Many Requests from 198.51.100.23 <*>" 10분 600회 (평소 0회) · cpu_cores 1코어 → 2코어, 20분간 우상향 | abnormal_traffic → abnormal_traffic, resource_shortage, connection_pool_exhaustion | RB-CAUSE-abnormal_traffic → RB-CAUSE-resource_shortage, RB-ACTION-A1 |
| R29 | same | 가용성 1h 소진율 18.0배 (경계 14.4) · T0120 "Failed to bind properties under 'spring.datasource.url' <*>" 5분 12회 (평소 0회) · ts-seat-service-77c-k2m BackOff 5회 (처음 2026-11-25T10:05:12.000Z) | config_error → config_error, memory_leak, memory_leak | RB-CAUSE-config_error → RB-CAUSE-deploy_regression, RB-CAUSE-memory_leak |
| R30 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · T0121 "APPLICATION FAILED TO START <*>" 5분 8회 (평소 0회) · ts-order-service-7c9f-x2k BackOff 4회 (처음 2026-11-25T10:05:12.000Z) · 재시작 20분간 4회 · T0057 "Read timed out <*>" 5분 5회 (평소 1회) | config_error → config_error, connection_pool_exhaustion, memory_leak | RB-CAUSE-config_error → RB-ACTION-A6, RB-CAUSE-memory_leak |
| R33 | same | OutOfMemory 경고 증가 (전조 패턴) · T0042 "Connection pool exhausted <*>" 10분 52회 (평소 3회) · T0311 "OOMKilled container <*>" 10분 1회 (평소 0회) · ts-order-service-7c9f-x2k BackOff 3회 (처음 2026-11-03T05:18:42.000Z) · ts-order-service -> ts-payment-service p95 latency 증가 (고정 Mock 샘플) | memory_leak → connection_pool_exhaustion, memory_leak, memory_leak | RB-CAUSE-memory_leak → RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-memory_leak |
| R34 | same | OutOfMemory 경고 증가 (전조 패턴) · 10분 안 SLO 위반 예측 (확률 0.78) · mem_mib 412MiB → 810MiB, 20분간 우상향 · T0042 "Connection pool exhausted <*>" 10분 52회 (평소 3회) · T0311 "OOMKilled container <*>" 10분 1회 (평소 0회) · ts-order-service-7c9f-x2k BackOff 3회 (처음 2026-11-03T05:18:42.000Z) · ts-order-service -> ts-payment-service p95 latency 증가 (고정 Mock 샘플) | memory_leak → connection_pool_exhaustion, memory_leak, memory_leak | RB-CAUSE-memory_leak → RB-CAUSE-memory_leak, RB-CAUSE-connection_pool_exhaustion |
| R37 | same | p99_ms 25ms → 4940ms, 20분간 우상향 · p99_ms 25ms → 5312ms, 20분간 우상향 · p99_ms 25ms → 4933ms, 20분간 우상향 · p99_ms 25ms → 7357ms, 20분간 우상향 · 지연 1h 소진율 14.43배 (경계 14.4) · p99_ms 25ms → 7372ms, 20분간 우상향 · T0072 "at <*>" 23분 13회 (평소 0회) · T0070 "[otel.javaagent <TIME>:<NUM> +<NUM>] [OkHttp http://otel-collector-opentelemetry" 23분 1회 (평소 0회) · T0071 "java.io.InterruptedIOException: timeout" 23분 1회 (평소 0회) · T0073 "Caused by: java.io.IOException: Canceled" 23분 1회 (평소 0회) · T0074 "... <NUM> more" 23분 1회 (평소 0회) · ts-gateway-service -> ts-route-service p95 321.837ms (baseline 14.4194ms, 22.32배) · ts-basic-service -> ts-route-service p95 145.218ms (baseline 10ms, 14.52배) | resource_shortage → connection_pool_exhaustion, downstream_dependency, resource_shortage | RB-CAUSE-resource_shortage → RB-CAUSE-downstream_dependency, RB-CAUSE-resource_shortage |
| R38 | same | p99_ms 2456ms → 10000ms, 20분간 우상향 · T0072 "at <*>" 20분 162회 (평소 0회) · T0074 "... <NUM> more" 20분 12회 (평소 0회) · T0070 "[otel.javaagent <TIME>:<NUM> +<NUM>] [OkHttp http://otel-collector-opentelemetry" 20분 11회 (평소 0회) · T0071 "java.io.InterruptedIOException: timeout" 20분 11회 (평소 0회) · T0073 "Caused by: <*> <*>" 20분 11회 (평소 0회) | resource_shortage → connection_pool_exhaustion, downstream_dependency, resource_shortage | RB-CAUSE-resource_shortage → RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-resource_shortage |
