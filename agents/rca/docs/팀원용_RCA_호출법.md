# RCA에 테스트 카드 보내기 — 처음부터 끝까지 (5분)

RCA 서버 주소: `http://172.21.113.10:8105/mcp` (11/9 통합, 이민혁 노트북. 주소가 바뀌면 채팅으로 알림)

## 1. 폴더 만들기
바탕화면에 `rca-test` 폴더를 만든다. (아무 데나 상관없음)

## 2. 파일 저장
메모장이나 VS Code에 아래 코드를 붙여넣고 그 폴더에 **`test_rca.py`** 로 저장.
메모장이면 파일 형식을 "모든 파일"로 바꾸고 저장 — 안 그러면 `test_rca.py.txt`가 된다.
저장 전에 `"msg_id"`와 `"source"` 두 줄을 본인 에이전트로 (`metric` / `log` / `trace` / `knowledge`).

```python
import asyncio, json
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

card = {
    "msg_id": "log-test-1",            # ← 본인 에이전트 이름으로
    "type": "prediction",
    "source": "log",                   # ← metric / log / trace / knowledge
    "service": "ts-order-service",
    "observed_at": "2026-11-09T08:00:00.000Z",
    "horizon_min": 10, "probability": 0.7,
    "evidence": [],
}

async def main():
    async with streamablehttp_client("http://172.21.113.10:8105/mcp") as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("report_evidence", {"card": card})
            print(json.dumps(json.loads(res.content[0].text), ensure_ascii=False, indent=2))
asyncio.run(main())
```

## 3. 터미널 열기
- Windows: `rca-test` 폴더를 탐색기로 연 상태에서 주소창에 `powershell` 입력 → Enter
- Mac: 터미널에서 `cd ~/Desktop/rca-test`

## 4. 라이브러리 설치 (한 번만)
```
pip install "mcp>=1.10,<2"
```
본인 에이전트 가상환경이 있으면 거기서 해도 된다. 이미 있으면 "already satisfied".

## 5. 실행
```
python test_rca.py
```

## 6. 결과 읽기
| 출력 | 뜻 | 할 것 |
|---|---|---|
| `"accepted": true`, `"incident_id": "INC-2026…"` | 성공. 네트워크·서버·봉투 다 통과 | 7번으로 |
| `"accepted": false`, `"error": {"code", "field"}` | 네트워크는 됐고 카드 어딘가가 규격과 다름 | 출력 통째로 복사해서 RCA에게 |
| 한참 멈췄다가 `ConnectError` / `timed out` | RCA 컴퓨터까지 못 닿음 | 브라우저에 주소 입력 → JSON 나오면 코드 문제, "연결할 수 없음"이면 네트워크 문제. 어느 쪽인지 알려 주기 |
| `ModuleNotFoundError: No module named 'mcp'` | 다른 Python에 설치됨 | `python -m pip install "mcp>=1.10,<2"` |

## 7. 진짜 테스트
6번이 성공했으면 `card = {...}`를 **본인 명세 PDF 5절의 샘플 카드**로 통째로 바꿔 한 번 더 실행.
통과하면 통합 할 일의 절반은 끝. 거절되면 그게 오늘 맞출 지점 — 출력을 보내 주세요. RCA 쪽이 틀렸을 수도 있습니다.

## 참고 — RCA 도구 3개 (+ 사람용 approve_action)
- memory_leak 대본의 첫 후보 A11은 `require_approval`입니다. 기본(승인 모드 `recommend`)에서는 A11을 추천으로만 남기고(`get_incident.pending_approval.kind: recommendation`) A3가 바로 실행됩니다.
  서버를 `RCA_APPROVAL_MODE=wait`로 띄우면 A11 승인 대기(`awaiting_approval`)에서 멈춥니다 — `python tests/approve.py INC-… A11 approve|reject`로 답하거나 `run_scenario.py --inproc --approve` 옵션을 쓰세요.
- `report_evidence(card)` (= `submit_card`) — 카드 보내기. type은 `detection` / `prediction` / `evidence`
- `report_verification(card)` (= `submit_verification`) — Metric 검증 결과. type `verification`
- `get_incident(incident_id=...)` 또는 `get_incident(service=...)` — 장애 상태 조회. 봉투 없이 인자만
