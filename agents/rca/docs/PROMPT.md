# Claude Code에 붙여넣을 첫 지시 (복사해서 쓰세요)

CLAUDE.md와 docs/SPEC.md를 먼저 읽고 시작해. 이번 작업은 11/9 통합용 배관이고 판단 로직은 최소야.

순서대로 만들고, 단계마다 pytest를 돌려서 통과하면 커밋해:

1. rca/envelope.py — SPEC.md 1절의 봉투를 pydantic 모델로. extra="forbid". parse_card(raw: dict) -> (Envelope|None, 거절응답|None). 거절 응답 모양은 SPEC.md 2절 "거절 응답".
   tests/test_envelope.py — 정상 카드 통과 / 모르는 필드(severity) → unknown_field / source="metric-agent" → invalid_envelope / probability 1.5 → invalid_envelope.

2. rca/incidents.py — IncidentStore: new_id()는 INC-YYYYMMDD-NNN(UTC, 날마다 001부터), attach_or_open(card, level, now)은 같은 서비스에 열린 장애가 있으면 붙이고 없고 level>=1이면 새로 열고 level 0이면 None. seen_msg로 msg_id 중복 제거.
   tests/test_incidents.py — 발급 형식 / 같은 서비스 두 번째는 attached / Level 0은 None.

3. rca/server.py — FastMCP("rca", host="0.0.0.0", port=8105), 도구 3개(report_evidence, report_verification, get_incident). card는 dict로 받아 parse_card로 검증. 단계는 rca/level.py의 LevelJudge를 서비스별로 하나씩 들고 호출(CLAUDE.md의 사용법대로, level.py는 수정 금지). 응답 모양은 SPEC.md 2절 그대로.
   tests/test_server.py — 서버 안 띄우고 함수 직접 호출: 예측 카드(probability 0.78, horizon 10)로 장애 열림 level 2 / 두 번째 카드 attached / 중복 msg_id → duplicate / report_verification에 모르는 incident_id → unknown_incident.
   tests/smoke_client.py — streamablehttp_client로 localhost:8105/mcp에 report_evidence 한 번 호출하는 스크립트.

4. mocks/mock_server.py — 인자로 agent 이름과 port를 받고, mocks/fixtures/<agent>/*.json 파일 하나를 도구 하나로 등록해서 내용을 그대로 돌려주는 FastMCP 서버. 호출될 때 받은 인자를 print.
   mocks/fixtures/ — SPEC.md 3절 표의 도구마다 json 하나. 내용은 상위 폴더의 Metric·Log 명세 PDF 샘플을 보고 채우되, PDF를 못 읽으면 SPEC.md 7절의 Trace 샘플 모양으로 그럴듯하게 만들고 "샘플 확인 필요"라고 나한테 말해 줘.

5. rca/clients.py — call(agent, tool, timeout_s=5, **args): 환경변수 METRIC_URL/LOG_URL/TRACE_URL/KNOWLEDGE_URL(기본 localhost:8101~8104/mcp)로 접속, 타임아웃·연결 실패면 None 반환하고 "[rca] agent.tool 확인 불가" 출력.

6. README.md — 서버 띄우는 법, mock 4개 띄우는 명령, 팀원이 RCA를 부를 때 쓰는 5줄 클라이언트 예시.

하지 말 것: LLM 호출, DB, observed_at 형식 검증, 쿠버네티스 호출, level.py 수정. 모르면 추측하지 말고 물어봐.
