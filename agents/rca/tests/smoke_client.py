"""실제 HTTP 스모크 테스트. 먼저 `python -m rca.server`를 띄운 뒤:

    python tests/smoke_client.py [URL]      # 기본 http://localhost:8105/mcp
"""
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from tests.cards import metric_prediction


async def main(url: str):
    card = metric_prediction(msg_id=f"smoke-{int(time.time() * 1000)}")
    async with streamablehttp_client(url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("report_evidence", {"card": card})
    res = json.loads(result.content[0].text)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return res


if __name__ == "__main__":
    res = asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8105/mcp"))
    sys.exit(0 if res.get("incident_id") else 1)
