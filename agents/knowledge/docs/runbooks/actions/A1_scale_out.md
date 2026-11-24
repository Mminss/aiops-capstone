---
doc_id: RB-ACTION-A1
doc_type: runbook_action
title: A1 스케일 아웃 (scale_out) 실행 런북
causes: [resource_shortage, connection_pool_exhaustion]
actions: [A1]
ev_codes: [EV-01, EV-04, EV-12]
services: []
source: rca/rules/action_catalog.yaml (2026-10-04), rca/rules/action_policy.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# A1 스케일 아웃 (scale_out)

## 언제 쓰나
- 서비스 자체 자원이 모자랄 때 (resource_shortage), 커넥션 풀 용량이 모자랄 때 (connection_pool_exhaustion).
- 적용 단계 L1~L3. 되돌릴 수 있고 서비스 중단이 없다 (cost 0.3, disruption 0.0).

## 사전 조건
- 병목이 하위 서비스(DB 등)가 아니어야 한다. Trace 구간으로 확인한다.
- 노드에 새 파드를 올릴 자원이 있어야 한다.

## 자동 실행 조건
- 되돌릴 수 있음 + 원인 신뢰도 0.8 이상이면 자동. 아니면 사람 승인.
- 같은 서비스에 같은 조치를 10분 안에 3번째 시도하면 사람 승인으로 바뀐다.

## 실행
```
kubectl scale deployment/<name> --replicas=<current+2>
```

## 효과와 확인
- 새 파드 Ready까지 20~60초. 그 뒤 p99 ≤ 500ms, 오류율 ≤ 0.1%를 본다.

## 부작용
- 파드가 늘어난 만큼 DB 커넥션이 늘어 풀 고갈로 번질 수 있다.
- 비용이 늘어난다.

## 롤백
```
kubectl scale deployment/<name> --replicas=<current>
```
검증 결과가 −1(악화)이면 RCA가 실행 전 replica 수로 자동 되돌린다.
