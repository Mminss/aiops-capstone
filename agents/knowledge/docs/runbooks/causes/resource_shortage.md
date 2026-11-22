---
doc_id: RB-CAUSE-resource_shortage
doc_type: runbook_cause
title: 서비스 자원 부족 (resource_shortage) 대응 런북
causes: [resource_shortage]
actions: [A1, A2, A4]
ev_codes: [EV-01, EV-12, EV-04, EV-03]
services: []
source: rca/rules/cause_rules.yaml (2026-11-09), rca/rules/action_catalog.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# 서비스 자원 부족 (resource_shortage)

## 증상 (Symptoms)
- p99 지연이 갑자기 오른다 (p99 latency spike, EV-01).
- Trace에서 느려진 구간이 이 서비스 자기 자신이다 (self span latency, EV-12).
- CPU 사용률이 limit에 붙거나 CPU 스로틀링이 늘어난다 (CPU throttling, EV-04).
- 요청 수가 평소보다 많다 (request surge, EV-03). 정상 트래픽 증가인 경우가 많다.

## 판단 기준 (RCA 원인 규칙)
- 필수: EV-01 p99 급증 + EV-12 해당 서비스 구간 병목.
- 보강: EV-04 CPU 포화·스로틀링, EV-03 요청 수 급증.
- 제외: EV-12의 병목 구간(callee)이 다른 서비스면 하위 의존성 장애(downstream_dependency)다.

## 확인 방법 (Diagnosis)
1. Trace 구간: 느린 span이 이 서비스 안에서 끝나는지, DB·하위 서비스 호출에서 기다리는지 본다.
2. CPU: `kubectl top pod`와 스로틀링 지표(container_cpu_cfs_throttled)를 본다.
3. 요청 수: 평소 같은 시간대와 비교한다. 특정 출처에 몰렸다면 비정상 트래픽(abnormal_traffic)을 의심한다.

## 조치 (Actions, 위에서부터 우선)
1. **A1 스케일 아웃**: replica를 2개 늘린다. 되돌릴 수 있고 서비스 중단이 없다. 병목이 DB 등 하위 서비스가 아닐 때만 쓴다.
2. **A2·A4** (1차 미구현): 사람이 직접 처리하고 결과를 기록한다.

## 회복 확인 (Verification)
- 새 파드가 Ready가 되는 20~60초 뒤부터 p99 ≤ 500ms, 오류율 ≤ 0.1%를 본다.

## 주의 (Pitfalls)
- 병목이 DB면 replica를 늘려도 DB 커넥션만 늘어나 커넥션 풀 고갈로 번질 수 있다.
- 노드 자원이 부족하면 새 파드가 Pending으로 남는다. 노드 문제(node_issue)도 확인한다.

## 관련 문서
RB-ACTION-A1, RB-CAUSE-downstream_dependency, RB-CAUSE-connection_pool_exhaustion, RB-CAUSE-abnormal_traffic
