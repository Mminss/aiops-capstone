---
doc_id: RB-CAUSE-node_issue
doc_type: runbook_cause
title: 노드 문제 (node_issue) 대응 런북
causes: [node_issue]
actions: [A8, A9, A10]
ev_codes: [EV-08]
services: []
source: rca/rules/cause_rules.yaml (2026-11-09), rca/rules/action_catalog.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# 노드 문제 (node_issue)

## 증상 (Symptoms)
- 노드에 MemoryPressure·DiskPressure가 걸리거나 NotReady가 된다 (node pressure, EV-08).
- 파드가 Evicted 되거나 다른 노드로 옮겨진다.
- 같은 노드에 있는 여러 서비스가 동시에 느려지거나 재시작한다.

## 판단 기준 (RCA 원인 규칙)
- 필수: EV-08 노드 압박·Evicted.
- 참고: 한 서비스만 이상하면 노드 문제가 아닐 가능성이 크다 (1차에서는 판정하지 않음).

## 확인 방법 (Diagnosis)
1. `kubectl get nodes`와 `kubectl describe node <node>`의 Conditions를 본다.
2. `kubectl get pods -o wide`로 이상한 파드들이 같은 노드에 있는지 본다.
3. Evicted 파드의 이유(메모리, 디스크)를 확인한다.

## 조치 (Actions)
- **A8·A9·A10** (1차 미구현): 노드 cordon·drain 등은 클러스터 전체에 영향이 커서 사람이 처리한다.

## 주의 (Pitfalls)
- 공용 클러스터에서는 다른 팀 워크로드도 같은 노드에 있을 수 있다. 노드 작업은 반드시 사람이 승인한다.

## 관련 문서
RB-CAUSE-resource_shortage
