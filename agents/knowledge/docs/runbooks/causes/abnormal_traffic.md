---
doc_id: RB-CAUSE-abnormal_traffic
doc_type: runbook_cause
title: 비정상 트래픽 (abnormal_traffic) 대응 런북
causes: [abnormal_traffic]
actions: [A14, A18]
ev_codes: [EV-03, EV-18, EV-02]
services: []
source: rca/rules/cause_rules.yaml (2026-11-09), rca/rules/action_catalog.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# 비정상 트래픽 (abnormal_traffic)

## 증상 (Symptoms)
- 요청 수가 평소보다 크게 늘어난다 (request surge, EV-03).
- 늘어난 요청이 특정 IP·클라이언트·엔드포인트에 몰려 있다 (traffic concentrated on a source, EV-18).
- 에러율이 오른다 (EV-02). 429, 5xx가 늘어난다.

## 판단 기준 (RCA 원인 규칙)
- 필수: EV-03 요청 수 급증 + EV-18 특정 출처 트래픽 집중.
- 보강: EV-02 에러율 상승.
- 제외: 알려진 이벤트성 정상 트래픽(예약 오픈, 프로모션)이면 비정상이 아니다. Knowledge 사례에 known_event=true로 기록한다.

## 확인 방법 (Diagnosis)
1. 출처별 요청 수를 본다 (IP, User-Agent, 엔드포인트).
2. 같은 시각에 예정된 이벤트가 있었는지 확인한다.
3. 출처가 넓게 퍼져 있으면 정상 트래픽 증가로 보고 자원 부족(resource_shortage)을 따른다.

## 조치 (Actions)
- **A14** (1차 미구현): 사람이 처리한다.
- **A18 트래픽 차단**: NetworkPolicy로 의심 출처를 막는다. 오탐이면 정상 사용자까지 막으므로 항상 사람 승인이 필요하다 (1차 구현 제외).

## 주의 (Pitfalls)
- 정상 트래픽 급증에 차단을 걸면 장애보다 피해가 크다. 출처 집중(EV-18)을 반드시 확인한다.

## 관련 문서
RB-CAUSE-resource_shortage, RB-POLICY-action_approval
