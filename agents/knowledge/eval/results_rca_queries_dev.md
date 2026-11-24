# Knowledge 검색 평가 — dev (18문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"cause": 12.0, "service": 5.0, "case_similarity": 4.0, "case_min": 0.5, "keyword": 0.5, "cause_boost": 0.75, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 18/18 (100%) | 18/18 (100%) |
| 하이브리드 | 18/18 (100%) | 18/18 (100%) |

## 런북 검색 (정답 문서)

| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 0/18 (0%) | 4/18 (22%) | 0.2301 | 0/0 (0%) |
| 하이브리드 | 15/18 (83%) | 16/18 (89%) | 0.8611 | 0/0 (0%) |

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 16/18 | R01, R02, R05, R06, R09, R10, R13, R14, R17, R18, R21, R22, R25, R26, R33, R34 |
| 틀림 | 맞음 | 0/18 | - |
| 맞음 | 틀림 | 2/18 | R29, R30 |
| 틀림 | 틀림 | 0/18 | - |

## Context Builder (LLM 입력, 9단계)

실제 search_cases 응답(사례 3건 · 런북 2개)을 build_context 로 정리했을 때 정답이 남는지와 크기.

| | 검색 응답 | LLM 입력 |
|---|---|---|
| 정답 원인 사례 포함 | 18/18 (100%) | 18/18 (100%) |
| 정답 런북 문서 포함 | 16/18 (89%) | 16/18 (89%) |

- 정리하면서 잃은 정답: 없음
- 토큰(어림값): 평균 465 · 최대 589 (예산 3000, 넘은 문항 0)
- 예산 · 개수 상한으로 뺀 항목: 0개

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| other | 7/7 (100%) | 7/7 (100%) |
| same | 11/11 (100%) | 11/11 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| R01 | same | 10분 안 SLO 위반 예측 (확률 0.81) · mem_mib 412MiB → 810MiB, 20분간 우상향 · 재시작 20분간 3회 · ts-order-service-7c9f-x2k OOMKilled 2회 (처음 2026-11-25T10:05:12.000Z) | memory_leak → memory_leak, memory_leak, deploy_regression | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| R29 | same | 가용성 1h 소진율 18.0배 (경계 14.4) · T0120 "Failed to bind properties under 'spring.datasource.url' <*>" 5분 12회 (평소 0회) · ts-seat-service-77c-k2m BackOff 5회 (처음 2026-11-25T10:05:12.000Z) | config_error → config_error, deploy_regression, deploy_regression | RB-CAUSE-config_error → RB-CAUSE-deploy_regression, RB-ACTION-A11, RB-ACTION-A12 |
| R30 | other | 가용성 1h 소진율 18.0배 (경계 14.4) · T0121 "APPLICATION FAILED TO START <*>" 5분 8회 (평소 0회) · ts-order-service-7c9f-x2k BackOff 4회 (처음 2026-11-25T10:05:12.000Z) · 재시작 20분간 4회 · T0057 "Read timed out <*>" 5분 5회 (평소 1회) | config_error → config_error, deploy_regression, connection_pool_exhaustion | RB-CAUSE-config_error → RB-ACTION-A12, RB-ACTION-A1, RB-CAUSE-deploy_regression |
