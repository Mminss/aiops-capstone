# 11/25 Trace 실환경 통합 실행

> 11/29 갱신: 실시간 처리 개선과 auth 60초 감시의 최신 실행 명령은
> [REALTIME_1129.md](REALTIME_1129.md)를 따른다. 아래의 기본 30초 실행 예시는 초기 통합 기록이다.

로컬에서 개발·테스트하고 PR을 머지한 뒤 팀장에게 서버 pull을 요청한다.
공유 서버 저장소에서 직접 코드를 수정하거나 pull하지 않는다.
아래 서버 명령은 반영된 코드의 실행·검증용이다.

## 구현 범위

- Tempo TraceQL로 order/auth/route를 검색하고 각 Trace 전체를 가져온다.
- 실제 `batches`, Base64 ID, 앞자리 0이 생략된 검색 ID를 처리한다.
- 부모·자식 Span으로 서비스 호출 관계를 복원한다.
- 피호출 서비스가 감시 대상인 구간의 p95/p99를 집계한다.
- 정상 트래픽에서 작성한 고정 기준선 대비 p95가 2.5배 이상이고,
  30초 구간당 표본 5개 이상인 상태가 2구간 연속이면 EV-12를 생성한다.
- 카드 service는 지연이 관측된 **callee**로 지정한다. EV-12의 caller/callee는
  실제 관계를 보존한다. 예: travel → order 지연은 order 사건에 붙인다.
- Metric CPU·Memory·Job Type을 첨부한다. Metric 실패 시에도 EV-12는 생성한다.
- SQLite 저장 후 RCA report_evidence로 전송하고 수신 확인을 저장한다.
- get_evidence / check_trace_ids / get_incident_summary가 새 데이터를 조회한다.
- CSV로 내보낼 수 있는 UTC 밀리초 시각 로그를 남긴다.

travel 자체의 지연은 분석·카드 생성 대상에서 제외한다. 다른 감시 서비스에
이르는 실제 경로의 travel Span은 삭제하지 않는다.
order 메모리 누수라도 지연 조건을 충족하지 않으면 EV-12를 만들지 않는다.
Trace는 새 사건 개설이나 RCA 단계 상승을 요구하지 않는다.

## 로컬 테스트 (Windows 저장소 루트)

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_trace_tempo.py tests/test_trace_tempo_adapter.py tests/test_trace_tempo_pipeline.py tests/test_trace_live.py -q
.\.venv\Scripts\python.exe -m trace_agent.live --help
```

테스트는 HTTP mock Tempo와 localhost MCP 수신 대역을 사용한다.
실제 연구실 서버, kubectl, 장애 주입, 조치 실행은 호출하지 않는다.
기존 루트 전체 테스트와 별도 RCA 테스트도 PR 전에 실행한다.

## 서버: 정상 구간 기준선 작성

실제 Tempo 주소는 현재 확인된 http://127.0.0.1:13200 이다.
최근 10분이 세 감시 서비스에 정상 트래픽이 흐른 구간인지 먼저 확인한다.
장애가 진행 중인 구간을 정상 기준선으로 사용하면 안 된다.

```bash
source ~/mins/env.sh
cd ~/mins/aiops-capstone
.venv/bin/python -u -m trace_agent.live calibrate
```

data/trace-live/baseline.json에 기준선을 저장한다. 각 서비스에 최소 하나의
서비스 간 호출 구간이 있어야 하고 해당 구간 정상 표본이 20개 이상 필요하다.
표본이 부족하면 누락 서비스를 알리고 종료한다. 정상 요청을 확보한 뒤 다시
작성한다. 정상 시각을 알고 있다면 --end <UTC ISO 시각> --minutes 10을 지정할 수 있다.
검색 상한에 걸리거나 Trace 조회가 실패하면 기준선을 덮어쓰지 않는다.
최저 기준 p95는 10ms로 두어 매우 짧은 호출의 작은 변동에 대한 오탐을 줄인다.
기준선의 source=static_config는 작성 후 고정된 설정에서 읽는다는 의미이며,
version의 tempo-normal 접두어와 로그에 실제 수집 구간을 남긴다.

## 서버: 실행과 접속 확인

자신의 Trace tmux 세션 등 연결 종료 후에도 유지할 터미널에서 실행한다.
기존 8103 프로세스가 있으면 소유·실행 상태를 확인하며 임의로 종료하지 않는다.

```bash
.venv/bin/python -u -m trace_agent.live run
```

MCP는 **127.0.0.1:8103**에만 바인딩한다. Metric은 8101, RCA는 8105를 사용한다.
필요하면 --tempo-url / --metric-url / --rca-url로 확정된 주소를 지정한다.
TEMPO_URL / METRIC_MCP_URL / RCA_MCP_URL 환경 변수도 지원한다.

다른 서버 터미널에서 준비 상태를 확인한다.

```bash
source ~/mins/env.sh
cd ~/mins/aiops-capstone
.venv/bin/python -m trace_agent.live check
```

mcp_check=PASS는 MCP 연결과 필수 세 도구 등록, get_evidence 봉투가 맞는다는 뜻이다.
analysis_status=unavailable은 아직 수집 구간이 없거나 조회 범위를 모두 처리하지
못했다는 뜻이다. 장애가 없다는 판정이 아니다. events.jsonl의 tempo_received,
edge_assessed가 계속 갱신되는지도 확인한다. 11/25 18:30 KST까지 실행과 확인을 마친다.

## 로그와 테스트 후 시각 제출

data/trace-live/events.jsonl에 다음 사건을 UTC 밀리초로 기록한다.

| event | 의미 |
| --- | --- |
| tempo_received | Tempo 응답으로 Span을 수집한 시각 |
| card_created | 생성 카드를 로컬 저장한 시각 |
| card_sent | RCA 전송 시도 직전 시각. 재시도도 같은 msg_id로 각각 기록 |
| rca_response_received | RCA 응답을 받은 시각 |
| rca_report_result | 응답 검증·사건 연결·수신 기록을 마친 결과 |
| mcp_request_received | Log/RCA/Knowledge의 도구 요청을 받은 시각 |
| mcp_response_sent | 조회 결과를 반환하는 시각 |

Trace가 입력받는 것은 Tempo Span이다. tempo_received를 다른 에이전트의
카드를 수신한 시각으로 바꾸어 보고하지 않는다. 카드 observed_at과 분석 window,
실제 수집·전송·응답 시각도 구분한다.

```bash
.venv/bin/python -m trace_agent.live timeline > data/trace-live/timeline.csv
```

events.jsonl은 파일당 10MB, 이전 파일 3개를 보존한다. 내보내기는 이 파일들을 함께 읽는다.

## 실패·보관·재시작의 범위

- Tempo 조회/검색 제한 초과는 정상이나 지연 회복으로 처리하지 않는다.
  같은 구간을 최대 3회 수집 시도한 뒤 확인 불가 구간으로 기록하고 다음으로 진행한다.
- DB 저장 오류는 실행을 실패시킨다. 같은 프로세스의 저장 재시도에서는 원래 카드 ID를 유지한다.
- 각 Tempo/MCP 호출 재시도를 포함한 상한은 10초다. Trace ID 조회는 Log의
  5초 제한을 고려하여 4초 안에 부분 결과를 반환한다.
- RCA 전송 확인 불가는 동일 msg_id를 보존하고 30초 후 다시 시도한다.
  accepted는 재전송하지 않고 rejected는 운영자가 사유를 확인한다.
- 사건 ID는 RCA 응답으로 확인된 경우만 연결한다. 조회 인자로 받은 사건 ID로
  기존 근거를 임의 연결하지 않는다. 사건 개설 전 accepted/null 응답은 미연결 근거다.
- Span·처리 구간은 24시간 보관하고, 카드·수신 확인은 유지한다.
  보관 범위 밖이거나 수집 누락이 있는 사건 요약은 partial/unavailable로 표시한다.
- ID 파일 기본값은 기존 데모의 data/trace-demo/trace_ids.json이다.
  재시작 시 같은 경로를 유지한다. --id-state로 바꿀 때 기존 누적 상태를 유지해야 한다.
  같은 상태 파일로 Trace 프로세스를 여러 개 동시에 실행하지 않는다.
- 재시작하면 지연 탐지의 연속 구간 상태는 다시 시작한다. 현재 가장 최근
  종료 구간부터 재개하며 중단 중 전체 구간 재생은 하지 않는다.
- 자원 예측 EV-17, check_action_impact, 원인 확정·조치 실행은 이번 Trace 구현에 포함하지 않는다.

실제 연구실 Tempo·최신 RCA·Knowledge 전체 통합은 PR 반영 후 서버에서 별도로 검증한다.
