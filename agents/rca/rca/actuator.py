"""액추에이터. 이번 주는 dry-run만.

    actuator.dry_run(candidate, {"name": "ts-order-service", "value": "1Gi", "current": 2})
    → {"ok": True | False | None, "command": "kubectl ... --dry-run=server", "output": "...", "reason": "..."}
      ok None = kubectl 이 없거나 클러스터가 없어 확인 못 함 (게이트 3은 경고로 통과)
      output = kubectl stdout+stderr 원문 전체 (디버그용)
      reason = 게이트 판정에 올라가는 한 줄 — stderr 의 마지막 비어 있지 않은 줄, REASON_MAX 자까지.
               kubectl 이 앞에 찍는 memcache.go 같은 경고 줄은 들어가지 않는다.

카탈로그 execute 템플릿의 <name>, <value>, <current+2> 같은 자리를 target 으로 채워 `--dry-run=server` 로 돌린다.
execute() 는 환경변수 RCA_EXECUTE=1 이 아니면 무조건 거부한다 (기본). 파이프라인은 부르지 않는다.
"""
import os
import re
import shlex
import shutil
import subprocess

from rca.planner import ActionCandidate

KUBECTL = "kubectl"
TIMEOUT_S = 15
REASON_MAX = 200
# kubectl 은 있는데 클러스터에 못 붙을 때 stderr 에 나오는 말 — 이 경우도 "확인 못 함"(None)
NO_CLUSTER_HINTS = ("unable to connect to the server", "connection to the server", "connection refused",
                    "no configuration has been provided", "dial tcp", "no such host")


def fill(template: str, target: dict) -> str:
    """<name> → target["name"], <current+2> → target["current"] + 2. 없는 자리는 KeyError(자리 이름)."""
    def repl(m: re.Match) -> str:
        expr = m.group(1)
        if plus := re.fullmatch(r"(\w+)\+(\d+)", expr):
            return str(int(target[plus.group(1)]) + int(plus.group(2)))
        return str(target[expr])
    return re.sub(r"<([^<>]+)>", repl, template)


def short_reason(output: str, prefix: str = "") -> str:
    """output 의 마지막 비어 있지 않은 줄을 prefix 뒤에 붙여 REASON_MAX 자까지. 넘치면 끝을 '…' 로."""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    reason = prefix + (lines[-1] if lines else "")
    return reason if len(reason) <= REASON_MAX else reason[:REASON_MAX - 1] + "…"


def _result(ok, command: str, output: str, reason: str | None = None) -> dict:
    return {"ok": ok, "command": command, "output": output,
            "reason": reason if reason is not None else short_reason(output)}


def _run(command: str) -> dict:
    try:
        p = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        return _result(None, command, f"kubectl 실행 실패: {type(e).__name__}: {e}")
    out = (p.stdout + p.stderr).strip()
    if p.returncode == 0:
        return _result(True, command, out)
    if any(h in out.lower() for h in NO_CLUSTER_HINTS):
        return _result(None, command, f"클러스터 없음: {out}", short_reason(out, "클러스터 없음: "))
    return _result(False, command, out)


def dry_run(candidate: ActionCandidate, target: dict) -> dict:
    template = candidate.execute
    if not template:
        return _result(False, "", f"{candidate.action_id}: 카탈로그에 execute 없음")
    try:
        command = f"{fill(template, target)} --dry-run=server"
    except KeyError as e:
        return _result(False, template, f"채울 수 없는 자리 <{e.args[0]}>")
    if shutil.which(KUBECTL) is None:
        return _result(None, command, "kubectl 없음")
    return _run(command)


def execute(candidate: ActionCandidate, target: dict) -> dict:
    """실제 적용. RCA_EXECUTE=1 이 아니면 거부하고 로그만. 이번 주엔 부르는 코드가 없다."""
    try:
        command = fill(candidate.execute or "", target)
    except KeyError as e:
        return _result(False, candidate.execute, f"채울 수 없는 자리 <{e.args[0]}>") | {"executed": False}
    if os.environ.get("RCA_EXECUTE") != "1":
        print(f"[rca] execute 거부 (RCA_EXECUTE=1 아님): {command}", flush=True)
        return _result(False, command, "RCA_EXECUTE=1 아님 — 실제 실행 거부") | {"executed": False}
    if shutil.which(KUBECTL) is None:
        return _result(None, command, "kubectl 없음") | {"executed": False}
    return _run(command) | {"executed": True}
