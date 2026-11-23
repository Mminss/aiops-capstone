---
doc_id: RB-POLICY-action_approval
doc_type: policy
title: 조치 자동 실행·승인 정책
causes: []
actions: [A1, A3, A6, A7, A11, A12, A18]
ev_codes: []
services: []
source: rca/rules/action_policy.yaml (2026-10-04), rca/rules/action_catalog.yaml (2026-10-04), rca/rules/policy.yaml approval, rca/rules/cause_rules.yaml confidence, rca/rca/cause.py·pipeline.py
version: 2
updated_at: 2026-11-23
status: draft
---

# 조치 자동 실행·승인 정책

원본은 RCA의 `action_policy.yaml`이다. Knowledge에는 검색용 사본만 둔다. 실제 판정은 RCA 안전 게이트가 원본으로 한다.

## 공통 규칙 (위에서부터 적용)
1. 킬 스위치가 켜져 있으면 모든 조치를 막는다.
2. 조치의 적용 단계 밖이면 실행하지 않는다.
3. L0은 권고만 하고 실행은 사람이 한다.
4. 같은 서비스에 같은 조치를 10분 안에 3번째 시도하면 사람 승인.

## 원인을 정하지 못할 때
조치 후보는 원인이 정해진 뒤에만 만든다. 아래 경우에는 원인을 정하지 않는다.
- 필수 증거를 갖춘 원인 후보가 없다 → "원인 불명"
- 1위와 2위 신뢰도 차이가 0.05 미만이다 → "원인 불명"
- 1위 신뢰도가 0.8 미만이다 → "신뢰도 부족"

이때 장애 단계가 L1이면 사람에게 넘기지 않고 다음 카드를 기다린다 (diagnosing 유지). L2 이상이면 escalated로 사람에게 넘긴다.

## escalated가 되는 경우
- 위처럼 L2 이상에서 원인을 정하지 못함
- 조치 후보가 없음, 또는 승인 거절·시간 초과로 남은 후보가 없음
- 조치 실행 실패, Metric 검증 응답 없음

## 조치별 자동 실행 조건
| 조치 | 자동 실행 조건 |
|---|---|
| A1 스케일 아웃 | 되돌릴 수 있음, 신뢰도 ≥ 0.8 |
| A3 메모리 limit 상향 | 되돌릴 수 있음, 신뢰도 ≥ 0.8 |
| A6 파드 재시작 | replica ≥ 2, stateless, 신뢰도 ≥ 0.8 |
| A7 롤링 재시작 | replica ≥ 2, stateless, 신뢰도 ≥ 0.8 |
| A11 롤백 | 되돌릴 수 있음, 신뢰도 ≥ 0.8, L2 이상, DB 스키마 변경 없음 |
| A12 배포 중단 | 되돌릴 수 있음, 신뢰도 ≥ 0.8 |
| A18 트래픽 차단 | 항상 사람 승인 (1차 구현 제외) |

조건을 못 맞추면 사람 승인(require_approval)이다. 1차 구현은 A1, A3, A6, A7, A11, A12 여섯 가지다.

## 승인 방식 (recommend, 기본)
RCA `policy.yaml`의 `approval.mode`가 정한다 (환경 변수 `RCA_APPROVAL_MODE`가 있으면 그것이 우선).
- 조치 후보를 순서대로 게이트에 넣는다. 사람 승인이 필요한 후보는 실행하지 않고 **추천으로만 기록**하고 다음 후보로 넘어간다.
- 자동 실행 후보(auto)가 나오면 바로 실행한다. 예: 메모리 누수에서 A11 롤백은 추천으로 남기고, 조건을 맞춘 A3 limit 상향을 실행한다.
- 자동 실행 후보가 하나도 없을 때만 첫 번째 승인 필요 후보로 **승인을 기다린다** (최대 600초, `approve_action`).
- 거절이나 시간 초과면 그 후보를 빼고 다음 후보부터 다시 본다. 남은 후보가 없으면 escalated.
- `wait` 모드: 첫 승인 필요 후보에서 바로 멈춰 승인을 기다린다 (앞에 자동 실행 후보가 있으면 그것을 실행).

참고: Train-Ticket은 현재 replica 1이라 A6·A7(replica 2개 이상 조건)은 항상 사람 승인 쪽이다.

## 원인별 주 조치
| 원인 | 주 조치 (우선순위 순) |
|---|---|
| resource_shortage 서비스 자원 부족 | A1, A2, A4 |
| memory_leak 메모리 누수 | A11, A7, A3 |
| deploy_regression 배포 회귀 | A11, A12, A13 |
| downstream_dependency 하위 의존성 장애 | A15, A17, A16 |
| connection_pool_exhaustion 커넥션 풀 고갈 | A1 |
| node_issue 노드 문제 | A8, A9, A10 |
| abnormal_traffic 비정상 트래픽 | A14, A18 |
| config_error 설정 오류 | A19 |
