"""SPEC 6절 통합 대본(RCA 줄)을 mock 4개 상대로 순서대로 보내고 끝에 get_incident 로 확인한다.

    # 레포 루트에서 mock 4개 (metric 8101, log 8102, trace 8103, knowledge 8104) 를 띄운 뒤
    python -m rca.server                      # agents/rca 에서, 다른 창
    python tests/run_scenario.py              # RCA 서버에 HTTP 로 보낸다 (기본 http://localhost:8105/mcp)
    python tests/run_scenario.py --inproc     # RCA 서버 없이 도구 함수를 이 프로세스에서 직접 부른다 (mock 4개는 필요)
    python tests/run_scenario.py --inproc --outcome -1   # 검증 카드 outcome 을 −1 로 (기본 +1)
    python tests/run_scenario.py --inproc --approve      # 승인 모드 wait(RCA_APPROVAL_MODE=wait 를 이 프로세스에 켬) → A11 승인 대기 → approve → A11 경로

승인 모드 (policy.yaml approval.mode, 기본 recommend): A11 은 require_approval 이지만 추천(pending_approval kind recommendation)으로만 남고
      다음 후보 A3(auto) 가 바로 실행된다 — 승인 대기 없음. --approve 는 RCA_APPROVAL_MODE=wait 를 켜서 A11 에서 멈추게 한 뒤 approve 를 보낸다
      (--inproc 에서만 효과. HTTP 로 보낼 때는 서버 쪽에 RCA_APPROVAL_MODE=wait 를 줘야 한다).

대본: T+1m Log 예측 카드 → L1 · T+2m Metric 예측 카드 → L2 → (뒤에서 파이프라인) → T+5m Metric 검증 카드(outcome +1)
      → resolved · closed_at · (뒤에서) 점수표 갱신 + knowledge.store_evaluation.
승인 대기(wait 모드): memory_leak 의 첫 후보 A11 은 schema_changed 를 몰라 require_approval → 파이프라인이 awaiting_approval 에서 멈춘다.
      대본은 pending_approval 을 찍고 approve_action 을 부른다 — --approve 면 approve(A11 실행 경로), 아니면 reject(다음 후보 A3 auto).
      (사람이 직접 답하려면 python tests/approve.py INC-… A11 approve|reject)
끝에 cause == memory_leak, actions[0] ∈ {A3, A11}, status 가 기대값, store_evaluation 응답(evaluation) 있음이면 종료 코드 0.
기대 status (11/30, #51 · PR #58): 조치가 **실제로 적용됐을 때**(actions[0].executed.ok true — pipeline.executed_ok) outcome +1 → resolved · 0 → escalated ·
      −1 → rollback_command 있으면 rolled_back, 아니면 escalated, closed_at 있음, evaluation(store_evaluation 응답) 있음.
      실제 적용이 아니면(kubectl 없음 → dry-run 까지, CI scenario job 이 이 경우) outcome 과 무관하게 **열린** escalated(note "dry-run 까지만 — … 검증 결과(+1)는 참고",
      closed_at null — escalated_close_s 타이머와 닫기 전 확인이 닫는다) — 점수표 갱신 없음, store_evaluation 안 보냄(evaluation null).
RCA_EXECUTE=1 + RCA_KUBE_CONTEXT(12/01 #59 — 없으면 실제 적용 거부, executed {ok null, reason}) 이면 (kind 등 진짜 클러스터에서) 조치가 실제로 적용된다 —
      actions[0].executed 가 찍히고, 파드가 바뀌는 조치(A3 등, 카탈로그 rollout_wait)는 rollout status 완료를 기다린 뒤 검증 (#62: actions[0].rollout, t0 = 완료 시각,
      started_at = 실행 직전). dry-run 이면 rollout null · t0 = started_at.
"""
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
for p in (HERE, HERE.parents[1]):
    sys.path.insert(0, str(p))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")     # Windows 콘솔(cp949) 대비

from mcp import ClientSession                                   # noqa: E402
from mcp.client.streamable_http import streamablehttp_client    # noqa: E402

from rca.pipeline import executed_ok                           # noqa: E402  "실제 실행" 판정은 서버와 같은 함수
from tests.cards import log_prediction, metric_prediction      # noqa: E402

FINAL = {"verifying", "escalated", "resolved", "rolled_back"}
SETTLED = FINAL | {"awaiting_approval"}                                  # 파이프라인이 멈추는 자리 (승인 대기 포함)
EXPECTED_STATUS = {1: "resolved", 0: "escalated", -1: "escalated"}      # 실제 적용됐을 때. −1 은 rollback_command 있으면 rolled_back (main 에서 바꿈)
NOT_EXECUTED_STATUS = "escalated"                                       # dry-run 까지면 outcome 과 무관 (11/30)
WAIT_S = 60
CLOSE_WAIT_S = 15       # 검증 카드 뒤 store_evaluation 까지 (5초 타임아웃 × 재시도 1회 + 여유)


class Http:
    def __init__(self, url):
        self.url = url

    async def call(self, tool, **args):
        async with streamablehttp_client(self.url, terminate_on_close=False) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool(tool, args)
        return res.structuredContent or json.loads(res.content[0].text)

    async def settle(self, incident_id):
        for _ in range(WAIT_S * 2):
            inc = await self.call("get_incident", incident_id=incident_id)
            if inc["status"] in SETTLED:
                return inc
            await asyncio.sleep(0.5)
        return inc

    async def settle_close(self, incident_id, wait_eval=True):
        """검증 카드 뒤 store_evaluation 응답(evaluation)이 기록될 때까지. Knowledge 가 없으면 CLOSE_WAIT_S 뒤 그대로.
        wait_eval=False(dry-run — store_evaluation 을 안 보낸다)면 바로 상태만 읽는다."""
        for _ in range(CLOSE_WAIT_S * 2 if wait_eval else 1):
            inc = await self.call("get_incident", incident_id=incident_id)
            if not wait_eval or inc["evaluation"] is not None:
                return inc
            await asyncio.sleep(0.5)
        return inc


class InProc:
    def __init__(self):
        from rca import server
        self.server = server
        for name in ("mcp", "httpx", "httpcore"):          # 서버 import 가 켜는 클라이언트 INFO 로그는 끈다
            logging.getLogger(name).setLevel(logging.WARNING)

    async def call(self, tool, **args):
        await asyncio.sleep(0)
        return getattr(self.server, tool)(**args)

    async def settle(self, incident_id):
        while self.server._tasks:
            await asyncio.gather(*list(self.server._tasks))
        return self.server.get_incident(incident_id=incident_id)

    async def settle_close(self, incident_id, wait_eval=True):
        return await self.settle(incident_id)


def step(title, res):
    print(f"\n── {title}")
    print(json.dumps(res, ensure_ascii=False, indent=2))


async def main(rca, outcome=1, approve=False):
    tag = int(time.time() * 1000)
    r1 = await rca.call("report_evidence", card=log_prediction(msg_id=f"log-{tag}"))
    step("T+1m Log 예측 카드", r1)
    inc_id = r1.get("incident_id")
    if not inc_id:
        print("!! Log 카드로 장애가 열리지 않음"); return 1

    r2 = await rca.call("report_evidence", card=metric_prediction(msg_id=f"met-{tag}"))
    step("T+2m Metric 예측 카드", r2)

    inc = await rca.settle(inc_id)
    decisions = []
    if (inc.get("pending_approval") or {}).get("kind") == "recommendation":
        step("추천만 기록 (recommend 모드, 승인 대기 없음) — get_incident.pending_approval", inc["pending_approval"])
    while inc["status"] == "awaiting_approval" and inc["pending_approval"]:
        p = inc["pending_approval"]
        step("T+3m 승인 대기 — get_incident.pending_approval", p)
        decision = "approve" if approve else "reject"
        res = await rca.call("approve_action", incident_id=inc_id, action_id=p["action_id"], decision=decision,
                             approver="run_scenario", note="--approve" if approve else "--approve 없음 → 다음 후보")
        step(f"T+3m approve_action {p['action_id']} {decision}", res)
        decisions.append(f"{p['action_id']} {decision}")
        if not res.get("accepted"):
            print("!! approve_action 거절"); return 1
        inc = await rca.settle(inc_id)
    step("파이프라인 끝 — get_incident", {k: inc[k] for k in ("status", "level", "cause", "confidence", "cause_reason",
                                                            "silent_agents", "note")})
    print("\n   조치 후보(action_plan):")
    for a in inc["action_plan"]:
        print(f"     {a['action_id']:<4} " + (f"제외 — {a['reason']}" if a.get("excluded") else f"score {a['score']}"))
    print("   게이트 판정(gate_decisions):")
    for d in inc["gate_decisions"]:
        who = f"  (승인: {d['approved_by']} @ {d['approved_at']})" if d.get("approved_by") else ""
        print(f"     {d['action_id']:<4} {d['result']:<17} @{d['gate']} {d['gate_name']:<8} {d['reason']}{who}")
        for c in d["checks"]:
            print(f"          {c['gate']} {c['name']:<8} {c['result']:<17} {c['reason']}")
    print("   actions:")
    for a in inc["actions"]:
        print(f"     {a['action_id']} {a['name']} t0={a['t0']} started_at={a.get('started_at')} dry_run.ok={a['dry_run']['ok']} "
              f"parameters={a['parameters']} verification={a['verification']}\n       {a['dry_run']['command']}")
        print(f"       executed={a.get('executed')}\n       rollout={a.get('rollout')}\n       rollback_command={a.get('rollback_command')}")

    expected = EXPECTED_STATUS[outcome]
    executed = bool(inc["actions"]) and executed_ok(inc["actions"][0])
    if inc["actions"]:
        a = inc["actions"][0]
        if not executed:                                         # dry-run 까지 → 검증 결과는 참고, 열린 escalated (타이머가 닫는다)
            expected = NOT_EXECUTED_STATUS
        elif outcome == -1 and a.get("rollback_command"):
            expected = "rolled_back"
        ver = metric_prediction(msg_id=f"met-ver-{tag}", type="verification", incident_id=inc_id,
                                probability=None, horizon_min=None, burn_rate=None, evidence=[],
                                context={"action_id": a["action_id"], "t0": a["t0"], "outcome": outcome, "decided_at_s": 95,
                                         "confidence": 0.9, "method": "checkpoints", "revised": False,
                                         "before": {"p99_ms": 820}, "after": {"p99_ms": 210}, "side_effect": False})
        step(f"T+5m Metric 검증 카드 (outcome {outcome:+d})", await rca.call("report_verification", card=ver))
        inc = await rca.settle_close(inc_id, wait_eval=executed)
        step("검증 뒤 — get_incident" + (" (닫힘)" if executed else " (dry-run — 열린 escalated, 타이머가 닫는다)"),
             {k: inc[k] for k in ("status", "note", "outcome", "closed_at", "evaluation")})
        if inc["actions"][0].get("rolled_back") is not None:
            print(f"   rolled_back={inc['actions'][0]['rolled_back']}")
        if inc["actions"][0].get("reward") is not None:
            print(f"   reward={inc['actions'][0]['reward']}   (SPEC 9절, max_level {inc['max_level']} opened_by {inc['opened_by']})")

    ok_cause = inc["cause"] == "memory_leak"
    ok_action = bool(inc["actions"]) and inc["actions"][0]["action_id"] in ("A3", "A11")
    if executed:
        ok_status = inc["status"] == expected and inc["closed_at"] is not None
        ok_eval = isinstance(inc["evaluation"], dict) and inc["evaluation"].get("accepted") is True
    else:                                                        # dry-run: 열린 escalated, store_evaluation 없음
        ok_status = inc["status"] == expected and inc["closed_at"] is None
        ok_eval = inc["evaluation"] is None
    print(f"\n== 요약 {inc_id} · {inc['service']} · level {inc['level']}")
    print(f"   cause   = {inc['cause']} ({inc['confidence']})  {'OK' if ok_cause else 'FAIL'}")
    print(f"   actions = {[a['action_id'] for a in inc['actions']]}  {'OK' if ok_action else 'FAIL'}")
    print(f"   status  = {inc['status']} (기대 {expected})  {'OK' if ok_status else 'FAIL'}" + (f"  note: {inc['note']}" if inc["note"] else ""))
    if inc["actions"]:
        ex = inc["actions"][0].get("executed")
        if os.environ.get("RCA_EXECUTE") != "1":
            how = "dry-run 까지 (RCA_EXECUTE 없음)"
        elif ex is None:
            how = "RCA_EXECUTE=1 — 적용 안 됨(dry-run 확인 못 함)"
        elif ex.get("ok") is None:
            how = f"RCA_EXECUTE=1 — 적용 안 됨({ex.get('reason') or ex.get('output')})"      # 가정값 있음 등
        else:
            how = f"RCA_EXECUTE=1 — 적용됨 ok={ex['ok']}"
        if not executed:
            how += " → 검증 결과는 참고만, 열린 escalated(닫기 타이머·닫기 전 확인), 점수표 갱신 없음, store_evaluation 안 보냄"
        print(f"   execute = {how}")
    print(f"   gate    = " + ", ".join(f"{d['action_id']}→{d['result']}" for d in inc["gate_decisions"]))
    p = inc.get("pending_approval") or {}
    if decisions:
        approval = " → ".join(decisions)
    elif p.get("kind") == "recommendation":
        approval = f"승인 대기 없음 — {p['action_id']} 추천만 (recommend 모드)"
    else:
        approval = "승인 대기 없음"
    print(f"   approval= {approval}")
    print(f"   store_evaluation = {inc['evaluation']}  " + ("OK" if ok_eval else "FAIL (확인 불가)" if executed else "FAIL (dry-run 인데 보냄)"))
    return 0 if ok_cause and ok_action and ok_status and ok_eval else 1


if __name__ == "__main__":
    argv = sys.argv[1:]
    outcome = 1
    if "--outcome" in argv:
        i = argv.index("--outcome")
        outcome = int(argv[i + 1])
        del argv[i:i + 2]
    if outcome not in EXPECTED_STATUS:
        sys.exit(f"--outcome 은 1, 0, -1 중 하나 (받음: {outcome})")
    args = [a for a in argv if not a.startswith("--")]
    if "--approve" in argv:
        os.environ["RCA_APPROVAL_MODE"] = "wait"          # 옵션이 모드를 켠다 (--inproc 에서 효과. HTTP 는 서버 환경변수)
        if "--inproc" not in argv:
            print("!! --approve 는 서버 쪽 RCA_APPROVAL_MODE=wait 가 있어야 A11 에서 멈춘다 (recommend 면 A3 바로 실행)")
    rca = InProc() if "--inproc" in argv else Http(args[0] if args else "http://localhost:8105/mcp")
    sys.exit(asyncio.run(main(rca, outcome, approve="--approve" in argv)))
