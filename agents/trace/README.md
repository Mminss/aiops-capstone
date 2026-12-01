# Trace Agent — Tempo 기반 EV-12 분석·MCP 연동

가상 Span과 Tempo 응답에서 요청 경로와 서비스 간 호출을 복원하고, 구간 지연 Evidence를
저장·조회하여 RCA로 전달한다. Tempo 연속 실행·실시간 밀림 처리와 서비스별 분석 구간은
[REALTIME_1129.md](REALTIME_1129.md)의 최신 실행 방법과 검증 범위를 참고한다.

12/1 DB 잠금 후속 수정: 테스트마다 새 데이터 폴더에서 calibrate→run을 수행한다.
정리는 테이블별 최대 500행씩 커밋하며, 전송·정리 실패는 로그에 남기고 재시도한다.
수집 저장의 일시적 잠금도 같은 구간·ID로 재시도하며, DB 손상·스키마 오류는 명시적으로 실패한다.

실환경 실행의 보관 시간은 `--span-retention-hours`로 지정한다(기본 3시간).
확정된 후속 지연 구간은 조회용 EV-12로 저장해 다음 장애에서도 실제 측정 구간을 조회할 수 있다.
시작 카드의 장애 연결과 수신 이력은 유지하며, 조회용 근거를 자동 전송하지 않는다.

## 현재 구현

- JSON Span → CommonSpan → Request Path → 서비스 Edge → 구간별 통계.
- 지연은 callee Span의 duration_ms를 사용한다. 네트워크 지연만의 측정값은 아니다.
- 구간별 p95/p99, 오류 Span 수, 표본 수와 대표 trace_id를 계산한다.
- static baseline과 비교하여 연속된 이상 구간을 확인하면 EV-12 detection을 생성한다.
- 원본 카드를 SQLite에 저장하고, 같은 카드는 같은 msg_id/내용으로 재시도한다.
- MCP get_evidence로 저장된 Evidence를 조회한다.
- RCA report_evidence로 전송하고, accepted 응답을 별도 SQLite에 기록한다.

config/baseline.yaml은 가상 실험용 기준선이다. 기본 정책은 표본 5개 이상,
p95/baseline 비율 2.0 이상, 연속 2개 구간 확인이다. 실환경에서 측정한 값이나
운영 환경에 승인된 임계값이 아니다.

## 실행

Python 3.11 이상과 프로젝트 의존성이 설치된 .venv를 사용한다.
아래 PowerShell 명령은 모두 저장소 루트에서 실행한다.

1. 가상 Span과 Evidence를 생성한다.

```powershell
.\.venv\Scripts\python.exe -m trace_agent.demo
```

기본 데모는 구간별 카드 수 0 → 2 → 0을 출력한다. 마지막 구간의
latency_recovered는 지연 조건의 회복이며, RCA 사건의 종료를 뜻하지 않는다.
각 실행은 새 run과 새 Evidence ID를 생성한다.

2. 별도 터미널에서 Trace 조회 서버를 실행한다.

```powershell
.\.venv\Scripts\python.exe -m trace_agent.server
```

주소는 http://127.0.0.1:8103/mcp 이다. 서버는 시작 시 latest.json이 가리키는
완료된 run을 선택한다. 새 데모를 생성한 뒤에는 서버를 재시작한다.

3. 다른 터미널에서 조회한다.

```powershell
.\.venv\Scripts\python.exe -m trace_agent.client
.\.venv\Scripts\python.exe -m trace_agent.client --service ts-payment-service
```

기본 데모의 p95/baseline은 Order 639/85ms, Payment 529/95ms이다.
ID는 실행 횟수에 따라 달라진다. 전체 응답은 --json 옵션으로 확인한다.

4. 별도 터미널에서 저장소에 포함된 RCA 서버를 실행한다.

```powershell
.\.venv\Scripts\python.exe -c "import sys; sys.path.insert(0, 'agents/rca'); from rca.server import mcp; mcp.run(transport='streamable-http')"
```

5. 다른 터미널에서 저장된 카드를 전송하고 같은 명령을 다시 실행한다.

```powershell
.\.venv\Scripts\python.exe -m trace_agent.reporter
.\.venv\Scripts\python.exe -m trace_agent.reporter
```

처음에는 수신 확인, 다시 실행하면 기존 수신 확인/시도 0회가 출력된다.
RCA가 accepted=true, level=0, incident_id=null을 반환해도 수신 성공이다.
Trace의 지연 Evidence만으로는 새 장애를 열거나 품질 단계를 올리지 않는다.

## MCP 조회 계약

현재 등록된 도구는 get_evidence, check_trace_ids, get_incident_summary 세 개이다. 입력은 봉투가 아닌 평면 인자이다.

- 필수: service, from, to. 시간은 시간대가 있는 ISO 8601이며 밀리초 단위이다.
- 선택: incident_id, top_n(기본 5), msg_id(응답 reply_to 연결용).
- 응답: 공통 봉투, source=trace, type=none, evidence=[...].
- service는 호출하는 쪽(caller) 서비스이다.
- 분석 구간은 [from, to)이며, 조회 구간과 겹치는 Evidence를 반환한다.
- 순위는 p95/baseline 비율 내림차순이다. 원래 Evidence의 window를 보존한다.
- 결과가 없으면 context.status=no_evidence이다. 정상 상태라는 판정은 아니다.
- 조회는 저장된 결과를 읽으며, 분석기를 다시 실행하지 않는다.

## 저장 데이터와 재시도

data/trace-demo/latest.json은 가장 최근에 완료된 run을 가리킨다.
각 runs/<run_id>/에는 spans.json, baseline.json, evidence.sqlite3,
manifest.json이 생성된다. RCA 전송 후에는 rca-receipts.sqlite3도 생성된다.
trace_ids.json은 demo 실행 간 ID 순번을 이어간다. 데모 생성은 한 번에 하나씩 실행한다.
data/는 기존 .gitignore로 제외된다.

전송은 기본 1초 제한으로 최대 2회 시도한다. --timeout으로 각 시도의 제한을
조절할 수 있으며, 연결·초기화·응답·통신 종료와 재시도를 합친 호출 총합은 10초이다.
첫 시도에서 총 시간 예산을 모두 사용하면 재시도하지 않고 확인 불가로 처리한다.
조회 클라이언트도 같은 요청 msg_id로 최대 1회 재시도하며 총합 10초 제한을 적용한다.
명시적인 도구/입력 오류는 조회 클라이언트에서 즉시 알린다.
수신 확인 기록은 대상 URL과 msg_id별로 관리한다.
incident_id가 없는 수신 성공도 기록하므로, 장애 미연결과 미전송을 구분한다.
명시적 거절은 rejected, 재시도 후 확인 실패는 unknown으로 표시한다.

## 검증

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest agents/rca -q
```

사건 요약 조회까지 추가한 구현에서 루트 테스트 381개 통과를 확인했다.
RCA 코드는 이번 변경에 포함되지 않았으며, 이전 별도 검사에서 30개 통과를 확인했다. 별도 RCA 테스트 실행 시
pytest-asyncio 기본 scope와 MCP 구형 클라이언트 이름의 폐기 예정 경고가 발생한다.
RCA 클라이언트 코드의 Trace get_evidence 호출도 두 서비스에서 확인했다.

공용 Mock은 common/mocks/trace/get_evidence.json에 EV-12 고정 샘플을 제공한다.
check_action_impact/report_feedback은 1차 Trace 도구로 광고하지 않는다.
고정 Mock의 reply_to=null은 입력에 따라 자동 변경되지 않으므로, 요청 연결까지
검증하는 통합 실험에는 실제 trace_agent.server를 사용한다.
공용 서버 호스트와 배포 주소는 팀 환경 담당자가 확정한다. 실제 Trace 조회 서버는
공용 호스트에서 --host 127.0.0.1으로 실행하고 호출자는 --url로 해당 주소를 지정할 수 있다.

## 현재 한계와 팀 통합 확인 사항

- 실제 OTel/Tempo 등 Backend 수집과 자동 주기 실행은 후속 작업이다.
- 분석기 확인 상태와 구간 커서는 메모리에 있다. 재시작 후 구간 재분석 중복 방지를
  보장하지 않는다. 회복 후 재발까지 포함한 Edge별 RCA 응답 대기 제어도 후속이다.
- 수신 기록은 과거 accepted 응답을 뜻한다. RCA 현재 구현은 메모리 저장이므로
  RCA 재시작 후 보관을 보장하지 않는다. 새 수신 실험은 새 데모로 진행한다.
- Metric 연동 옵션을 생략하거나 조회를 확인할 수 없으면 metric_context는 null이다.
  EV-13/EV-17은 아직 구현하지 않았다. Trace ID와 사건 요약은 선택한 데모 샘플에서
  동작하며 실제 Backend 및 다른 에이전트의 호출 연결은 후속이다.
- Action Impact의 Trace 담당 여부는 결정 대기이며, 이 MVP에 포함하지 않는다.
- RCA 혼합 입력 점검: Metric burn_rate 1h=15로 Level 3을 만든 뒤 같은 서비스의
  서로 다른 Edge(A→B, A→C) Trace detection 두 장을 보내면 동일 incident의 단계가
  3 → 3 → 0이 된다.
  RCA의 매 카드 단계 재계산에서 빈 burn_rate가 낮은 입력으로 처리되는 동작이다.
  Metric·Trace 혼합 통합 전에 RCA의 단계 입력 유지 방식을 확인해야 한다.
  확인 위치는 agents/rca/rca/server.py의 _judge와 incidents.py의 attach_or_open이다.

## Metric Context 자동 첨부

Metric MCP가 실행 중일 때 아래 옵션으로 같은 분석 구간의 CPU·Memory·Job Type을
EV-12 생성 전에 첨부한다. Metric 서버 주소는 --metric-url로 지정한다.

```powershell
.\.venv\Scripts\python.exe -m trace_agent.demo --metric-url http://127.0.0.1:8101/mcp
```

- 새 EV-12가 생길 때 호출자(caller) 서비스별로 한 번 조회한다.
- 시계열과 결측을 보존하고 요약값은 같은 시각의 마지막 5초 샘플을 사용한다.
- Metric 서비스와 분석 구간을 확인하고, 시계열·Job Type 확인 실패를 정상으로 단정하지 않는다.
- 서비스별 조회는 병렬이며 최대 10초로 제한된다. 실패한 Context는 null로 두고 EV-12를 생성한다.
- 저장 재시도에는 최초 카드/ID/Metric 값을 그대로 쓰며 조회를 반복하지 않는다.
- 분석기 인스턴스는 한 번에 한 구간을 처리한다. 취소된 분석은 구간 상태를 확정하지 않는다.
- run_demo는 동기식 CLI/테스트용이다. 비동기 실행 루프에서는
  TraceAgent.process_window_with_metrics(from_ts, to_ts, metric_client)를 사용한다.
- 새 demo 실행 후 Trace 조회 서버를 재시작하면 새 run의 Context를 조회할 수 있다.

Trace Span과 현재 로컬 Metric Fake 서버의 값은 가상 데이터이다. 실제 환경 연결은 별도이다.

## Log 연계용 Trace ID 조회

Trace MCP의 실제 도구 이름은 get_evidence, check_trace_ids, get_incident_summary이다.
check_trace_ids는 인자로
trace_ids(1~20개), service, 선택적인 msg_id/incident_id를 받는다. 입력은 봉투로 감싸지 않는다.
응답은 공통 봉투 type=none/source=trace이며, 결과는 context.results에 있고 evidence는 빈 배열이다.
reply_to와 incident_id는 요청과 연결한다. 현재 Log 코드를 변경하거나 RCA에 카드를 전송하지 않는다.

- 조회 범위는 서버 시작 시 선택한 데모 run의 Span 파일과 저장된 EV-12이다.
  최신 데모를 선택하려면 Trace 서버를 재시작한다. 최초 조회에 읽은 샘플은 메모리에 보존한다.
- 해당 service의 Span이 있는 Trace만 found=true이다. 선택한 샘플에 없으면
  trace_id/found=false만 반환한다. 파일 없음·파싱 실패는 도구 오류이며 정상이나 미조회로 숨기지 않는다.
- span_status는 요청한 서비스에 속한 Span의 ERROR > UNSET > OK 순서로 요약한다.
  다른 서비스의 오류를 요청 서비스 오류로 바꾸지 않는다. OK도 지연 정상 판정을 뜻하지 않는다.
- request_paths는 관측된 분기 경로 전체이다. request_path는 서비스 수가 가장 많은 경로이며
  동률이면 서비스/Span ID 순서로 정한 대표 경로이다. 복수 경로는 대표 여부를 표시한다.
  누락된 부모는 missing_parent_span_ids에 남기며 전체 Trace 수집 완료를 보장하지 않는다.
- anomalous_edges는 그 Trace의 관련 경로에 실제 존재하고 호출 시각이 저장된 EV-12의
  [from,to)와 겹치는 구간만 반환한다. p95는 단일 요청 시간이 아닌 해당 Edge/분석 구간의
  집계값이다. window와 evidence_id를 함께 제공하며, 비대표 Trace도 같은 구간이면 조회된다.
- anomalous_edges=[]는 일치하는 저장 Evidence가 없다는 뜻이다. 조회로 재분석하거나
  EV-12를 생성하지 않는다. 카드/증거 번호, 분석 상태, RCA 수신 기록을 갱신하지 않는다.
- 중복 입력도 입력 순서대로 응답하며 최대 개수는 중복을 포함해 검사한다.

추가 테스트: python -m pytest tests/test_trace_lookup.py -q

## 사건 종료 요약 조회

get_incident_summary는 incident_id, service, from, to와 선택적인 msg_id를 인자로 받는다.
입력은 봉투로 감싸지 않으며, 응답은 공통 봉투 type=none/source=trace이다.
incident_id/reply_to는 요청에 대응하고, 구조화 요약은 context.data에 있다.

- dependency: 관측된 서비스 호출 관계와 호출/Trace/오류 Span 수.
- request_path: 분기별 서비스 경로, 관측 횟수, 대표 Trace ID와 누락된 부모 참조.
- evidence_summary: RCA 응답으로 해당 사건에 연결된 요청 서비스의 EV-12 요약.
- unbound_evidence_summary: 같은 서비스/시간 범위에 있지만 아직 사건 연결이
  확인되지 않은 근거. 조회 인자의 incident_id만으로 사건 소유를 확정하지 않는다.
- representative_trace_ids: 저장 근거와 관측 경로의 대표 참조. 사건 소유나
  Backend에서의 현재 조회 가능성을 보장하는 값은 아니다.

association_status는 confirmed/mixed/unconfirmed/no_evidence로 연결 상태를 표시한다.
원래 카드의 incident_id 힌트가 아닌 저장소의 bound_incident_id를 사용하고,
다른 사건에 연결된 카드는 제외한다. 사건 연결은 조회마다 새로 읽으며 조회가 연결을 변경하지 않는다.

선택한 run의 자료를 요청 서비스와 [from,to)로 제한한다. from/to는 시간대가 있는
밀리초 경계이며 UTC로 정규화한다. 요청 서비스 Span의 시작 시각으로 Trace를 고르고,
경로는 그 Trace에서 관측된 전체 경로를 보존한다. 호출 횟수는 구간 안에 시작한 Edge만 센다.
서비스 관계/경로는 해당 시간 범위의 관측 맥락이며 그 자체로 사건 소유를 확정하지 않는다.
저장 EV-12의 window와 집계값은 조회 구간으로 잘라 재계산하지 않는다.

Span 자료를 읽지 못해도 저장된 근거가 있으면 status=partial로 반환한다.
근거도 없으면 unavailable, 유효한 샘플에 일치 자료가 없으면 no_data이다.
이는 정상 판정이 아니다. context의 run_id/scope/available_span_window와
data의 span_status/counts를 함께 확인한다. 최초에 읽은 Span 스냅샷은 서버 메모리에 보존한다.

관계/경로 종류/각 근거 목록은 최대 50개, 전체 대표 Trace ID는 최대 20개이다.
counts는 제한 전 관측 수이고 truncated는 목록 생략 여부이다. 경로별 대표 Trace ID는
최대 3개, 누락 부모 참조는 최대 20개이며 전체 누락 수를 별도로 남긴다.
Raw Span 전체, 조치 결과, 원인 확정, 위험 판정은 요약에 포함하지 않는다.
카드 생성, 재탐지, Evidence 번호 증가, RCA 전송도 수행하지 않는다.

추가 테스트: python -m pytest tests/test_trace_summary.py -q


## Tempo 조회 및 오프라인 분석 연동

### 구현 범위

- TraceQL 검색과 Trace ID별 전체 Trace 조회 클라이언트.
- Tempo의 OTLP JSON 응답을 CommonSpan으로 변환.
- 기존 요청 경로·서비스 관계·구간 지연 분석과 연결하여 EV-12 저장.
- 조회 실패나 불완전한 수집 결과를 정상 상태로 처리하지 않음.

실제 Tempo 서버 연결은 아직 검증하지 않았다.
현재 검증은 HTTP mock과 가상 Span·개발용 baseline을 사용한다.

### 로컬 재현

저장소 루트의 PowerShell에서 실행한다.

```powershell
.\.venv\Scripts\python.exe -m trace_agent.tempo_offline_demo
```

기본 설정에서 구간별 카드 수는 0 → 2 → 0이다.
결과는 data/trace-tempo-offline/latest.json에 저장된다.

기존 MCP 서버로 결과를 조회하려면 아래 명령을 각각 별도 터미널에서 실행한다.

```powershell
.\.venv\Scripts\python.exe -m trace_agent.server --manifest data/trace-tempo-offline/latest-mcp.json --host 127.0.0.1
```

```powershell
.\.venv\Scripts\python.exe -m trace_agent.client --manifest data/trace-tempo-offline/latest-mcp.json
```

### 검증 결과 — 2026-11-22

- Windows / Python 3.11.9.
- 전체 테스트 491개 통과: 신규 Tempo 테스트 78개 포함.
- torch 미설치로 모델 테스트 1개 제외.
- 별도 RCA 테스트 193개 통과.
- 실제 Tempo 응답·실환경 baseline·주기적 실행·재시작 복구는 후속 검증 및 개발 항목.

## 실환경 통합 실행 (11/25)

실제 Tempo 연속 수집·분석·RCA 전송과 갱신되는 MCP 조회는 `python -m trace_agent.live run`으로 실행한다. 정상 구간 기준선 작성과 실행·검증·시각 로그 내보내기는 [통합 실행 안내](INTEGRATION_1125.md)를 따른다. 위의 데모 실행과 스냅샷 조회 명령은 기존 데모 모드 설명이다. 실환경 카드의 service는 지연이 관측된 callee이며 EV-12 내부 caller/callee는 실제 호출 관계를 보존한다.
