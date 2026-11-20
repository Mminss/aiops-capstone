# RCA 에이전트

AIOps 다섯 에이전트 중 RCA. MCP(Streamable HTTP) 서버 `:8105/mcp`. 규격은 `docs/SPEC.md`.

## 설치

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt   # mcp>=1.10,<2 (2.x는 FastMCP가 없어 안 됨)
```

## RCA 서버 띄우기

```bash
python -m rca.server                 # agents/rca 에서. 기본 127.0.0.1:8105, 경로 /mcp (RCA_HOST·RCA_PORT 환경변수)
python tests/smoke_client.py         # 다른 창에서: report_evidence 한 번 → incident_id 출력
pytest                               # 서버 없이 도구 함수 직접 검증 (레포 루트에선 python -m pytest agents/rca)
```

공용 서버는 127.0.0.1(연구실 규칙, 외부는 SSH 터널), 노트북에서 팀원이 직접 붙을 땐 `RCA_HOST=0.0.0.0`.

## 상대 에이전트 mock 4개

`common/mocks/<agent>/<tool>.json` 파일 하나가 도구 하나이고, 내용이 그대로 응답이 된다.
받은 인자는 콘솔에 찍힌다. 레포 루트에서 창 4개:

```bash
python common/mocks/mock_server.py metric 8101
python common/mocks/mock_server.py log 8102
python common/mocks/mock_server.py trace 8103
python common/mocks/mock_server.py knowledge 8104
```

RCA 쪽에서 부르기 (주소는 `METRIC_MCP_URL` `LOG_MCP_URL` `TRACE_MCP_URL` `KNOWLEDGE_MCP_URL` 환경변수(.env.example), 기본 localhost):

```python
from rca import clients
clients.call("metric", "get_burn_rate", service="ts-order-service")   # 실패하면 None
```

## 통합 대본 돌려 보기 (`tests/run_scenario.py`)

mock 4개(위)를 띄운 상태에서:

```bash
python -m rca.server                 # agents/rca, 창 하나
python tests/run_scenario.py         # 다른 창. Log 예측 → Metric 예측 → (파이프라인) → Metric 검증 카드 순서로 보내고 get_incident 로 확인
python tests/run_scenario.py --inproc   # RCA 서버 없이 이 프로세스에서 도구 함수를 직접 부른다 (mock 4개는 필요)
```

T+5m 검증 카드(outcome +1)를 받으면 장애는 `resolved`로 닫히고(`closed_at`), 뒤에서 점수표 갱신과 `knowledge.store_evaluation`이 나간다 —
대본은 그 응답이 `get_incident`의 `evaluation`에 찍힐 때까지 기다린다. outcome 0·−1이면 `escalated`(note "조치 효과 없음" / "악화 — 수동 롤백 필요")로 닫힌다.
끝에 `cause == memory_leak`, `actions[0] ∈ {A3, A11}`, `status == resolved`, `evaluation.accepted` 이면 종료 코드 0. 조치 후보·게이트 5단계 판정이 그대로 찍힌다.
`kubectl`이 없으면 dry-run은 "kubectl 없음"으로 경고 통과하고 A3 메모리 한도는 `policy.yaml action_params.A3.default_value`(1Gi) 가정값을 쓴다
(클러스터가 있으면 현재 한도 × 1.5, 최대 4Gi). 실제 적용(`execute`)은 `RCA_EXECUTE=1`이 아니면 항상 거부.
검증 카드가 `policy.yaml verification_timeout_s`(180초) 안에 안 오면 `escalated` "검증 응답 없음"으로 닫힌다.
파이프라인이 `escalated`로 끝난 장애(원인 불명 L2+·auto 후보 없음·실행 실패 등)는 `policy.yaml escalated_close_s`(600초) 뒤 닫힌다(note 유지) — 그 뒤 같은 서비스 카드는 새 INC.
판정 기록은 `data/gate_decisions.jsonl`, 점수표는 `data/scoreboard.json`·`score_history.jsonl` (모두 gitignore).
점수표에 넣는 reward는 SPEC 9절 보상 공식(`rca/reward.py`, 가중치는 `rules/policy.yaml reward:`, 조치의 cost·disruption은 카탈로그) —
로그에 `reward=+0.36 (slo … lat … res … dis … rec … pro …)`처럼 항별로 찍히고 `get_incident actions[0].reward`에도 남는다.
`--outcome -1`(또는 `0`)로 검증 카드의 outcome을 바꿀 수 있다 — −1이면 실제 적용된 조치는 롤백 뒤 `rolled_back`, 아니면 `escalated`.

## 실제 실행 켜기 (kind 등 진짜 클러스터, SPEC 8절)

기본은 **dry-run까지**다. 아래 둘을 켜면 게이트가 `auto`이고 `--dry-run=server`가 진짜로 성공한 조치만 실제로 적용한다.

```bash
export RCA_NAMESPACE=default      # kubectl 명령마다 -n 으로 붙음. 기본 default (Windows: $env:RCA_NAMESPACE = "default")
export RCA_EXECUTE=1              # 이게 없으면 execute·rollback 은 무조건 거부
export KUBECONFIG=...             # 최소 권한 계정 권장 — deploy/README.md (rca-actuator ServiceAccount)
python tests/run_scenario.py --inproc               # A3: 현재 한도 2Gi → 3072Mi 로 실제 적용, 검증 +1 → resolved
python tests/run_scenario.py --inproc --outcome -1  # 검증 −1 → rollback_command(이전 한도) 실행 → rolled_back
```

주의:
- `RCA_EXECUTE=1`은 **Deployment를 진짜로 바꾼다** (파드가 롤링 교체된다). 시연 뒤엔 환경변수를 지우고 한도·replicas를 확인할 것.
- dry-run이 `ok None`(kubectl·클러스터 없음)이면 `RCA_EXECUTE=1`이어도 실행하지 않는다. 실패하면 `escalated` "실행 실패".
- **가정값이 하나라도 있으면 실행하지 않는다** (replicas·CPU limit·메모리 한도 중 Deployment에서 못 읽어 policy 값을 쓴 것).
  `executed = {ok: null, reason: "가정값 있음 — 실행 안 함: memory_limit"}`, 롤백 명령도 없음(null). limit 없는 Deployment가 그 경우.
- 닫힌 장애에 `revised: true` 검증 카드(Metric 정정)가 오면: −1은 실행됐으면 롤백 → `rolled_back`, 0은 `escalated` "정정 — 조치 효과 없음",
  +1은 기록만. −1·0은 점수표를 정정 reward로 다시 갱신하고 `store_evaluation`을 같은 incident_id로 다시 보낸다 (Knowledge upsert).
- 롤백은 카탈로그 `rollback_cmd`가 있는 조치(A1·A3·A12)만. A11(rollout undo)·A6·A7은 −1이어도 `escalated` "수동 롤백 필요".
- A3 롤백 값은 실행 전에 읽은 한도, A1 롤백 값(`<current>`)은 Metric 응답 → Deployment `.spec.replicas`(kubectl) 순으로 읽은 replicas. 둘 다 없을 때만 `policy.yaml assume_replicas` 가정값(게이트 2 reason에 "(가정값)").
- 게이트 2의 CPU limit도 Deployment `limits.cpu`에서 읽고, 못 읽으면 `policy.yaml cpu_limit_cores` 가정값.
  replicas·CPU limit·메모리 한도는 한 바퀴에 `kubectl get deployment -o json` 한 번(`deployment_snapshot`)으로 읽는다.
- kubectl 명령이 Windows에서 한 번에 3~5초 걸린다 (dry-run 2번 + 실행 1번 ≈ 10초). 이벤트 루프는 막지 않는다.

## 팀원용: RCA 부르기

도구 이름: `report_evidence(card)`, `report_verification(card)`, `get_incident(incident_id, service)`.
`card`는 봉투 v2(`common/envelope.py`) 그대로. 모르는 필드가 있으면 `unknown_field`로 거절된다.

```python
import asyncio, json
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async def send(card):
    async with streamablehttp_client("http://<RCA주소>:8105/mcp") as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("report_evidence", {"card": card})
            return json.loads(res.content[0].text)   # {"accepted": true, "incident_id": ..., "level": ...}
```

운영 서버(worker01)에서 띄우고 끄는 순서는 [`docs/서버_운영.md`](docs/서버_운영.md).
