---
doc_id: RB-ACTION-A6
doc_type: runbook_action
title: A6 파드 재시작 (restart_pod) 실행 런북
causes: []
actions: [A6]
ev_codes: [EV-06]
services: []
source: rca/rules/action_catalog.yaml (2026-10-04), rca/rules/action_policy.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# A6 파드 재시작 (restart_pod)

## 언제 쓰나
- 파드 하나만 이상하고 나머지는 정상일 때 그 파드만 다시 띄운다.
- 적용 단계 L2~L4. 되돌릴 수 없다 (cost 0.0, disruption 0.5).

## 사전 조건과 자동 실행 조건
- replica 2개 이상, 상태를 저장하지 않는 서비스(stateless), 원인 신뢰도 0.8 이상이면 자동.
- 하나라도 안 맞으면 사람 승인. 파드가 하나뿐이면 재시작 동안 서비스가 끊긴다.

## 실행
```
kubectl delete pod <pod>
```
Deployment가 새 파드를 만든다.

## 효과와 확인
- 10~60초 안에 새 파드가 Ready가 되는지, 오류율이 돌아오는지 본다.

## 부작용
- 그 파드에서 처리 중이던 요청이 유실될 수 있다.

## 롤백
- 없다. 실패하면 사람에게 넘긴다 (escalated).
