---
doc_id: RB-ACTION-A7
doc_type: runbook_action
title: A7 롤링 재시작 (rolling_restart) 실행 런북
causes: [memory_leak]
actions: [A7]
ev_codes: [EV-05, EV-06]
services: []
source: rca/rules/action_catalog.yaml (2026-10-04), rca/rules/action_policy.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# A7 롤링 재시작 (rolling_restart)

## 언제 쓰나
- 모든 파드의 메모리가 쌓였을 때(memory_leak) 전체를 한 번씩 다시 띄워 비운다.
- 적용 단계 L3~L4. 되돌릴 수 없다 (cost 0.1, disruption 0.5).

## 사전 조건과 자동 실행 조건
- replica 2개 이상, 상태를 저장하지 않는 서비스, 원인 신뢰도 0.8 이상이면 자동. 아니면 사람 승인.

## 실행
```
kubectl rollout restart deployment/<name>
```
사전 확인(dry-run)은 restartedAt 어노테이션 patch에 `--dry-run=server`를 붙여 한다.

## 효과와 확인
- 롤링 교체에 30~300초. 교체 후 메모리가 낮은 값에서 다시 시작하는지 본다.

## 부작용
- 교체 중 잠깐 용량이 줄어든다.
- 원인은 그대로 남는다. 누수라면 메모리가 다시 차오른다.

## 롤백
- 없다. 실패하면 사람에게 넘긴다 (escalated).
