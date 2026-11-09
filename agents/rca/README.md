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
python -m rca.server                 # agents/rca 에서. 0.0.0.0:8105, 경로 /mcp
python tests/smoke_client.py         # 다른 창에서: report_evidence 한 번 → incident_id 출력
pytest                               # 서버 없이 도구 함수 직접 검증 (레포 루트에선 python -m pytest agents/rca)
```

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
