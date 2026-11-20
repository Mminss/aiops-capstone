# 11/9 회의 규칙 코드 검토

검토 기준은 사용자 제공 11/9 회의 화면과 현재 개발한 Trace 코드이다.
검토 환경의 사본을 수정했으며, 사용자 Windows 저장소와 GitHub 반영은 별도이다.

| 회의 항목 | 검토 및 수정 결과 |
| --- | --- |
| 구조화 객체 이름 data | TraceCardBuilder가 evidence[].data에 넣고 공통 Evidence 모델이 case 등 추가 필드를 거절한다. |
| basis = trend / pattern / case / null | Trace 생성값은 원래 준수했다. 공통 Envelope의 자유 문자열을 허용 목록으로 제한했다. |
| 증거 ID는 에이전트 안에서 증가 | 새 EV-12마다 tr-ev-n을 발급하고 trace_ids.json으로 순번을 보존한다. 같은 Evidence의 조회·재시도는 같은 ID를 유지한다. 단일 생성 프로세스를 전제로 한다. |
| 호출 도구 이름에 rca. 등 접두사 제외 | 실제 등록/호출은 get_evidence, report_evidence를 사용한다. 문서의 에이전트 표기와 실제 도구 이름을 구분한다. |
| 재시도 포함 호출 총합 10초 | 기존에는 각 시도에 10초를 허용해 합계가 늘어날 수 있었다. Trace 조회/전송, 공용 RCA 송신, RCA 조회 클라이언트에 전체 시간 예산을 적용했다. 초과 시 확인 불가로 기록/표시한다. |
| Trace 미제공 도구는 1차 RCA 담당 | 실제 Trace 서버는 get_evidence만 제공한다. 공용 Mock의 check_action_impact/report_feedback도 제거하고 RCA 테스트 목록을 맞췄다. RCA의 안전 게이트 대체 규칙 실행은 아직 별도 구현 확인이 필요하다. |
| 팀장이 공용 서버 한 대 운영 | 배포 책임과 실행 환경에 관한 사항이다. 코드만으로 운영 여부를 확인할 수 없다. 공용 호스트의 에이전트별 MCP 프로세스/포트와 URL을 공유해야 한다. |

## 수정 범위

- Trace: mcp_retry.py 추가, client.py/reporter.py에 전체 시간 예산과 재시도 적용.
- 공통: Envelope.basis 허용값 제한, aiops_common RCA 송신의 전체 시간 예산 적용.
- RCA: 조회 클라이언트의 전체 시간 예산, Mock 도구 목록 테스트 수정.
- Mock: get_evidence EV-12 고정 샘플 갱신, 미제공 Trace 도구 샘플 2개 삭제.
- tests/test_trace_meeting_rules.py: 규칙·총 시간·같은 요청 재시도·취소 회귀 검사.

공통/RCA 파일 변경은 팀 통합 리뷰에 포함한다. RCA의 Level 판정 알고리즘은
이번 수정에서 변경하지 않았다. 기존 Metric L3 + Trace 두 장 입력에서 L0으로
내려가는 별도 연동 이슈는 agents/trace/README.md에 기록되어 있다.

## 후속 확인

- 공용 호스트 주소, 담당자, 8101~8105 포트 접근 방법.
- 1차 RCA 안전 게이트 대체 규칙의 실제 구현 및 통합 대본.
- Trace 미구현 check_trace_ids/get_incident_summary는 추후 합의한 범위로 확장.
- 공용 Mock의 고정 ID는 새 Evidence 발급이 아닌 같은 샘플의 반복 조회이다.
  고정 reply_to는 요청별 상관관계 검증용이 아니므로 실제 Trace 서버로 별도 확인한다.
