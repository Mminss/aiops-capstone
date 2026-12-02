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

## 환경변수 (`.env.example`)

| 변수 | 기본 | 뜻 |
|---|---|---|
| `METRIC_MCP_URL` `LOG_MCP_URL` `TRACE_MCP_URL` `KNOWLEDGE_MCP_URL` | `http://localhost:810N/mcp` | 상대 에이전트 주소 (5초 타임아웃, 실패하면 "확인 불가"로 진행) |
| `RCA_HOST` · `RCA_PORT` | `127.0.0.1` · `8105` | RCA 서버 바인드 주소 |
| `RCA_NAMESPACE` | `default` | kubectl 명령마다 붙는 `-n` |
| `RCA_KUBE_CONTEXT` | 없음 | 있으면 kubectl 명령마다 `--context <값>` (12/01 #59). `RCA_EXECUTE=1`인데 없으면 실제 적용·롤백 거부 (dry-run까지) |
| `RCA_EXECUTE` | 없음 | `1`이면 게이트 auto + dry-run ok True 인 조치를 실제 적용 (아니면 dry-run까지). `RCA_KUBE_CONTEXT` 와 함께 |
| `RCA_KILL_SWITCH` | 없음 | `1`이면 게이트 1에서 전부 멈춤 |
| `RCA_APPROVAL_MODE` | policy.yaml `approval.mode` (recommend) | `recommend` 추천만 기록 + auto 즉시 · `wait` 첫 require_approval 에서 승인 대기 |
| `RCA_LLM_PROVIDER` | `none` | `anthropic` · `openai` · `none`. none 이면 LLM 호출 자체가 없다 (규칙만, 지금과 같은 동작) |
| `RCA_LLM_API_KEY` | 없음 | provider 의 키. 없으면 provider 가 있어도 "llm 확인 불가" |
| `RCA_LLM_MODEL` | anthropic `claude-sonnet-5-5` · openai `gpt-4o-mini` | 모델 이름 |
| `RCA_LLM_TIMEOUT_S` | `30` | LLM 호출 하나의 타임아웃 (초) |

LLM 은 규칙의 보조만 한다 (SPEC 10절): 규칙이 동점으로 못 가른 원인 후보 **안에서** 하나 고르기(`cause_reason: "LLM 선택: …"`) · 게이트 뒤 원인·조치 설명(뒤에서,
`get_incident.llm`) · 닫힌 뒤 markdown 보고서(`get_incident.report`). 원인은 있는데 조치가 못 나가 사람에게 넘기는 escalated 에도 설명을 붙이고 닫힐 때 보고서를 쓴다
(원인 없는 escalated·expired 는 호출 없음). 실패·타임아웃이면 규칙 결과 그대로. 새 라이브러리 없이 httpx 로 직접 부르고 프롬프트는 `rca/prompts/*.md`.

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

T+5m 검증 카드(outcome +1)를 받으면 **조치가 실제로 적용된 경우**(`RCA_EXECUTE=1` + 클러스터, `actions[0].executed.ok` true) 장애는 `resolved`로 닫히고(`closed_at`),
뒤에서 점수표 갱신과 `knowledge.store_evaluation`(`executed: true`)이 나간다 — 대본은 그 응답이 `get_incident`의 `evaluation`에 찍힐 때까지 기다린다.
outcome 0·−1이면 `escalated`(note "조치 효과 없음" / "악화 — 수동 롤백 필요")로 닫힌다.
**dry-run까지만이면**(kubectl 없음, `RCA_EXECUTE` 없음 — mock 통합·CI가 이 경우) 검증 결과는 참고일 뿐이라 +1이어도 닫히지 않고 **열린** `escalated`(note "dry-run 까지만 — 실제 적용 안 됨. 검증 결과(+1)는 참고. 조치 A3 확인 필요")로 남는다 —
`escalated_close_s`(600초) 타이머와 닫기 전 확인이 닫는다. 점수표 갱신이 없고 `store_evaluation`도 보내지 않는다(`evaluation` null). 11/30, #51 · PR #58.
끝에 `cause == memory_leak`, `actions[0] ∈ {A3, A11}`, `status`가 기대값(실제 적용이면 `resolved`+`closed_at`+`evaluation.accepted`, dry-run이면 열린 `escalated`+`evaluation` null) 이면 종료 코드 0. 조치 후보·게이트 5단계 판정이 그대로 찍힌다.
`kubectl`이 없으면 dry-run은 "kubectl 없음"으로 경고 통과하고 A3 메모리 한도는 `policy.yaml action_params.A3.default_value`(1Gi) 가정값을 쓴다
(클러스터가 있으면 현재 한도 × 1.5, 최대 4Gi). 실제 적용(`execute`)은 `RCA_EXECUTE=1`이 아니면 항상 거부.
검증 카드가 `policy.yaml verification_timeout_s`(180초) 안에 안 오면 `escalated` "검증 응답 없음"으로 닫힌다 (조치가 실제로 적용됐으면 닫지 않고 열린 `escalated` "검증 응답 없음 (180초) — 적용된 조치 A3 확인 필요").
실제로 적용된 조치가 있는 열린 장애(롤아웃 미완료·`start_verification` 확인 불가·검증 응답 없음)는 단계가 올라도 파이프라인을 다시 돌리지 않는다 — 카드만 붙고 로그 "재실행 안 함 — 이미 적용된 조치 A3 있음, 사람 확인 필요" (12/01). dry-run 장애는 다시 돈다.
파이프라인이 `escalated`로 끝난 장애(원인 불명 L2+·auto 후보 없음·실행 실패 등)는 **마지막 카드**에서 `policy.yaml escalated_close_s`(600초) 조용하면 닫힌다(note 유지) — 그 뒤 같은 서비스 카드는 새 INC
(직전 장애가 `relink_s` 안에 닫혔으면 `previous_incident_id`로 연결하고, 앞 장애의 마지막 카드부터 `evidence_reuse_s` 안에 받은 카드의 증거를 이어받는다 → `get_incident.inherited_evidence`).
파이프라인이 다시 돌아 조치가 새로 정해지면 앞 조치는 `get_incident.action_history`에 남는다(`rollback_command` 포함, 12/02 #68).
Trace는 EV-13(전파)을 보내지 않으므로 RCA가 EV-12를 모아 만든다 → `get_incident.derived_evidence` (`basis` `fan_in` = 같은 callee로 호출자 2곳 이상 · `single_caller` = 호출자 1곳인데 그 caller의 다른 구간이 정상, 12/02 #67).
호출자가 1곳이면 `trace.get_evidence(service=<caller>)`를 한 번 더 부르고 RCA가 다른 서비스로 받은 Trace 카드도 본다 — 결과는 `get_incident.single_caller_check`와 로그 `단일 호출자 확인 (isolated|caller_slow|unavailable|skipped): …`에.
(실환경 Trace는 카드 `service`가 callee라 caller 쪽 조회만으론 caller의 하위 구간이 안 보인다 — SPEC 2절.) 장애 서비스가 caller인 하위 구간 EV-12가 있으면 `network_delay`는 반증된다.
닫기 직전에는 최근 `escalated_recheck_window_s`(300초)를 한 번 더 본다 — `trace.get_evidence`에 증거가 있거나, `metric.get_series`의 최근 구간 중앙값(p99_ms·error_rate, 점 12개 이상)이 `metric.get_baseline`(장애 열린 시각 기준)의 평소 p50보다
`policy.yaml escalated_recheck`의 배수(2.0)·최소 차이(100ms·0.01) 이상 높으면 "닫기 보류"로 두고 600초 뒤 다시 (12/01 #61·#62 리뷰 — burn rate 1h는 누적이라 회복 뒤에도 최대 1시간 높아 안 쓰고, 마지막 한 점·p95는 흔들려 중앙값끼리. baseline이 없거나 점이 부족하면 확인 불가 → Trace만으로),
둘 다 확인 불가면 닫고, 열린 뒤 `escalated_max_open_s`(3600초)를 넘으면 확인 없이 닫는다 (11/30). 원인이 없는 채 열려 있는 장애는 `rediagnose_s`(120초)마다 다시 진단하고,
L1 `diagnosing`은 `diagnosing_close_s`(1800초) 안에 조치 단계로 못 가면 `expired`로 닫힌다. 로그는 stdout 과 `data/rca.log`(`RCA_LOG_FILE`) 양쪽에, 시각은 UTC ms Z.
판정 기록은 `data/gate_decisions.jsonl`, 점수표는 `data/scoreboard.json`·`score_history.jsonl`, 마지막 INC 번호는 `data/incident_seq.json`(재시작 뒤 이어 감, 지우면 001부터) (모두 gitignore).
게이트 2(영향 검토)가 보는 값은 조치별 — 카탈로그 `impact_check`, A3는 `replicas`만 (cpu_ratio 조건 제외).
점수표에 넣는 reward는 SPEC 9절 보상 공식(`rca/reward.py`, 가중치는 `rules/policy.yaml reward:`, 조치의 cost·disruption은 카탈로그) —
로그에 `reward=+0.36 (slo … lat … res … dis … rec … pro …)`처럼 항별로 찍히고 `get_incident actions[0].reward`에도 남는다.
`--outcome -1`(또는 `0`)로 검증 카드의 outcome을 바꿀 수 있다 — −1이면 실제 적용된 조치는 롤백 뒤 `rolled_back`, 아니면 `escalated`.

## 승인 모드와 승인 대기 (`awaiting_approval`, SPEC 2절 `approve_action`)

`rules/policy.yaml approval.mode` (환경변수 `RCA_APPROVAL_MODE`가 우선):
- **`recommend` (기본)** — `require_approval` 후보는 `get_incident`의 `pending_approval = {kind: "recommendation", action_id, gate, reason, requested_at, …}`로
  추천만 남기고 다음 후보를 본다. `auto` 후보가 나오면 바로 실행 (승인 대기·타이머 없음). 대본의 memory_leak은 A11 추천 + **A3 즉시 실행**.
  이 상태에서 `approve_action`을 부르면 `invalid_envelope`(field `action_id`, "A3 진행 중 — A11은 추천만, 승인 대기 아님"). `auto` 후보가 하나도 없을 때만 아래 승인 대기.
- **`wait`** — 후보를 점수순으로 게이트에 넣다가 **첫 `require_approval`**을 만나면(그 앞에 `auto` 후보가 없을 때) 거기서 멈춘다 — `status: awaiting_approval`,
  `pending_approval = {kind: "waiting", action_id, gate, reason, requested_at, expires_at, cards_since, last_card_at}`. 대본의 memory_leak은 첫 후보 A11이 `schema_changed`를 몰라
  늘 여기서 멈춘다. `policy.yaml approval.wait_s`(600초) 안에 사람이 답하지 않으면 거절과 같다(다음 후보 A3로). 대기 중 카드는 붙기만 하고 `cards_since`·`last_card_at`만 오른다.

```bash
python tests/peek.py INC-20261119-001                       # pending_approval 확인
python tests/approve.py INC-20261119-001 A11 approve        # snapshot·dry-run 다시 → ok True 면 실행 경로(가정값 금지·RCA_EXECUTE 규칙 그대로) → verifying
                                                            #   실패면 실행 안 하고 다음 후보 (note "승인 뒤 dry-run 실패"). 클러스터 없음(ok None)은
                                                            #   dry-run 모드면 경고 통과(A11 경로), RCA_EXECUTE=1 이면 다음 후보
python tests/approve.py INC-20261119-001 A11 reject         # 그 후보를 빼고 다음 후보부터 다시 게이트 (A3 auto → 실행 / 또 승인 대기 / 없으면 escalated)
python tests/approve.py INC-… A11 approve --approver minhyuk --note "배포 직후라 롤백 OK"   # approver 기본은 USERNAME
python tests/run_scenario.py --inproc                       # 기본 recommend: A11 추천만 + A3 즉시 (승인 대기 없음)
python tests/run_scenario.py --inproc --approve             # RCA_APPROVAL_MODE=wait 를 켜고 A11 승인 대기 → approve → A11 경로로 끝까지
RCA_APPROVAL_MODE=wait python -m rca.server                 # HTTP 서버를 wait 모드로 (그래야 tests/approve.py 로 답할 것이 생긴다)
```

접수 응답은 `{accepted, incident_id, action_id, decision, status}` (status는 접수 직후 값: approve `executing`, reject `planned`). 모르는 incident는
`unknown_incident`, 대기 중이 아니거나 action_id가 다르면 `invalid_envelope`(field `action_id`). 승인·거절·시간 초과는 `data/approvals.jsonl`에 한 줄씩,
승인된 판정은 `gate_decisions[].approved_by`·`approved_at`.

## 실제 실행 켜기 (kind 등 진짜 클러스터, SPEC 8절)

기본은 **dry-run까지**다. 아래를 켜면 게이트가 `auto`이고 `--dry-run=server`가 진짜로 성공한 조치만 실제로 적용한다.

```bash
export RCA_NAMESPACE=default      # kubectl 명령마다 -n 으로 붙음. 기본 default (Windows: $env:RCA_NAMESPACE = "default")
export RCA_KUBE_CONTEXT=kind-aiops  # kubectl 명령마다 --context 로 붙음 (12/01 #59). 없으면 RCA_EXECUTE=1 이어도 실제 적용·롤백 거부 — 다른 사람 클러스터로 안 나가게
export RCA_EXECUTE=1              # 이게 없으면 execute·rollback 은 무조건 거부
export KUBECONFIG=...             # 최소 권한 계정 권장 — deploy/README.md (rca-actuator ServiceAccount)
python tests/run_scenario.py --inproc               # A3: 현재 한도 2Gi → 3072Mi 로 실제 적용, rollout status 완료 뒤 검증 +1 → resolved
python tests/run_scenario.py --inproc --outcome -1  # 검증 −1 → rollback_command(이전 한도) 실행 → rolled_back
```

서버 시작 로그 `kubectl: namespace=… context=… RCA_EXECUTE=…` 한 줄로 어느 클러스터에 명령이 나가는지 확인한다.

주의:
- `RCA_EXECUTE=1`은 **Deployment를 진짜로 바꾼다** (파드가 롤링 교체된다). 시연 뒤엔 환경변수를 지우고 한도·replicas를 확인할 것.
- dry-run이 `ok None`(kubectl·클러스터 없음)이면 `RCA_EXECUTE=1`이어도 실행하지 않는다. 실패하면 `escalated` "실행 실패".
- **파드가 바뀌는 조치(A1·A3·A6·A7·A11, 카탈로그 `rollout_wait`)는 롤아웃이 끝난 뒤 검증을 시작한다** (12/01 #62 — A3 실행 직후 검증해 새 파드 Ready 전에 +1이 났다).
  `kubectl rollout status --timeout=<policy rollout_timeout_s>s`(600초)를 기다려 끝난 시각을 `t0`으로, 실행 직전 시각을 `action_started_at`으로 `start_verification`에 보낸다 (`actions[0].started_at`·`rollout {ok, waited_s, output}`).
  시간 안에 안 끝나면 `escalated` "롤아웃 미완료 — …" (검증 안 함, 자동 롤백 없음). 기다리는 동안 `executing` — 같은 서비스 카드는 붙기만, 다른 장애는 막히지 않는다.
- **가정값이 하나라도 있으면 실행하지 않는다** (replicas·CPU limit·메모리 한도 중 Deployment에서 못 읽어 policy 값을 쓴 것).
  `executed = {ok: null, reason: "가정값 있음 — 실행 안 함: memory_limit"}`, 롤백 명령도 없음(null). limit 없는 Deployment가 그 경우.
- 닫힌 장애에 `revised: true` 검증 카드(Metric 정정)가 오면: −1은 실행됐으면 롤백 → `rolled_back`, 0은 `escalated` "정정 — 조치 효과 없음",
  +1은 기록만. −1·0은 점수표를 정정 reward로 다시 갱신하고 `store_evaluation`을 같은 incident_id로 다시 보낸다 (Knowledge upsert).
  실제 실행이 아닌(dry-run) 장애의 정정 카드는 닫지도 다시 열지도 않고 outcome·note("정정 — dry-run 까지만 …")만 고친다 — 점수표·`store_evaluation` 없음.
- 롤백은 카탈로그 `rollback_cmd`가 있는 조치(A1·A3·A12)만. A11(rollout undo)·A6·A7은 −1이어도 `escalated` "수동 롤백 필요".
- A3 롤백 값은 실행 전에 읽은 한도, A1 롤백 값(`<current>`)은 Metric 응답 → Deployment `.spec.replicas`(kubectl) 순으로 읽은 replicas. 둘 다 없을 때만 `policy.yaml assume_replicas` 가정값(게이트 2 reason에 "(가정값)").
- 게이트 2의 CPU limit도 Deployment `limits.cpu`에서 읽고, 못 읽으면 `policy.yaml cpu_limit_cores` 가정값.
  replicas·CPU limit·메모리 한도는 한 바퀴에 `kubectl get deployment -o json` 한 번(`deployment_snapshot`)으로 읽는다.
- kubectl 명령이 Windows에서 한 번에 3~5초 걸린다 (dry-run 2번 + 실행 1번 ≈ 10초). 이벤트 루프는 막지 않는다.

## 팀원용: RCA 부르기

도구 이름: `report_evidence(card)`, `report_verification(card)`, `get_incident(incident_id, service)`. (사람이 부르는 `approve_action`은 위 승인 대기 절.)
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
