---
doc_id: RB-CAUSE-deploy_regression
doc_type: runbook_cause
title: 배포 회귀 (deploy_regression) 대응 런북
causes: [deploy_regression]
actions: [A11, A12, A13]
ev_codes: [EV-14, EV-09, EV-02, EV-16]
services: []
source: rca/rules/cause_rules.yaml (2026-11-09), rca/rules/action_catalog.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# 배포 회귀 (deploy_regression)

## 증상 (Symptoms)
- 새 버전 배포 직후(10분 이내) 오류율이나 지연이 오른다 (recent deployment, EV-14).
- 전에 없던 에러 로그 템플릿이 나타난다 (new error log template, EV-09).
- 5xx 오류율이 오른다 (error rate increase, EV-02).
- 롤아웃이 아직 진행 중이면 새 버전 파드에서만 오류가 난다.

## 판단 기준 (RCA 원인 규칙)
- 필수: EV-14 최근 배포·설정 변경. 배포 시각(deployed_at)이 장애 시작(opened_at)보다 10분 넘게 앞이면 제외한다.
- 보강: EV-09 처음 보는 에러 로그, EV-02 에러율 상승, EV-16 전조 로그 패턴.

## 확인 방법 (Diagnosis)
1. `kubectl rollout history deployment/<name>`과 `kubectl rollout status`로 배포 시각과 진행 상태를 본다.
2. 새 버전 파드와 이전 버전 파드의 오류율을 나눠 비교한다.
3. 새로 나타난 로그 템플릿의 원문을 확인한다 (예외 클래스, 엔드포인트).
4. 배포에 DB 스키마 변경(마이그레이션)이 들어 있었는지 확인한다. 들어 있으면 롤백이 위험하다.

## 조치 (Actions, 위에서부터 우선)
1. **A12 배포 중단**: 롤아웃이 진행 중이면 먼저 멈춰 피해가 더 퍼지지 않게 한다. 신구 버전이 섞인 상태로 멈춘다.
2. **A11 이전 버전 롤백**: 이전 버전이 있고 스키마 변경이 없으면 롤백한다. 장애 단계 L2 이상, 신뢰도 0.8 이상이면 자동 실행된다.
3. **A13** (1차 미구현): 사람이 처리한다.

## 회복 확인 (Verification)
- 롤백 롤링 교체(30~300초)가 끝난 뒤 오류율 ≤ 0.1%, p99 ≤ 500ms인지 본다.
- 새로 나타났던 에러 템플릿이 사라졌는지 Log 에이전트로 확인한다.

## 주의 (Pitfalls)
- DB 스키마가 바뀐 배포는 이전 버전이 동작하지 않을 수 있다. 이 경우 자동 롤백하지 않고 사람에게 넘긴다.
- 설정(ConfigMap)만 바뀐 경우는 설정 오류(config_error)일 수 있다.

## 관련 문서
RB-ACTION-A11, RB-ACTION-A12, RB-CAUSE-config_error
