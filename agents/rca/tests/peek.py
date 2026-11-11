"""RCA 서버에 지금 상태를 묻는다 (통합 날 확인용).

    python tests/peek.py                       # ts-order-service 의 열린 장애
    python tests/peek.py ts-payment-service    # 다른 서비스
    python tests/peek.py INC-20261109-001      # incident_id 로
"""
import asyncio, json, sys
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

URL = "http://localhost:8105/mcp"
arg = sys.argv[1] if len(sys.argv) > 1 else "ts-order-service"
args = {"incident_id": arg} if arg.startswith("INC-") else {"service": arg}

async def main():
    async with streamablehttp_client(URL) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("get_incident", args)
            data = res.structuredContent or json.loads(res.content[0].text)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            if data.get("found"):
                print(f"\n→ {data['incident_id']} · {data['service']} · level {data['level']} · {data['status']}")

asyncio.run(main())
