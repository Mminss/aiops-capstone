---
doc_id: RB-CAUSE-downstream_dependency
doc_type: runbook_cause
title: 하위 의존성 장애 (downstream_dependency) 대응 런북
causes: [downstream_dependency]
actions: [A15, A17, A16]
ev_codes: [EV-12, EV-10, EV-13]
services: []
source: rca/rules/cause_rules.yaml (2026-11-09), rca/rules/action_catalog.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# 하위 의존성 장애 (downstream_dependency)

## 증상 (Symptoms)
- 이 서비스가 부르는 하위 서비스·DB 구간이 느려진다 (downstream span latency, EV-12).
- 타임아웃, connection refused 같은 연결 실패 로그가 급증한다 (timeout / connection failure logs, EV-10).
- Trace에서 장애가 하위에서 위로 전파되는 경로가 보인다 (error propagation path, EV-13).
- 이 서비스 자체의 CPU·메모리는 평소와 비슷하다.

## 판단 기준 (RCA 원인 규칙)
- 필수: EV-12 하위 구간 지연 + EV-10 타임아웃·연결 실패 로그.
- 보강: EV-13 장애 전파 경로.

## 확인 방법 (Diagnosis)
1. Trace 의존 관계(dependency)에서 오류 span이 몰린 callee를 찾는다.
2. 그 하위 서비스의 지표(p99, 오류율, 재시작)를 따로 본다. 하위 서비스에 다른 원인이 있으면 그쪽 런북을 따른다.
3. 여러 상위 서비스가 같은 하위 서비스 때문에 동시에 느려졌는지 본다.

## 조치 (Actions)
- **A15·A17·A16** (1차 미구현): 사람이 처리한다. 하위 서비스 쪽 원인을 먼저 고친다.
- 이 서비스를 스케일 아웃(A1)하지 않는다. 하위 서비스에 요청만 더 몰린다.

## 회복 확인 (Verification)
- 하위 구간 span 지연과 타임아웃 로그가 평소 수준으로 돌아왔는지 본다.

## 주의 (Pitfalls)
- 상위 서비스의 증상(p99 상승)만 보고 자원 부족으로 판단하기 쉽다. 반드시 Trace 구간을 본다.

## 관련 문서
RB-CAUSE-resource_shortage, RB-CAUSE-connection_pool_exhaustion
