"""공통 mock 서버. common/mocks/<agent>/<tool>.json 파일 하나 = 도구 하나, 내용을 그대로 돌려준다.

    python common/mocks/mock_server.py metric 8101     # 레포 루트에서

인자 이름에 `from` 같은 파이썬 예약어가 있어 함수 시그니처로는 표현이 안 되므로,
FastMCP의 list_tools/call_tool을 덮어써서 어떤 인자든 받는다. 받은 인자는 print.
fixture는 호출할 때마다 다시 읽는다 (서버를 다시 띄우지 않고 응답을 바꿀 수 있게).
"""
import json
import sys
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import Tool

FIXTURES = Path(__file__).resolve().parent     # common/mocks/<agent>/*.json


class MockServer(FastMCP):
    def __init__(self, agent: str, port: int):
        super().__init__(agent, host="0.0.0.0", port=port)
        self.agent = agent
        self.dir = FIXTURES / agent

    def _files(self) -> dict[str, Path]:
        return {p.stem: p for p in sorted(self.dir.glob("*.json"))}

    async def list_tools(self) -> list[Tool]:
        return [Tool(name=name, description=f"mock: common/mocks/{self.agent}/{p.name}",
                     inputSchema={"type": "object", "additionalProperties": True})
                for name, p in self._files().items()]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict:
        print(f"[mock {self.agent}] {name} {json.dumps(arguments, ensure_ascii=False)}", flush=True)
        path = self._files().get(name)
        if path is None:
            raise ToolError(f"unknown tool: {name}")
        return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python common/mocks/mock_server.py <agent> <port>")
    agent, port = sys.argv[1], int(sys.argv[2])
    server = MockServer(agent, port)
    print(f"[mock {agent}] :{port}/mcp tools={list(server._files())}", flush=True)
    server.run(transport="streamable-http")
