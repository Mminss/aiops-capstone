---
doc_id: RB-ACTION-A11
doc_type: runbook_action
title: A11 이전 버전 롤백 (rollback) 실행 런북
causes: [deploy_regression, memory_leak]
actions: [A11]
ev_codes: [EV-14, EV-09, EV-02]
services: []
source: rca/rules/action_catalog.yaml (2026-10-04), rca/rules/action_policy.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# A11 이전 버전 롤백 (rollback)

## 언제 쓰나
- 새 배포 직후 장애가 시작됐을 때 (deploy_regression), 새 버전에서 메모리 누수가 시작됐을 때 (memory_leak).
- 적용 단계 L2~L4. 되돌릴 수 있다 (cost 0.0, disruption 0.3).

## 사전 조건
- 증상 시작이 배포 시각과 맞아야 한다 (배포 후 10분 이내).
- 이전 버전(ReplicaSet)이 남아 있어야 한다.

## 자동 실행 조건
- 되돌릴 수 있음 + 원인 신뢰도 0.8 이상 + 장애 단계 L2 이상 + DB 스키마 변경 없음이면 자동.
- 스키마가 바뀐 배포는 이전 버전이 동작하지 않을 수 있어 사람 승인으로 넘긴다.

## 실행
```
kubectl rollout undo deployment/<name>
```

## 효과와 확인
- 롤링 교체에 30~300초. 교체 후 오류율·p99가 돌아오고, 새로 나타났던 에러 로그가 사라지는지 본다.

## 부작용
- DB 스키마가 바뀐 배포였다면 이전 버전이 동작하지 않을 수 있다.

## 롤백
- 자동 롤백 명령은 없다. 다시 새 버전으로 가야 하면 사람이 `kubectl rollout undo`를 한 번 더 하거나 재배포한다.
