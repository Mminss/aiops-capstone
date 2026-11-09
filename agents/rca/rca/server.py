"""RCA MCP 서버 :8105 /mcp. 도구 3개: report_evidence, report_verification, get_incident.
별칭 2개: submit_card(= report_evidence), submit_verification(= report_verification).

실행: python -m rca.server
"""
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP

from common.envelope import Envelope, new_res_id, parse_card, reject
from rca.incidents import KEEP_SECONDS, IncidentStore
from rca.level import LevelJudge

EVIDENCE_TYPES = {"detection", "prediction", "evidence"}

mcp = FastMCP("rca", host="0.0.0.0", port=8105)
store = IncidentStore()
judges: dict[str, LevelJudge] = {}      # 서비스마다 하나 (히스테리시스 때문)


def reset():
    """테스트용: 메모리 상태 비우기."""
    global store
    store = IncidentStore()
    judges.clear()


def _judge(env: Envelope) -> int:
    current = {"burn_rate": env.burn_rate.worst() if env.burn_rate else {}, "no_response": False}
    forecasts = []
    if env.probability is not None and env.horizon_min is not None:
        forecasts.append({"source": env.source, "horizon_min": env.horizon_min,
                          "probability": env.probability})
    judge = judges.setdefault(env.service, LevelJudge())
    return judge.judge(current=current, forecasts=forecasts).level


def _duplicate(env: Envelope) -> dict | None:
    prev = store.seen_msg.get(env.msg_id)
    return {**prev, "duplicate": True} if prev else None


def _wrong_type(env: Envelope, allowed: set[str]) -> dict:
    return reject("invalid_envelope", "type",
                  f"type must be one of {sorted(allowed)}, got '{env.type}'", env.msg_id)


def _log(card: dict, res: dict) -> dict:
    """받은 카드와 결과를 stdout에 한 줄로. 통합 때 메시지가 도착했는지 눈으로 보기 위해."""
    c = card if isinstance(card, dict) else {}
    head = f"[card] source={c.get('source')} msg_id={c.get('msg_id')} type={c.get('type')}"
    if res.get("duplicate"):
        tail = "duplicate"
    elif res.get("accepted"):
        tail = "accepted"
        if "level" in res:
            tail += f" level={res['level']} {res['incident_id']} attached={str(res['attached']).lower()}"
        elif c.get("incident_id"):
            tail += f" {c['incident_id']}"
    else:
        e = res.get("error") or {}
        tail = f"REJECTED code={e.get('code')} field={e.get('field')}"
    print(f"{head} → {tail}", flush=True)
    return res


@mcp.tool()
def report_evidence(card: dict) -> dict:
    """Metric·Log·Trace가 탐지·예측·증거 카드를 보낸다 (type ∈ detection, prediction, evidence)."""
    return _log(card, _report_evidence(card))


def _report_evidence(card: dict) -> dict:
    env, err = parse_card(card)
    if err:
        return err
    if env.type not in EVIDENCE_TYPES:
        return _wrong_type(env, EVIDENCE_TYPES)
    if dup := _duplicate(env):
        return dup

    now = datetime.now(timezone.utc)
    level = _judge(env)
    res = {"accepted": True, "msg_id": new_res_id(now), "reply_to": env.msg_id}
    hit = store.attach_or_open(env, level, now)
    if hit is None:
        res |= {"incident_id": None, "service": env.service, "level": 0, "attached": False,
                "note": f"kept_as_supporting_evidence_{KEEP_SECONDS}s"}
    else:
        inc, attached = hit
        res |= {"incident_id": inc.incident_id, "service": env.service, "level": inc.level,
                "attached": attached}
    store.seen_msg[env.msg_id] = res
    return res


@mcp.tool()
def report_verification(card: dict) -> dict:
    """Metric이 조치 검증 결과를 보낸다 (type = verification). 지금은 장애에 기록만."""
    return _log(card, _report_verification(card))


def _report_verification(card: dict) -> dict:
    env, err = parse_card(card)
    if err:
        return err
    if env.type != "verification":
        return _wrong_type(env, {"verification"})
    if dup := _duplicate(env):
        return dup
    inc = store.incidents.get(env.incident_id) if env.incident_id else None
    if inc is None:
        return reject("unknown_incident", "incident_id",
                      f"no incident '{env.incident_id}'", env.msg_id)

    inc.verifications.append(env)
    res = {"accepted": True, "msg_id": new_res_id(), "reply_to": env.msg_id}
    store.seen_msg[env.msg_id] = res
    return res


# Metric·Log 명세 v1이 쓰는 이름. 동작은 같다.
@mcp.tool()
def submit_card(card: dict) -> dict:
    """별칭: report_evidence와 같다."""
    return report_evidence(card)


@mcp.tool()
def submit_verification(card: dict) -> dict:
    """별칭: report_verification과 같다."""
    return report_verification(card)


@mcp.tool()
def get_incident(incident_id: str | None = None, service: str | None = None) -> dict:
    """장애 상태 조회. incident_id가 있으면 그것으로, 없으면 service의 열린(없으면 가장 최근) 장애."""
    if not incident_id and not service:
        return reject("invalid_envelope", None, "incident_id or service is required", None)
    if incident_id:
        inc = store.incidents.get(incident_id)
    else:
        same = [i for i in store.incidents.values() if i.service == service]
        inc = store.open_for(service) or (same[-1] if same else None)
    if inc is None:
        return {"found": False, "incident_id": incident_id, "service": service}
    return inc.view()


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
