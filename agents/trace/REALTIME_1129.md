# Trace 실시간 처리와 auth 감시 — 11/29

11/26의 밀림 누적과 RCA 조회 지연을 다루는 실행 안내다.
개발과 테스트는 로컬에서 하고, PR 머지 후 서버 반영은 팀장이 수행한다.

## 변경 사항

- live 실행 중 Tempo HTTP 연결 풀을 재사용한다. Trace 조회 기본 병렬 수는 2에서 4로 늘렸다.
  `--fetch-concurrency`는 1~8이며, 수집용 연결 풀의 전체 연결 상한은 8이다.
- OTLP 변환·호출 관계 복원·집계·DB 저장을 MCP 이벤트 루프 밖에서 실행한다.
  호출 관계는 한 번 계산해 재사용하며, MCP 조회는 별도 Tempo 풀을 사용한다.
- SQLite를 WAL로 사용한다. 보관 정리는 매 구간 대신 60초마다 별도 작업에서 실행한다.
  만료 시각 인덱스로 후보를 찾고, 최근 자식 Span이 있는 Trace의 부모는 보존한다.
  정리는 테이블별 최대 500행씩 별도 커밋하고, 삭제 SQL은 0.25초의 실행 예산으로 중단할 수 있다.
  전체가 만료된 Trace는 여러 묶음에 걸쳐 삭제할 수 있다. 카드와 RCA 수신 기록은 지우지 않는다.
  만료된 처리 구간 기록을 먼저 정리하여 Span을 나눠 삭제하는 동안 완전 수집으로 표시하지 않는다.
  남은 삭제 대상이 있으면 1초 쉬고 다음 묶음을 처리한다. 정리의 잠금 대기는 0.25초이며,
  일반 저장·조회와 RCA 수신 기록의 SQLite 잠금 대기는 기본 30초다.
  전송·정리 작업의 예외는 파일 로그에 남기고 다음 주기에 재시도한다. 수집 저장 중의 일시적
  DB 잠금은 같은 구간·ID로 재시도한다. DB 손상·스키마 오류는 수집 실패로 명시한다.
- 수집 대기를 제외한 backlog가 `--max-lag-s`(기본 60초)를 넘으면 가장 최근 종료 구간으로 이동한다.
  `windows_skipped`와 서비스별 확인 불가 구간을 남긴다. 건너뛴 구간은 정상·회복으로 판정하지 않는다.
- 서비스마다 분석 구간과 기준선을 따로 사용한다. order·route 10초, auth 60초를 한 프로세스에서
  독립 수집한다. 빠른 구간의 누락이나 처리 대기가 auth의 완료 기록을 대신하지 않는다.
- 한 프로세스의 수집 작업들이 누적 ID 생성기를 공유한다. 프로세스를 중복 실행하지 않는다.
- `--span-retention-hours`로 보관 시간을 1~24시간 범위에서 지정한다. 기본값은 3시간이며,
  2시간 실험은 `--span-retention-hours 2`로 실행한다. Span·처리 구간·구간별 조회 근거를 정리하고,
  RCA에 보낸 시작 카드와 수신 기록은 보존한다.
- 지연이 시작된 뒤에도 실제로 이상이 확인된 각 구간의 EV-12를 조회용으로 저장한다.
  이전 장애의 카드 연결을 바꾸지 않고 후속 장애에서도 서비스·측정 구간이 겹치는 근거를 조회한다.
  조회용 근거는 자동 전송 큐에 넣지 않으며, 표본 부족·누락·정상 구간에는 생성하지 않는다.

## 데이터 경로와 디스크

아래 예시는 테스트마다 새 폴더를 만들어 기존 프로젝트 기본 경로나 이전 테스트 DB를 열지 않는다.
`trace-live-1129` 같은 이전 폴더를 재사용하지 않는다. 오래된 대용량 DB의 정리는 새 테스트와 분리한다.
`--data-dir`은 DB·로그 경로이고 `--baseline`은 별도 옵션이다. 데이터 경로만 바꿔도 기준선 경로가
자동으로 바뀌지는 않는다. 두 옵션을 함께 지정하고, 누적 ID 파일은 기존 경로를 유지한다.

보관 시간은 정리 대상의 나이를 정하는 값이며 DB 파일 크기의 상한은 아니다. SQLite는 삭제한 공간을
재사용하지만 이미 커진 파일이 즉시 작아지지는 않는다. 최근 자식 Span이 있는 Trace의 부모도 함께 보존한다.
실행 중인 공용 DB에 자동 `VACUUM`이나 파일 삭제를 수행하지 않는다. 옛 DB 정리는 자료 보존과 미사용 확인 후
서버 담당자가 수행한다.

## 정상 구간 기준선

아래 명령은 PR이 서버에 반영된 뒤 실행한다. 최근 5분이 모든 대상 서비스의 정상 트래픽 구간인지
먼저 확인한다. 기존 Trace를 기동한 담당자가 실행과 재시작을 맡는다. 기준선 작성과 지속 실행은
같은 tmux 터미널에서 순서대로 수행한다. 실행 중인 Trace를 중복 기동하지 않는다.

```bash
source ~/mins/env.sh
cd ~/mins/aiops-capstone
TRACE_RUN_ID=$(date +%Y%m%d-%H%M%S)
TRACE_DATA_DIR="$HOME/mins/data/trace-live-test-$TRACE_RUN_ID"
TRACE_BASELINE="$TRACE_DATA_DIR/baseline.json"
if [ -e "$TRACE_DATA_DIR" ]; then
    echo "이미 있는 데이터 폴더입니다. 새 테스트 폴더를 지정하세요."
    unset TRACE_DATA_DIR TRACE_BASELINE
else
    mkdir -p "$TRACE_DATA_DIR"
    echo "이번 테스트 데이터 경로: $TRACE_DATA_DIR"
    .venv/bin/python -u -m trace_agent.live calibrate --data-dir "$TRACE_DATA_DIR" --baseline "$TRACE_BASELINE" --services ts-order-service ts-auth-service ts-route-service --window-s 10 --service-window ts-auth-service=60 --minutes 5 --limit 200 --fetch-concurrency 4 --calibration-max-traces 10000
fi
```

`$TRACE_BASELINE`에 10초·60초 그룹별 기준선을 함께 저장한다. calibrate는 로그와 기준선을 기록하며
DB는 열지 않는다. 기준선 정책은
호출 관계별 정상 표본 20개 이상, 실제 판정 표본 5개 이상, p95 비율 2.5 이상, 연속 2구간이다.
서비스 전체 Trace 수가 아니라 각 caller→callee의 관측 표본 수를 확인한다.
auth의 정상 표본이 부족하면 정상 수집 기간을 늘린다. 표본 하한을 낮추어 통과시키지 않는다.
정상 구간 종료 시각을 알면 `--end <UTC ISO 시각>`을 사용한다.

고유 Trace 상한의 기본값은 500에서 5,000으로 바뀌었으며 위 예시는 10,000을 사용한다.
상한 초과나 일부 서비스 기준선 작성 실패 시 이전 파일을 덮어쓰지 않는다.
모든 서비스가 같은 구간이면 기존 단일 기준선 JSON/YAML도 읽을 수 있다.
기존 10초 기준선만으로 auth 60초를 시작할 수는 없다. 그룹별 기준선을 새로 작성해야 한다.

## 지속 실행

담당자의 기존 Trace tmux 세션에서 실행한다. `127.0.0.1:8103`을 사용하는 Trace가 이미 있으면
별도 프로세스를 추가로 띄우지 않는다. 이 명령은 실제 EV-12를 RCA에 전송한다.

```bash
source ~/mins/env.sh
cd ~/mins/aiops-capstone
: "${TRACE_DATA_DIR:?앞의 calibrate에서 사용한 이번 테스트 경로를 먼저 설정하세요}"
TRACE_BASELINE="$TRACE_DATA_DIR/baseline.json"
.venv/bin/python -u -m trace_agent.live run --data-dir "$TRACE_DATA_DIR" --baseline "$TRACE_BASELINE" --id-state "$PWD/data/trace-demo/trace_ids.json" --span-retention-hours 3 --services ts-order-service ts-auth-service ts-route-service --window-s 10 --service-window ts-auth-service=60 --limit 200 --fetch-concurrency 4 --max-lag-s 60
```

MCP는 127.0.0.1:8103, Tempo는 127.0.0.1:13200, Metric은 8101, RCA는 8105를 사용한다.
이 예시의 DB·로그는 `$TRACE_DATA_DIR`, ID 파일은 기존 `data/trace-demo/trace_ids.json`을 사용한다.
ID 파일을 삭제하거나 초기화하지 않는다.
서비스별 구간 기록 테이블이 기존 SQLite에 추가된다. 이전 카드·Span·수신 기록은 보존한다.
서비스 표시가 없는 과거 처리 기록은 새 서비스의 완전 수집 기록으로 임의 해석하지 않는다.
초기 실행 시 SQLite 인덱스를 추가하므로 DB 크기에 따라 준비 시간이 걸릴 수 있다.
새 테스트 폴더에서는 정상 트래픽으로 calibrate부터 새로 실행한다. 기준선 작성 실패 시 run하지 않는다.
터미널을 옮겼다면 앞에서 출력된 전체 경로를 `TRACE_DATA_DIR`에 다시 지정한다. run 직전에 새 시각으로
경로를 다시 만들면 기준선이 없는 다른 폴더를 보게 되므로 경로 생성 명령을 반복하지 않는다.

auth는 60초 구간 2개 연속 이상이 필요하므로 10초 서비스보다 확인 시간이 길다.
수집 대기 15초와 처리 시간이 추가된다. 이 차이를 TTD 평가에 함께 기록한다.
travel은 자동 감시에서 제외하며 실제 호출 경로에서는 보존한다.
order 메모리 누수도 실제 지연이 없으면 EV-12를 생성하지 않는다.

## 재기동 후 검증

별도 SSH 터미널에서 읽기 검사한다.
아래 `TRACE_DATA_DIR`에는 calibrate 때 출력한 이번 테스트의 전체 경로를 붙여 넣는다.

```bash
source ~/mins/env.sh
cd ~/mins/aiops-capstone
TRACE_DATA_DIR="이번 테스트 데이터 폴더의 전체 경로"
.venv/bin/python -B -m trace_agent.live check
tail -n 30 -F "$TRACE_DATA_DIR/events.jsonl"
```

- `live_starting`: service_windows, limit, fetch_concurrency, max_lag_s 확인.
- `live_starting`의 span_retention_hours와 `retention_pruned`의 before로 실제 보관 설정을 확인.
- `retention_pruned`: deleted_rows, batch_size, more, budget_exhausted 확인. SQL 예산 초과 테이블은
  해당 묶음이 롤백되며 다음 주기에 재시도한다. 파일 크기가 줄었다는 뜻은 아니다.
- `retention_prune_failed` / `rca_report_failed`: error·traceback·retry_after_s 확인. 로그 뒤에
  정리·전송이 다시 성공하고 window_processed와 MCP 응답도 계속 이어지는지 확인.
- `window_storage_retry`: 같은 구간 저장의 잠금 재시도다. 잠금 해제 후 window_processed가
  이어지는지 확인. 계속 반복되면 정상 운영으로 판단하지 않고 잠금·디스크 상태를 점검.
- `window_staged`: collection_ms, analysis_ms, metric_context_ms로 지연 단계를 구분.
- `window_processed`: processing_ms, storage_ms, lag_s 확인. lag_s는 구간 끝부터 처리 완료까지의
  전체 지연이며 15초 수집 대기와 구간 정렬 시간도 포함한다. backlog 상한과 동일한 수치는 아니다.
- `windows_skipped`: 서비스, 누락 범위, skipped_windows 확인. 최신성을 위한 명시적 누락이다.
- `edge_assessed`: order·route는 10초, auth는 60초 구간이며 표본과 baseline 상태 확인.
- `rca_report_result`: accepted 여부와 incident_id·attached를 구분. 수신 성공만으로 사건 연결을 단정하지 않는다.
- `latency_observations_saved`: 확정된 구간별 조회 근거의 Evidence ID 확인. 자동 전송 카드 수와 다르다.
- `mcp_request_received`: 실제 요청 window_from/window_to 확인.
- `mcp_response_sent`: evidence_count와 evidence_ids로 반환 근거 확인.

MCP check의 PASS는 등록 도구와 get_evidence 응답 봉투 검사다. 원인·조치·Knowledge 보고서까지
성공했다는 의미가 아니다. 조회 coverage는 요청 서비스의 처리 구간으로 계산한다.

테스트 뒤 시간표는 다음처럼 내보낸다. 시각은 UTC 밀리초다.

```bash
.venv/bin/python -B -m trace_agent.live timeline --data-dir "$TRACE_DATA_DIR" > "$TRACE_DATA_DIR/timeline.csv"
```

## 검증 범위와 남은 제한

개발 검증은 HTTP mock과 localhost MCP로 수행한다. 공유 서버의 부하·DB 크기·Tempo 응답 시간을
그대로 재현한 결과는 아니다. 반영 후 실제 processing_ms와 lag_s가 안정되는지 재검증해야 한다.
구간 처리에 계속 10초 이상 걸리면 최신 구간 이동이 반복될 수 있다. 이 경우 누락을 숨기지 않고 기록하며,
구간 처리 단계별 시간을 보고 다음 개선을 결정한다.

검색 상한 도달이나 개별 Trace의 404·불완전 응답은 여전히 해당 구간 전체를 확인 불가로 처리한다.
현재 수정에는 Trace 샘플링과 개별 조회 실패 시 부분 분석을 추가하지 않았다.
건너뛴 구간에 대한 coverage 누락 표시는 지원하지만, 이는 개별 Trace 부분 수집 지원과 다르다.

구간별 조회 근거는 `live_latency_observations`에 저장되며 원래 카드·장애 연결·수신 이력은 바꾸지 않는다.
get_evidence와 get_incident_summary는 요청 서비스·시간 구간에 해당하는 실제 관측만 추가한다.
요청의 incident_id는 조회 문맥이며 과거 카드가 새 장애로 재연결됐다는 뜻이 아니다.
요약에는 다른 장애에 새로 연결했다고 표시하지 않고 미연결 관측으로 구분한다.
회복 후에도 과거 이상 구간의 자료는 보관 기간 안에서 조회할 수 있지만, 이를 정상·누락 구간까지
연장해서 반환하지 않는다. 조회 자체는 DB·ID 상태 변경, 카드 생성·전송을 수행하지 않는다.
