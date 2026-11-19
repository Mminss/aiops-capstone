"""승인 대기(awaiting_approval) 중인 조치에 사람이 답한다 — RCA 서버의 approve_action 을 HTTP 로 한 번 부른다 (시연용).

    python tests/approve.py INC-20261119-001 A11 approve                 # 그 후보를 실행 경로로 → verifying
    python tests/approve.py INC-20261119-001 A11 reject                  # 그 후보를 빼고 다음 후보부터 다시 게이트
    python tests/approve.py INC-… A11 approve --approver minhyuk --note "배포 직후라 롤백 OK" [URL]

URL 기본 http://localhost:8105/mcp. approver 기본값은 환경변수 USERNAME(USER), 없으면 "operator".
무엇을 기다리는지는 `python tests/peek.py INC-…` 의 pending_approval 에 있다.
응답 {accepted, incident_id, action_id, decision, status} 를 찍고, accepted 면 종료 코드 0.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")     # Windows 콘솔(cp949) 대비

from mcp import ClientSession                                   # noqa: E402
from mcp.client.streamable_http import streamablehttp_client    # noqa: E402

DEFAULT_URL = "http://localhost:8105/mcp"


def parse(argv: list[str]) -> dict:
    opts = {"approver": os.environ.get("USERNAME") or os.environ.get("USER") or "operator", "note": None, "url": DEFAULT_URL}
    rest = []
    i = 0
    while i < len(argv):
        if argv[i] in ("--approver", "--note") and i + 1 < len(argv):
            opts[argv[i][2:]] = argv[i + 1]
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    if len(rest) < 3 or rest[2] not in ("approve", "reject"):
        sys.exit(__doc__)
    opts |= {"incident_id": rest[0], "action_id": rest[1], "decision": rest[2]}
    if len(rest) > 3:
        opts["url"] = rest[3]
    return opts


async def main(o: dict) -> dict:
    args = {k: o[k] for k in ("incident_id", "action_id", "decision", "approver", "note")}
    async with streamablehttp_client(o["url"], terminate_on_close=False) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("approve_action", args)
    return res.structuredContent or json.loads(res.content[0].text)


if __name__ == "__main__":
    opts = parse(sys.argv[1:])
    res = asyncio.run(main(opts))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res.get("accepted"):
        print(f"\n→ {opts['incident_id']} {opts['action_id']} {opts['decision']} 접수 · 지금 status {res['status']} "
              f"(이어 도는 결과는 python tests/peek.py {opts['incident_id']})")
    else:
        e = res.get("error") or {}
        print(f"\n!! 거절 {e.get('code')} (field {e.get('field')}): {e.get('message')}")
    sys.exit(0 if res.get("accepted") else 1)
