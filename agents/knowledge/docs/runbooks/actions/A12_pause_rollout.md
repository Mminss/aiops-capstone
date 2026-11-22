---
doc_id: RB-ACTION-A12
doc_type: runbook_action
title: A12 배포 중단 (pause_rollout) 실행 런북
causes: [deploy_regression]
actions: [A12]
ev_codes: [EV-14]
services: []
source: rca/rules/action_catalog.yaml (2026-10-04), rca/rules/action_policy.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# A12 배포 중단 (pause_rollout)

## 언제 쓰나
- 롤아웃이 진행 중인데 새 버전 파드에서 오류가 날 때, 더 퍼지지 않게 멈춘다 (deploy_regression).
- 적용 단계 L1~L3. 되돌릴 수 있고 중단이 없다 (cost 0.0, disruption 0.0).

## 자동 실행 조건
- 되돌릴 수 있음 + 원인 신뢰도 0.8 이상이면 자동. 아니면 사람 승인.

## 실행
```
kubectl rollout pause deployment/<name>
```
사전 확인(dry-run)은 `spec.paused=true` patch에 `--dry-run=server`를 붙여 한다.

## 효과와 확인
- 0~5초 안에 롤아웃이 멈춘다. 이미 바뀐 파드는 그대로 남는다.
- 남은 새 버전 파드의 오류는 계속되므로 보통 A11 롤백을 이어서 한다.

## 부작용
- 신구 버전이 섞인 채로 멈춘다.

## 롤백
```
kubectl rollout resume deployment/<name>
```
