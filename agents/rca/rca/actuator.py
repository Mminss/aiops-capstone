"""액추에이터. dry-run · 실제 적용(execute) · 롤백(rollback). kubectl 은 subprocess 로 돈다.

    actuator.dry_run(candidate, {"name": "ts-order-service", "value": "3072Mi", "current": 2})
    → {"ok": True | False | None, "command": "kubectl ... --dry-run=server -n default", "output": "...", "reason": "..."}
      ok None = kubectl 이 없거나 클러스터가 없어 확인 못 함 (게이트 3은 경고로 통과)
      output = kubectl stdout+stderr 원문 전체 (디버그용)
      reason = 게이트 판정에 올라가는 한 줄 — stderr 의 마지막 비어 있지 않은 줄, REASON_MAX 자까지.
               kubectl 이 앞에 찍는 memcache.go 같은 경고 줄은 들어가지 않는다.

네임스페이스: 모든 kubectl 명령 끝에 `-n <RCA_NAMESPACE>` (환경변수, 기본 default. .env.example) 를 붙인다.
클러스터 고정 (12/01, #59): 환경변수 RCA_KUBE_CONTEXT 가 있으면 모든 kubectl 명령(스냅샷·dry-run·execute·rollback·rollout status)에
    `--context <값>` 을 붙인다 — KUBECONFIG 가 빠지면 kubectl 기본 컨텍스트(다른 사람 클러스터일 수 있음)로 명령이 나가던 문제.
    RCA_EXECUTE=1 인데 RCA_KUBE_CONTEXT 가 없으면 실제 적용·롤백은 거부한다 ({ok: None, reason: NO_CONTEXT_REASON}, 로그 한 줄). dry-run 까지는 그대로.
    settings_line() = 서버 시작 로그 한 줄 (namespace · context · RCA_EXECUTE).
롤아웃 대기 (12/01, #62): rollout_status(name, timeout_s) = `kubectl rollout status deployment/<name> --timeout=<초>s` —
    파드가 바뀌는 조치(카탈로그 rollout_wait) 를 실제 적용한 뒤 파이프라인이 이것으로 완료를 기다린 다음 검증을 시작한다.
    → {"ok": True(끝남) | False(시간 안에 안 끝남·실패) | None(kubectl·클러스터 없음), "command", "output", "reason", "waited_s"}

dry-run 명령: 카탈로그 actions.<id>.dry_run 이 있으면 그 템플릿(--dry-run=server 포함), 없으면 execute 템플릿 + --dry-run=server.
    rollout restart(A7)·rollout pause(A12) 는 kubectl 에 --dry-run 플래그가 없어 같은 효과의 `kubectl patch ... --dry-run=server` 를 dry_run 에 둔다.
    자리: <name>, <value>, <current+2> 는 target 에서, <now> 는 dry_run 을 부른 시각(ISO) 으로 채운다.
    명령 문자열은 shlex 로 쪼개 subprocess.run 에 리스트로 넘긴다 — Windows 에서도 -p '{"spec":…}' 의 JSON 인용부호가 깨지지 않는다.
target 에 current_memory 가 있으면(A3) 새 값 <value> 가 그보다 크지 않을 때 ok False — "한도 상향 아님" (게이트 3 block).

execute(candidate, target) 는 환경변수 RCA_EXECUTE=1 이 아니면 무조건 거부한다 (기본). 파이프라인이 게이트 auto + dry-run ok True 일 때만 부른다.
rollback(command) 은 파이프라인이 실행 때 채워 둔 카탈로그 rollback_cmd 를 돌린다 (검증 outcome −1). 같은 RCA_EXECUTE 규칙.

Deployment 현재 값 — 파이프라인 한 바퀴에 `kubectl get deployment/<name> -o json` 한 번:
    snap = actuator.deployment_snapshot("ts-order-service")  # {"replicas": 2, "cpu_limit_cores": 2.0, "memory_limit": "2Gi"}
                                                             # kubectl·클러스터 없음·JSON 아님 → None. 값이 없거나 못 읽는 칸은 None
    actuator.current_replicas(snap)                          # .spec.replicas → int        게이트 2 replicas · A1 <current> (롤백 값)
    actuator.current_cpu_limit_cores(snap)                   # 첫 컨테이너 limits.cpu → 코어 ("2" → 2.0, "500m" → 0.5)   게이트 2
    actuator.current_memory_limit(snap)                      # 첫 컨테이너 limits.memory 원문 ("2Gi")   A3
    세 함수는 snapshot 을 읽기만 하는 얇은 함수 — snapshot 이 None 이면 None (가정값 경로).
메모리 한도(A3):
    actuator.memory_target("2Gi", {"increase_factor": 1.5, "default_value": "1Gi", "max_value": "4Gi"})
    → {"value": "3072Mi", "current_memory": "2Gi", "assumed": []}        # 새 값 = min(현재×factor, max), Mi 정수
    actuator.memory_target(None, params) → {"value": "1Gi", "current_memory": None, "assumed": ["memory_limit"]}
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from datetime import datetime, timezone

from rca.incidents import iso
from rca.logline import say
from rca.planner import ActionCandidate

KUBECTL = "kubectl"
TIMEOUT_S = 15
REASON_MAX = 200
DEFAULT_NAMESPACE = "default"
KUBE_CONTEXT_ENV = "RCA_KUBE_CONTEXT"                    # (12/01, #59) 있으면 모든 kubectl 명령에 --context <값>
EXECUTE_ENV = "RCA_EXECUTE"
NO_CONTEXT_REASON = f"{KUBE_CONTEXT_ENV} 없음 — 실제 실행 거부"   # RCA_EXECUTE=1 인데 컨텍스트가 없을 때 execute·rollback 의 reason
ROLLOUT_TIMEOUT_HINT = "timed out waiting for the condition"       # kubectl rollout status --timeout 초과 때 stderr
DRY_RUN_FLAG = "--dry-run=server"
# kubectl 은 있는데 클러스터에 못 붙을 때 stderr 에 나오는 말 — 이 경우도 "확인 못 함"(None)
NO_CLUSTER_HINTS = ("unable to connect to the server", "connection to the server", "connection refused",
                    "no configuration has been provided", "dial tcp", "no such host")
SNAPSHOT_KEYS = ("replicas", "cpu_limit_cores", "memory_limit")
MI = 1024 ** 2
MEM_UNITS = {"": 1, "Ki": 1024, "Mi": MI, "Gi": 1024 ** 3, "Ti": 1024 ** 4,      # k8s quantity 접미사
             "k": 1000, "M": 1000 ** 2, "G": 1000 ** 3, "T": 1000 ** 4}


def namespace() -> str:
    """kubectl 에 붙일 네임스페이스. 환경변수 RCA_NAMESPACE, 없으면 default."""
    return os.environ.get("RCA_NAMESPACE") or DEFAULT_NAMESPACE


def kube_context() -> str | None:
    """kubectl 에 붙일 컨텍스트 (환경변수 RCA_KUBE_CONTEXT). 없거나 비어 있으면 None — 붙이지 않는다 (kubectl 기본 컨텍스트)."""
    return os.environ.get(KUBE_CONTEXT_ENV) or None


def execute_enabled() -> bool:
    return os.environ.get(EXECUTE_ENV) == "1"


def settings_line() -> str:
    """서버 시작 로그 한 줄: 어느 네임스페이스·컨텍스트로 kubectl 이 나가고 실제 적용이 켜졌는지."""
    ctx = kube_context()
    line = f"kubectl: namespace={namespace()} context={ctx or '없음'} RCA_EXECUTE={os.environ.get(EXECUTE_ENV) or '없음'}"
    if execute_enabled() and ctx is None:
        line += f" — 실제 적용·롤백은 거부됨 ({NO_CONTEXT_REASON}), dry-run 까지만"
    return line


# ---- 메모리 한도 (A3) ----
def parse_mem_mi(value) -> int:
    """k8s 메모리 양 → Mi 정수(내림). "2Gi" → 2048, "512Mi" → 512, "1G" → 953, 숫자만이면 바이트. 못 읽으면 ValueError."""
    text = str(value).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([A-Za-z]*)", text)
    if not m or m.group(2) not in MEM_UNITS:
        raise ValueError(f"메모리 양을 읽을 수 없음: '{value}'")
    return int(float(m.group(1)) * MEM_UNITS[m.group(2)] // MI)


def fmt_mi(mi: int) -> str:
    return f"{int(mi)}Mi"


def parse_cpu_cores(value) -> float:
    """k8s CPU 양 → 코어 수. "2" → 2.0, "500m" → 0.5, "1.5" → 1.5. 못 읽으면 ValueError."""
    text = str(value).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(m?)", text)
    if not m:
        raise ValueError(f"CPU 양을 읽을 수 없음: '{value}'")
    return float(m.group(1)) / (1000 if m.group(2) else 1)


def deployment_snapshot(name: str) -> dict | None:
    """`kubectl get deployment/<name> -o json` 한 번 → {"replicas", "cpu_limit_cores", "memory_limit"}.
    kubectl·클러스터가 없거나 JSON 이 아니면 None (호출 쪽은 가정값 경로). 칸 하나가 없거나 못 읽으면 그 칸만 None."""
    if shutil.which(KUBECTL) is None:
        return None
    r = _run(f"{KUBECTL} get deployment/{name} -o json")
    if not r["ok"]:
        say(f"{name} Deployment 확인 불가 ({r['reason']})")
        return None
    try:
        obj = json.loads(r["stdout"])
    except ValueError:
        say(f"{name} Deployment 응답이 JSON 이 아님: {short_reason(r['stdout'])}")
        return None
    spec = obj.get("spec") or {}
    containers = ((spec.get("template") or {}).get("spec") or {}).get("containers") or [{}]
    limits = ((containers[0] or {}).get("resources") or {}).get("limits") or {}

    replicas = spec.get("replicas")
    if isinstance(replicas, bool) or not isinstance(replicas, int):
        if replicas is not None:
            say(f"{name} replicas 값을 읽을 수 없음: {replicas!r}")
        replicas = None
    cpu = limits.get("cpu")
    if cpu is not None:
        try:
            cpu = parse_cpu_cores(cpu)
        except ValueError as e:
            say(f"{name} {e}")
            cpu = None
    memory = limits.get("memory")
    memory = str(memory).strip() or None if memory is not None else None
    snap = {"replicas": replicas, "cpu_limit_cores": cpu, "memory_limit": memory}
    say(f"{name} deployment: replicas={replicas} cpu_limit={cpu} memory_limit={memory}")
    return snap


def current_replicas(snapshot: dict | None) -> int | None:
    """snapshot 의 .spec.replicas. snapshot 이 None 이면 None."""
    return (snapshot or {}).get("replicas")


def current_cpu_limit_cores(snapshot: dict | None) -> float | None:
    """snapshot 의 첫 컨테이너 limits.cpu (코어). snapshot 이 None 이면 None."""
    return (snapshot or {}).get("cpu_limit_cores")


def current_memory_limit(snapshot: dict | None) -> str | None:
    """snapshot 의 첫 컨테이너 limits.memory 원문 ("2Gi"). snapshot 이 None 이면 None."""
    return (snapshot or {}).get("memory_limit")


def memory_target(current: str | None, params: dict) -> dict:
    """A3 새 한도. 현재 값을 알면 min(현재 × increase_factor, max_value) 를 Mi 정수로, 모르면 default_value 를 쓰고
    assumed 에 "memory_limit" 을 남긴다. params 는 policy.yaml action_params.A3."""
    if current is None:
        return {"value": str(params["default_value"]), "current_memory": None, "assumed": ["memory_limit"]}
    raised = parse_mem_mi(current) * float(params["increase_factor"])
    value = fmt_mi(min(raised, parse_mem_mi(params["max_value"])))
    return {"value": value, "current_memory": current, "assumed": []}


def _not_a_raise(target: dict) -> str | None:
    """target 에 current_memory 가 있는데 새 값이 그 이하이면 이유 한 줄. 아니면 None."""
    current = target.get("current_memory")
    if current is None or target.get("value") is None:
        return None
    cur, new = parse_mem_mi(current), parse_mem_mi(target["value"])
    return f"한도 상향 아님(현재 {current} ≥ 새 값 {target['value']})" if new <= cur else None


def fill(template: str, target: dict) -> str:
    """<name> → target["name"], <current+2> → target["current"] + 2. 없는 자리·값이 None 인 자리는 KeyError(자리 이름).
    (None 을 "None" 으로 채우면 `--limits=memory=None` 같은 명령이 되므로 — 롤백 명령은 이 경우 만들지 않는다)"""
    def value(key: str):
        v = target.get(key)
        if v is None:
            raise KeyError(key)
        return v

    def repl(m: re.Match) -> str:
        expr = m.group(1)
        if plus := re.fullmatch(r"(\w+)\+(\d+)", expr):
            return str(int(value(plus.group(1))) + int(plus.group(2)))
        return str(value(expr))
    return re.sub(r"<([^<>]+)>", repl, template)


def short_reason(output: str, prefix: str = "") -> str:
    """output 의 마지막 비어 있지 않은 줄을 prefix 뒤에 붙여 REASON_MAX 자까지. 넘치면 끝을 '…' 로."""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    reason = prefix + (lines[-1] if lines else "")
    return reason if len(reason) <= REASON_MAX else reason[:REASON_MAX - 1] + "…"


def _result(ok, command: str, output: str, reason: str | None = None, stdout: str = "") -> dict:
    return {"ok": ok, "command": command, "output": output, "stdout": stdout,
            "reason": reason if reason is not None else short_reason(output)}


def _suffix() -> list[str]:
    """모든 kubectl 명령 끝에 붙는 인자: ["-n", 네임스페이스] + (RCA_KUBE_CONTEXT 가 있으면 ["--context", 값])."""
    out = ["-n", namespace()]
    if ctx := kube_context():
        out += ["--context", ctx]
    return out


def argv(command: str) -> list[str]:
    """명령 문자열 → subprocess 인자 리스트 + _suffix(). 작은따옴표로 감싼 JSON 은 한 인자로 남는다."""
    return shlex.split(command) + _suffix()


def _run(command: str, timeout_s: float = TIMEOUT_S) -> dict:
    args = argv(command)
    full = " ".join([command] + _suffix())
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired) as e:
        return _result(None, full, f"kubectl 실행 실패: {type(e).__name__}: {e}")
    out = (p.stdout + p.stderr).strip()
    if p.returncode == 0:
        return _result(True, full, out, stdout=p.stdout)
    if any(h in out.lower() for h in NO_CLUSTER_HINTS):
        return _result(None, full, f"클러스터 없음: {out}", short_reason(out, "클러스터 없음: "), stdout=p.stdout)
    return _result(False, full, out, stdout=p.stdout)


def dry_run_command(candidate: ActionCandidate, target: dict, now: datetime | None = None) -> str:
    """게이트 3에 돌릴 명령. 카탈로그 dry_run 템플릿이 있으면 그것(없으면 execute + --dry-run=server). KeyError = 못 채운 자리."""
    at = iso(now or datetime.now(timezone.utc))
    if candidate.dry_run_template:
        command = fill(candidate.dry_run_template, {**target, "now": at})
        return command if DRY_RUN_FLAG in command else f"{command} {DRY_RUN_FLAG}"
    return f"{fill(candidate.execute, {**target, 'now': at})} {DRY_RUN_FLAG}"


def dry_run(candidate: ActionCandidate, target: dict) -> dict:
    if not candidate.execute and not candidate.dry_run_template:
        return _result(False, "", f"{candidate.action_id}: 카탈로그에 execute 없음")
    try:
        command = dry_run_command(candidate, target)
    except KeyError as e:
        return _result(False, candidate.dry_run_template or candidate.execute, f"채울 수 없는 자리 <{e.args[0]}>")
    if why := _not_a_raise(target):
        return _result(False, command, why)
    note = f" (가정값: {', '.join(target['assumed'])})" if target.get("assumed") else ""
    if shutil.which(KUBECTL) is None:
        return _result(None, command, "kubectl 없음" + note)
    r = _run(command)
    return r | {"reason": r["reason"] + note} if note else r


def _apply(command: str, what: str) -> dict:
    """실제 적용 공통. RCA_EXECUTE=1 이 아니면 거부하고 로그만. (12/01, #59) RCA_KUBE_CONTEXT 가 없어도 거부 — 어느 클러스터인지 못 박지 않은 채
    실제 명령을 내보내지 않는다 ({ok: None, reason: NO_CONTEXT_REASON})."""
    if not execute_enabled():
        say(f"{what} 거부 (RCA_EXECUTE=1 아님): {command}")
        return _result(False, command, "RCA_EXECUTE=1 아님 — 실제 실행 거부") | {"executed": False}
    if kube_context() is None:
        say(f"{what} 거부 ({NO_CONTEXT_REASON}): {command}")
        return _result(None, command, NO_CONTEXT_REASON) | {"executed": False}
    if shutil.which(KUBECTL) is None:
        return _result(None, command, "kubectl 없음") | {"executed": False}
    return _run(command) | {"executed": True}


def execute(candidate: ActionCandidate, target: dict) -> dict:
    """실제 적용 (카탈로그 execute 템플릿). RCA_EXECUTE=1 이 아니면 거부하고 로그만."""
    try:
        command = fill(candidate.execute or "", target)
    except KeyError as e:
        return _result(False, candidate.execute, f"채울 수 없는 자리 <{e.args[0]}>") | {"executed": False}
    return _apply(command, "execute")


def rollback_command(candidate: ActionCandidate, target: dict) -> str | None:
    """카탈로그 rollback_cmd 를 실행 때의 target 으로 채운 것. 없거나(A11 등) 자리를 못 채우면(값이 None 포함) None.
    A3 에서 현재 한도를 못 읽었으면(current_memory None) 롤백 명령도 없다 — 되돌릴 값을 모르므로."""
    if not candidate.rollback_cmd:
        return None
    try:
        return fill(candidate.rollback_cmd, target)
    except KeyError:
        return None


def rollback(command: str) -> dict:
    """롤백 실행 (파이프라인이 실행 때 채워 둔 rollback_command). RCA_EXECUTE=1 이 아니면 거부."""
    return _apply(command, "rollback")


def rollout_status(name: str, timeout_s: float) -> dict:
    """(12/01, #62) `kubectl rollout status deployment/<name> --timeout=<초>s` 로 롤아웃이 끝날 때까지 기다린다 (파드가 바뀌는 조치 뒤, 검증 전).
    ok True = 끝남 · False = 시간 안에 안 끝남(kubectl stderr "timed out waiting for the condition")·실패 · None = kubectl·클러스터 없음.
    waited_s = 실제로 기다린 초. subprocess 자체 제한은 timeout_s + TIMEOUT_S — kubectl 의 --timeout 이 먼저 걸린다."""
    command = f"{KUBECTL} rollout status deployment/{name} --timeout={int(timeout_s)}s"
    started = time.monotonic()
    if shutil.which(KUBECTL) is None:
        r = _result(None, command, "kubectl 없음")
    else:
        r = _run(command, timeout_s=float(timeout_s) + TIMEOUT_S)
    return r | {"waited_s": round(time.monotonic() - started, 1)}
