---
doc_id: RB-CAUSE-config_error
doc_type: runbook_cause
title: 설정 오류 (config_error) 대응 런북
causes: [config_error]
actions: [A19]
ev_codes: [EV-11, EV-06, EV-14]
services: []
source: rca/rules/cause_rules.yaml (2026-11-09), rca/rules/action_catalog.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# 설정 오류 (config_error)

## 증상 (Symptoms)
- 기동 중 설정을 읽지 못하거나 잘못된 값으로 실패하는 로그가 나온다 (config / startup failure logs, EV-11).
- 파드가 CrashLoopBackOff에 빠지고 재시작이 반복된다 (EV-06).
- 직전에 ConfigMap·Secret·환경 변수가 바뀌었다 (EV-14).

## 판단 기준 (RCA 원인 규칙)
- 필수: EV-11 설정·기동 실패 로그 + EV-06 CrashLoopBackOff.
- 보강: EV-14 최근 배포·설정 변경.

## 확인 방법 (Diagnosis)
1. `kubectl logs <pod> --previous`로 직전 실패 로그를 본다.
2. 최근 바뀐 ConfigMap·Secret과 이전 값을 비교한다.
3. 일부 파드만 실패하면 설정이 아직 다 퍼지지 않았거나 노드 문제일 수 있다.

## 조치 (Actions)
- **A19** (1차 미구현): 이전 설정으로 되돌리는 것은 사람이 처리한다.
- 코드는 그대로이고 설정만 바뀐 경우 A11 롤백으로는 고쳐지지 않을 수 있다.

## 주의 (Pitfalls)
- 재시작(A6·A7)은 같은 설정으로 다시 실패한다. 설정을 먼저 고친다.

## 관련 문서
RB-CAUSE-deploy_regression
