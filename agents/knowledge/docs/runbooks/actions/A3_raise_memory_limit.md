---
doc_id: RB-ACTION-A3
doc_type: runbook_action
title: A3 메모리 limit 상향 (raise_memory_limit) 실행 런북
causes: [memory_leak]
actions: [A3]
ev_codes: [EV-05, EV-06]
services: []
source: rca/rules/action_catalog.yaml (2026-10-04), rca/rules/action_policy.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# A3 메모리 limit 상향 (raise_memory_limit)

## 언제 쓰나
- 메모리가 한도에 닿아 OOMKilled가 나는데 롤백(A11)이 불가능할 때 시간을 벌려고 쓴다.
- 적용 단계 L2~L3. 되돌릴 수 있다 (cost 0.2, disruption 0.3).

## 자동 실행 조건
- 되돌릴 수 있음 + 원인 신뢰도 0.8 이상이면 자동. 아니면 사람 승인.

## 실행
```
kubectl set resources deployment/<name> --limits=memory=<value>
```
limit을 바꾸면 파드가 롤링 교체된다.

## 효과와 확인
- 롤링 교체에 30~300초. 교체 후 OOMKilled와 재시작이 멈추는지 본다.

## 부작용
- 누수라면 시간만 벌어 준다. 메모리는 다시 새 한도까지 차오른다.
- 노드 메모리가 부족하면 새 파드가 스케줄되지 않을 수 있다.

## 롤백
```
kubectl set resources deployment/<name> --limits=memory=<current_memory>
```
검증 결과가 −1이면 RCA가 실행 전 limit으로 자동 되돌린다.
