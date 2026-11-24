# aiops-capstone

멀티 에이전트 AIOps 캡스톤 프로젝트. 기준 문서: 통합 연동 명세 v1 (11/9 킥오프).

## 구조

```
agents/
  metric/     # MCP 서버 :8101
  log/        # MCP 서버 :8102
  trace/      # MCP 서버 :8103
  knowledge/  # MCP 서버 :8104
  rca/        # MCP 서버 :8105
common/
  policy.yaml           # 단계 경계 · 전송 하한 · 정상 기준 (공용)
  evidence_codes.yaml   # EV-01~18 (RCA 작성)
  mocks/                # 에이전트별 mock MCP 서버·응답
.env.example            # MCP 서버 주소
```

## 공통 규칙 (확정)

- 시간: ISO 8601 UTC, 밀리초까지 (`2026-11-09T05:20:00.000Z`), NTP 동기화. 분석 구간은 `[from, to)`
- 필드 이름: snake_case, 단위는 이름에 (`p99_ms`, `mem_mib`, `recovery_s`, `horizon_min`). 확률 0~1
- `source`: `metric` · `log` · `trace` · `knowledge` · `rca`
- `incident_id`: RCA 발급 `INC-YYYYMMDD-NNN`. 첫 카드는 `null`
- `msg_id`: 전역 유일, 같은 `msg_id`는 한 번만 처리. 응답은 `reply_to` = 요청 `msg_id`
- MCP: 에이전트마다 서버 1개, streamable HTTP
- 정상일 때 주기적 카드를 보내지 않음. 생존 여부는 MCP 서버 상태로 확인

## 11/9 킥오프 결정 (통합 연동 명세 v1 추천안 전부 채택)

- 일정: 11/13 mock 서버로 1차 통합, 11/16 실환경 통합
- 봉투 v2: `verification` type · `burn_rate` · `ev_code` · evidence `data` 객체. 모르는 필드는 오류
- 구조화 객체 이름 `data` 로 통일, basis 는 `trend` · `pattern` · `case` · `null`
- 증거 ID는 에이전트 안에서 계속 증가 (`met-ev-516`)
- 봉투는 카드와 응답만, 조회·명령 도구 입력은 인자만. 등록 이름은 점 없이 (`report_evidence`)
- 도구별 타임아웃, 호출 상한 10초, 같은 `msg_id` 로 1회 재시도, 넘으면 "확인 불가"로 기록하고 진행
- Trace `check_action_impact` 는 1차에서 RCA 대체 규칙(남은 replica CPU < 60%), 사건 요약에서 조치 결과 제외
- 1차 통과 기준: RCA 메모리 누수 통합 테스트 대본
- mock 서버는 `common/mocks/` 에 두고 전원 사용

## 작업 규칙

- `main` 직접 푸시 금지, PR 리뷰 1명 이상
- `common/` 변경은 통합 담당 리뷰
- 각자 mock 응답은 `common/mocks/<에이전트>/`에

## 개발 환경

```bash
python3.11 -m venv .venv            # 3.11 이상
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q
```

## Log · Metric 실행 (공용 서버 없이 가짜 데이터로)

레포 루트에서 실행한다 (`common/envelope.py` 를 import).

```bash
(cd agents/rca && PYTHONPATH=../.. ../../.venv/bin/python -m rca.server)               # 진짜 RCA :8105 (레포 루트 venv)
METRIC_FIXED_PREDICTION=ts-order-service:10:0.78 .venv/bin/python -m metric_agent.server   # :8101
LOG_FIXED_PREDICTION=ts-order-service:15:0.82 .venv/bin/python -m log_agent.server         # :8102
```

실환경은 `METRIC_SOURCE=prometheus PROMETHEUS_URL=…`, `LOG_SOURCE=loki LOKI_URL=…`. 나머지 환경 변수는 각 `server.py` 맨 위 설명 참고.

실환경 예측:
- Metric 은 `METRIC_MODEL=<경로>/metric_worker01_patchtst.pt` (모델 파일은 저장소에 없음), `METRIC_FIXED_PREDICTION` 은 쓰지 않는다.
- Log 는 `LOG_MODEL` · `LOG_FIXED_PREDICTION` 둘 다 비워 예측 카드를 끈다 (탐지 카드·조회 도구만).
  CNN 은 worker01 데이터에서 장애 전 신호를 못 찾아 (정답 기준 2가지 모두 PR-AUC ≈ 양성 비율, 정상 run 오경보) 운영에 넣지 않는다. 재현: `ml/train_log_cnn.py`.
