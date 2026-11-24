# Knowledge 검색 평가 — dev (16문항)

- 임베딩 모델: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
- 가중치: `{"cause": 12.0, "service": 5.0, "case_similarity": 4.0, "case_min": 0.5, "keyword": 0.5, "cause_boost": 0.75, "action_boost": 0.2, "runbook_min": 0.45}`

## 사례 검색 (정답 원인)

| 방식 | Top-1 | Recall@3 |
|---|---|---|
| 구조화 | 16/16 (100%) | 16/16 (100%) |
| 하이브리드 | 16/16 (100%) | 16/16 (100%) |

## 런북 검색 (정답 문서)

| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |
|---|---|---|---|---|
| 벡터만 | 7/16 (44%) | 12/16 (75%) | 0.6126 | 1/1 (100%) |
| 하이브리드 | 14/16 (88%) | 16/16 (100%) | 0.9375 | 1/1 (100%) |

## 원인 정확도와 문서 적중 따로 보기 (하이브리드)

정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.

| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |
|---|---|---|---|
| 맞음 | 맞음 | 16/16 | Q01, Q03, Q05, Q07, Q09, Q11, Q13, Q15, Q17, Q19, Q21, Q23, Q25, Q27, Q29, Q31 |
| 틀림 | 맞음 | 0/16 | - |
| 맞음 | 틀림 | 0/16 | - |
| 틀림 | 틀림 | 0/16 | - |

## Context Builder (LLM 입력, 9단계)

실제 search_cases 응답(사례 3건 · 런북 2개)을 build_context 로 정리했을 때 정답이 남는지와 크기.

| | 검색 응답 | LLM 입력 |
|---|---|---|
| 정답 원인 사례 포함 | 16/16 (100%) | 16/16 (100%) |
| 정답 런북 문서 포함 | 16/16 (100%) | 16/16 (100%) |

- 정리하면서 잃은 정답: 없음
- 토큰(어림값): 평균 405 · 최대 532 (예산 3000, 넘은 문항 0)
- 예산 · 개수 상한으로 뺀 항목: 0개

## 서비스 조건별 사례 Top-1

| 조건 | 구조화 | 하이브리드 |
|---|---|---|
| new | 4/4 (100%) | 4/4 (100%) |
| other | 5/5 (100%) | 5/5 (100%) |
| same | 7/7 (100%) | 7/7 (100%) |

same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스

## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)

| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |
|---|---|---|---|---|
| Q01 | same | 메모리가 몇 시간째 조금씩 늘다가 컨테이너가 재시작됨 | memory_leak → memory_leak, memory_leak, connection_pool_exhaustion | RB-CAUSE-memory_leak → RB-ACTION-A3, RB-CAUSE-memory_leak, RB-ACTION-A7 |
| Q09 | same | 새 버전 롤아웃 5분 뒤부터 5xx 비율이 올라감 | deploy_regression → deploy_regression, deploy_regression, memory_leak | RB-CAUSE-deploy_regression → RB-ACTION-A12, RB-CAUSE-deploy_regression, RB-ACTION-A11 |
