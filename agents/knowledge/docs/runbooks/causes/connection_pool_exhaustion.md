---
doc_id: RB-CAUSE-connection_pool_exhaustion
doc_type: runbook_cause
title: 커넥션 풀 고갈 (connection_pool_exhaustion) 대응 런북
causes: [connection_pool_exhaustion]
actions: [A1]
ev_codes: [EV-07, EV-10, EV-01]
services: []
source: rca/rules/cause_rules.yaml (2026-11-09), rca/rules/action_catalog.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# 커넥션 풀 고갈 (connection_pool_exhaustion)

## 증상 (Symptoms)
- DB 커넥션 풀 사용량이 최대치에 붙는다 (connection pool saturation, EV-07). HikariCP의 active = max, pending 증가.
- `Connection is not available, request timed out` 같은 연결 대기 타임아웃 로그가 급증한다 (EV-10).
- p99 지연이 오른다 (EV-01). 요청이 커넥션을 기다리느라 느려진다.

## 판단 기준 (RCA 원인 규칙)
- 필수: EV-07 커넥션 풀 포화 + EV-10 타임아웃·연결 실패 로그.
- 보강: EV-01 p99 급증.

## 확인 방법 (Diagnosis)
1. 풀 지표: active, idle, pending 커넥션 수를 본다.
2. DB 쪽: DB 자체의 연결 수와 CPU를 본다. DB가 여유 있으면 앱 쪽 풀 설정·누수 문제다.
3. 느린 쿼리: 커넥션을 오래 잡고 있는 쿼리가 있는지 본다.

## 조치 (Actions)
1. **A1 스케일 아웃**: 파드를 늘려 전체 풀 용량을 늘린다. DB의 최대 연결 수를 넘지 않는지 먼저 확인한다.

## 회복 확인 (Verification)
- 풀 pending이 0으로 돌아오고 타임아웃 로그가 멈추는지 본다.

## 주의 (Pitfalls)
- DB가 이미 최대 연결 수에 가까우면 스케일 아웃이 오히려 DB를 더 압박한다. 이때는 사람에게 넘긴다.
- 커넥션을 반환하지 않는 코드(커넥션 누수)라면 스케일 아웃은 시간만 번다.

## 관련 문서
RB-ACTION-A1, RB-CAUSE-downstream_dependency, RB-CAUSE-resource_shortage
