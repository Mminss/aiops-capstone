---
doc_id: RB-CAUSE-memory_leak
doc_type: runbook_cause
title: 메모리 누수 (memory_leak) 대응 런북
causes: [memory_leak]
actions: [A11, A7, A3]
ev_codes: [EV-05, EV-06, EV-14, EV-15, EV-16, EV-17, EV-03]
services: []
source: rca/rules/cause_rules.yaml (2026-11-09), rca/rules/action_catalog.yaml (2026-10-04)
version: 1
updated_at: 2026-11-20
status: draft
---

# 메모리 누수 (memory_leak)

## 증상 (Symptoms)
- 트래픽이 늘지 않았는데 컨테이너 메모리 사용량이 계속 오른다 (memory usage keeps increasing, EV-05).
- 메모리 한도에 닿으면 OOMKilled가 나고 재시작 횟수가 늘어난다 (OOMKilled, restart count, EV-06).
- GC 시간이 길어지면서 p99 지연이 오르고, 재시작 순간에 5xx 오류가 튄다.
- 재시작 직후에는 정상이었다가 몇십 분~몇 시간 뒤 같은 증상이 반복된다 (톱니 모양 메모리 그래프).

## 판단 기준 (RCA 원인 규칙)
- 필수: EV-05 메모리 우상향. OOMKilled(EV-06)가 나기 전에 조치하려고 필수에서 뺐다.
- 보강: EV-06 OOMKilled·재시작, EV-14 최근 배포, EV-15 유사 과거 사례, EV-16 전조 로그 패턴, EV-17 SLO 위반 예측.
- 반박: EV-03 요청 수 급증이 함께 있으면 누수보다 자원 부족(resource_shortage) 쪽이다.

## 확인 방법 (Diagnosis)
1. 메모리 추세: 최근 1~6시간 컨테이너 메모리가 요청 수와 상관없이 우상향인지 본다.
2. 재시작 이유: `kubectl describe pod <pod>`의 Last State가 `OOMKilled`인지 확인한다.
3. 배포 시각: `kubectl rollout history deployment/<name>`으로 증상 시작 전에 새 버전이 나갔는지 본다.
4. 로그: `OutOfMemoryError`, `GC overhead limit exceeded` 같은 템플릿이 늘었는지 Log 에이전트로 확인한다.

## 조치 (Actions, 위에서부터 우선)
1. **A11 이전 버전 롤백**: 누수가 새 배포 이후 시작됐으면 가장 확실하다. 배포 후 10분 이내 증상 시작, 이전 버전 존재, DB 스키마 변경 없음이 조건이다.
2. **A7 롤링 재시작**: 메모리를 비워 시간을 번다. 원인은 그대로 남아 다시 차오른다. replica 2개 이상, 상태를 저장하지 않는 서비스에서만 자동 실행한다.
3. **A3 메모리 limit 상향**: 다음 OOM까지 시간을 늘릴 뿐이다. 롤백이 불가능할 때 임시로 쓴다.

## 회복 확인 (Verification)
- 조치 후 30초 창에서 p99 ≤ 500ms, 오류율 ≤ 0.1%가 이어지면 회복으로 본다 (SPRT, 최대 120초).
- 롤링 재시작·limit 상향은 회복돼도 메모리가 다시 오르는지 이후 1시간 정도 지켜봐야 한다.

## 주의 (Pitfalls)
- 스케일 아웃(A1)은 누수를 고치지 못한다. 파드마다 같은 속도로 메모리가 찬다.
- 요청 급증과 겹친 메모리 증가는 누수가 아니라 부하일 수 있다. EV-03을 먼저 확인한다.
- 재시작으로 회복됐다고 원인을 닫지 않는다. 개발팀에 힙 덤프 분석을 넘긴다.

## 관련 문서
RB-ACTION-A11, RB-ACTION-A7, RB-ACTION-A3, RB-CAUSE-resource_shortage
