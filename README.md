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

```bash
.venv/bin/python common/mocks/rca/simple_rca.py                                    # 가짜 RCA :8105
METRIC_FIXED_PREDICTION=ts-order-service:10:0.78 .venv/bin/python -m metric_agent.server   # :8101
LOG_FIXED_PREDICTION=ts-order-service:15:0.82 .venv/bin/python -m log_agent.server         # :8102
```

실환경은 `METRIC_SOURCE=prometheus PROMETHEUS_URL=…`, `LOG_SOURCE=loki LOKI_URL=…`. 나머지 환경 변수는 각 `server.py` 맨 위 설명 참고.
