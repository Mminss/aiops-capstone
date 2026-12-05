"""12/03 최종 통합 테스트(integ-1203c) 결과 폴더 → 장애 재생 대시보드 (dashboard/index.html).

    python dashboard/build.py <integ-1203c-results 폴더>

결과 폴더의 로그에서 에이전트 사이 메시지와 에이전트별 내부 기록을 뽑아 template.html 에 넣는다.
ponytail: 파일 이름·장애 번호(1203c, INC-20261203-009~011)가 고정, 다른 테스트를 그리려면 이 부분을 인자로 뺄 것.
"""
import json, re, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

R = Path(sys.argv[1])
KST = timezone(timedelta(hours=9))
CAUSE = {"memory_leak": "메모리 누수", "network_delay": "네트워크 지연", "None": "원인 불명", "resource_shortage": "자원 부족",
         "deploy_regression": "배포 회귀", "downstream_dependency": "하위 서비스 의존", "connection_pool_exhaustion": "커넥션 풀 고갈",
         "node_issue": "노드 문제", "abnormal_traffic": "비정상 트래픽", "config_error": "설정 오류"}
SVC = lambda s: s.replace("ts-", "").replace("-service", "")


def utc(s):  # 2026-12-03T14:35:24.960Z
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp() * 1000)


def kst(s):  # 2026-12-03 23:35:25,050
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=KST).timestamp() * 1000)


def inc_json(n):
    s = (R / f"rca/INC-20261203-{n}.json").read_text(encoding="utf-8")
    return json.JSONDecoder().raw_decode(s)[0]


E = []
def ev(t, f, to, k, s, d="", **kw):
    E.append(dict(t=t, f=f, to=to if isinstance(to, list) else [to] if to else [], k=k, s=s, d=d, **kw))

# 1. 장애 주입 (KST)
incs = []
day = None
for line in (R / "integ-1203c.log").read_text(encoding="utf-8").splitlines():
    m = re.match(r"=== (\S+) (ts-\S+) (\w+) (START|END)", line)
    if m:
        t = int(datetime.fromisoformat(m[1]).timestamp() * 1000)
        day = m[1][:10]
        if m[4] == "START":
            incs.append(dict(svc=m[2], kind=m[3], start=t))
        else:
            incs[-1]["end"] = t
        continue
    m = re.match(r"(\d\d:\d\d:\d\d) 장애 (\w+) 칸 1/(\d+): (.+)", line)
    if m:
        t = int(datetime.fromisoformat(f"{day}T{m[1]}+09:00").timestamp() * 1000)
        what = "메모리 누수" if m[2] == "mem" else "네트워크 지연"
        step = f"분마다 +{m[4]}" if m[2] == "mem" else f"분마다 +{m[4]}"
        ev(t, "inj", "tt", "inject", f"{SVC(incs[-1]['svc'])}에 {what} 주입 시작",
           f"{m[3]}분 동안 {step}씩 늘림 (Chaos Mesh)", svc=SVC(incs[-1]["svc"]), on=1)
    m = re.match(r"(\d\d:\d\d:\d\d) 장애 제거", line)
    if m:
        t = int(datetime.fromisoformat(f"{day}T{m[1]}+09:00").timestamp() * 1000)
        if t < incs[-1]["start"]:
            t += 86400000
        ev(t, "inj", "tt", "inject", f"{SVC(incs[-1]['svc'])} 장애 제거", "주입한 장애를 걷어냄", svc=SVC(incs[-1]["svc"]), on=0)

# 2. Metric 카드 원문 (msg_id → 내용)
mcard = {}
for line in (R / "agents/metric-run-1203c.log").read_text(encoding="utf-8").splitlines():
    m = re.search(r"rca_client: 카드 metric (\w+) \S+ msg_id=(\S+) horizon=\S+ prob=(\S+) metric=(\S+) burn=(.*?) →", line)
    if m:
        burn = eval(m[5])  # 로그에 찍힌 dict 표기 (자체 로그)
        if m[1] == "prediction":
            name = "메모리" if m[4] == "mem_mib" else "p99 지연"
            mcard[m[2]] = (f"예측 카드 · {name} 15분 안 초과 확률 {float(m[3]):.0%}",
                           "PatchTST 가 다음 15분 메모리를 예측" if m[4] == "mem_mib" else f"PatchTST 예측, 지연 소진율 1h {burn['latency']['1h']:.1f}배")
        else:
            mcard[m[2]] = (f"탐지 카드 · 지연 소진율 1h {burn['latency']['1h']:.1f}배",
                           f"SLO 경계 14.4배를 넘음 (6h {burn['latency']['6h']:.1f}배)")

# 3. Trace 카드 (msg_id → 구간)
TL = [json.loads(l) for l in (R / "trace/events.jsonl").read_text(encoding="utf-8").splitlines()]
edges = [d for d in TL if d["event"] == "edge_assessed"]
tcard = {}
for d in TL:
    if d["event"] == "card_created":
        e = next((x for x in edges if x["service"] == d["service"] and x["window_to"] == d["window_to"]
                  and x["status"] != "within_baseline"), None)
        if e:
            tcard[d["msg_id"]] = (f"구간 지연 카드 · {SVC(e['caller'])}→{SVC(e['service'])} p95 {e['p95_ms']:.0f}ms",
                                  f"10초 구간, 표본 {e['sample_count']}개, 기준선 대비 지연")
        else:
            tcard[d["msg_id"]] = (f"구간 지연 카드 · {SVC(d['service'])}", "기준선 대비 지연")

# 4. RCA 로그 (UTC)
J = {n: inc_json(n) for n in ("009", "010", "011")}
first = incs[0]["start"]
for line in (R / "rca/rca.log").read_text(encoding="utf-8").splitlines():
    ts = line.split(" ", 1)[0]
    if not ts.endswith("Z") or utc(ts) < first:
        continue
    t, body = utc(ts), line.split("[rca] ", 1)[1]
    m = re.match(r"(?:\(보관\) |INC-20261203-(\d+) )카드 수신 (\w+) (\w+) \S+ msg_id=(\S+) level=(\d) status=(\w+) (\w+)", body)
    if m:
        n, src, kind, mid, lvl, st, how = m.groups()
        s, d = (mcard if src == "metric" else tcard).get(mid, (f"{src} 카드", ""))
        fate = {"new": f"새 장애 INC-{n} 열림 (L{lvl})", "attached": f"열린 장애 INC-{n}에 붙음"}[how] if n else "열린 장애 없음 → 보관만"
        ev(t, src, "rca", "card", s, f"{d}. RCA: {fate}", stage="감지" if (n and how == "new") else None)
        continue
    m = re.match(r"INC-20261203-(\d+) (.*)", body)
    if not m:
        continue
    n, b = m.groups()
    j = J.get(n, {})
    if b.startswith("진단:"):
        c = re.search(r"cause=(\S+) confidence=(\S+)", b)
        ref = j.get("refuted_causes") or []
        ex = next((r for r in ref if "반증" in r["reason"]), ref[0] if ref else None)
        d = f"다른 원인 {len(ref)}개 탈락" + (f" (예: {CAUSE.get(ex['cause'], ex['cause'])} — {ex['reason']})" if ex else "")
        ev(t, "rca", None, "think", f"원인 판단 · {CAUSE.get(c[1], c[1])} {c[2]}", d, stage="원인")
    elif b.startswith("단일 호출자 확인"):
        ev(t - 30, "rca", "trace", "req", "호출자 구간 따로 확인", b.split(": ", 1)[1].split(" (EV")[0])
    elif b.startswith("EV-13 생성"):
        ev(t, "rca", None, "think", "EV-13 만듦 · " + ("호출자 1곳, 이 구간만 느림" if "single" in b else "호출자 2곳 모두 느림 → 전파"),
           b.split(": ", 1)[1])
    elif b.startswith("gate "):
        ev(t, "rca", None, "think", "안전 게이트 5단계 통과 → 자동 실행", "단계 허용 · 영향 · dry-run · 반복 제한 · 정책 (신뢰도 0.9 ≥ 0.8, 되돌릴 수 있음)", stage="조치")
    elif b.startswith("execute "):
        ev(t, "rca", "tt", "act", "조치 A3 · order 메모리 한도 1Gi → 1536Mi", "kubectl set resources (먼저 dry-run 통과)", svc="order")
    elif b.startswith("rollout 완료"):
        ev(t, "tt", "rca", "resp", "롤아웃 완료 (" + re.search(r"\(([\d.]+초)\)", b)[1] + ")", "새 파드로 교체 끝 → 이제부터 효과 검증")
    elif b.startswith("start_verification"):
        ev(t, "rca", "metric", "req", "조치 효과 검증 요청", "실행 뒤 메모리 기울기·p99·오류율 비교", stage="검증")
    elif b.startswith("검증 카드 수신"):
        a = (j.get("actions") or [{}])[0].get("verification") or {}
        ev(t, "metric", "rca", "card", "검증 카드 · +1 (나아짐)", "메모리 증가가 멈추고 OOM 없이 회복")
    elif b.startswith("resolved"):
        ev(t, "rca", None, "done", f"INC-{n} 해결", "조치 효과 확인 → resolved")
    elif b.startswith("점수표"):
        r = re.search(r"reward=(\S+).*→ (\S+)", b)
        ev(t, "rca", None, "think", f"조치 점수표 갱신 · 보상 {r[1]}", f"memory_leak/L1/A3 점수 → {r[2]} (다음 판단에 반영)")
    elif b.startswith("store_evaluation 보냄"):
        ev(t, "rca", "kn", "req", "결과 저장 요청", "원인·조치·검증·보상을 사례로", stage="기록")
    elif b.startswith("store_evaluation →"):
        k = re.search(r"'knowledge_id': '(\S+?)'", b)[1]
        ev(t, "kn", "rca", "resp", f"사례 {k} 저장", "다음 비슷한 장애 때 검색됨")
    elif b.startswith("escalated:"):
        ev(t, "rca", "op", "act", "사람 확인 요청", "network_delay 는 자동 조치가 정의돼 있지 않음 → 추천만", stage="조치")
    elif b.startswith("닫기 전 확인"):
        ev(t - 100, "rca", ["metric", "trace"], "req", "닫기 전 확인 · 최근 5분 정상인지", b.split(": ", 1)[1][:80], stage="기록")
    elif b.startswith("escalated 닫음"):
        ev(t, "rca", None, "done", f"INC-{n} 닫음", "마지막 카드 뒤 10분 조용 + 최근 5분 정상")

# 5. RCA 증거 요청: Trace get_evidence 시각 = RCA 가 세 에이전트에 증거를 묻는 때
for d in TL:
    if d["event"] == "mcp_request_received" and d["tool"] == "get_evidence":
        t = utc(d["at"])
        if not any(e["s"].startswith("닫기 전") and abs(e["t"] - t) < 3000 for e in E):
            ev(t - 200, "rca", ["metric", "log", "trace"], "req", "증거 요청 (최근 20분)", "Metric·Log·Trace 에 get_evidence")

# 6. Knowledge
for line in (R / "knowledge/knowledge-requests.log").read_text(encoding="utf-8").splitlines():
    m = re.search(r"search_cases 받음=(\S+) 보냄=(\S+) \((\d+)ms\) \S+ INC-\S+ .*?hybrid 사례 (\d)건 (\S+)", line)
    if m:
        ev(utc(m[1]), "rca", "kn", "req", "비슷한 과거 사례 검색", "증상 문장으로 하이브리드 검색 (벡터 + 정형)")
        ev(utc(m[2]), "kn", "rca", "resp", f"사례 {m[4]}건 회신 · {m[3]}ms", m[5].replace(",", ", "))
    m = re.search(r"^(\S+ \S+) .*정리 자료 저장: (.*)", line)
    if m:
        ev(kst(m[1]) - 9000, "kn", ["log", "metric", "trace"], "req", "보고서용 정리 자료 수집",
           "Log 템플릿은 건너뜀, 전조 로그·Metric 기준선·Trace 요약은 받음")

E.sort(key=lambda e: e["t"])
D = []
for e in E:  # 같은 내용이 3초 안에 또 오면 한 번만 (get_evidence 2번·같은 구간 카드 2장)
    if any(p["s"] == e["s"] and p["f"] == e["f"] and e["t"] - p["t"] < 3000 for p in D[-4:]):
        continue
    D.append(e)
E = D
for i, x in enumerate(incs):
    x["stop"] = incs[i + 1]["start"] if i + 1 < len(incs) else E[-1]["t"] + 1
names = {"009": "order", "010": "auth", "011": "route"}
out = []
for x, n in zip(incs, ("009", "010", "011")):
    j = J[n]
    out.append(dict(id=f"INC-20261203-{n}", svc=SVC(x["svc"]), fault="메모리 누수" if x["kind"] == "mem" else "네트워크 지연",
                    cause=CAUSE[j["cause"]], conf=j["confidence"], status=j["status"],
                    ev=[e for e in E if x["start"] <= e["t"] < x["stop"]]))
# ── 에이전트별 내부 기록 ──
import sqlite3
ML = (R / "agents/metric-run-1203c.log").read_text(encoding="utf-8").splitlines()
LL = (R / "agents/log-run-1203c.log").read_text(encoding="utf-8").splitlines()
db = sqlite3.connect(R / "knowledge/rehearsal-backup.db")
CASE = {r[0]: dict(svc=SVC(r[1]), cause=CAUSE.get(r[2], r[2]), status=r[3]) for r in db.execute("select incident_id,service_id,cause,status from incident")}
for r in db.execute("select incident_id, action_id, outcome from action"):
    CASE.get(r[0], {}).setdefault("act", r[1])
BASE = {}
for g in json.loads((R / "trace/baseline.json").read_text(encoding="utf-8"))["groups"]:
    for b in g["settings"]["baselines"]:
        BASE[(b["caller"], b["callee"])] = (b["p95_ms"], g["window_s"])
for o, x, n in zip(out, incs, ("009", "010", "011")):
    a, b, svc, j = x["start"], x["stop"], x["svc"], J[n]
    inw = lambda t: a <= t < b
    m = {"mem": [], "p99": [], "quiet": [], "verify": []}
    for line in ML:
        mm = re.match(r"(\S+ \S+) INFO metric_agent.agent: 예측 " + svc + r" (\w+) 15분 확률 ([\d.]+) \(하한 ([\d.]+)\)(.*)", line)
        if mm and inw(kst(mm[1])):
            m["mem" if mm[2] == "mem_mib" else "p99"].append([kst(mm[1]), float(mm[3])])
            if "회복 중" in mm[5]: m["quiet"].append(kst(mm[1]))
        mm = re.match(r"(\S+ \S+) INFO metric_agent.agent: 검증 (시작|결과) incident=INC-20261203-" + n + r".*?(outcome=\S+)?$", line)
        if mm: m["verify"].append([kst(mm[1]), mm[2], (re.search(r"outcome=(\S+)", line) or [None, ""])[1]])
    lg = []
    for line in LL:
        mm = re.match(r"(\S+ \S+) INFO log_agent.agent: 탐지 " + svc + r" 새 줄 (\d+) · 10분 ERROR·FATAL 템플릿 (\d+)개", line)
        if mm and inw(kst(mm[1])) and int(mm[2]) < 20000: lg.append([kst(mm[1]), int(mm[2]), int(mm[3])])
    tr = {}
    for d in TL:
        if d["event"] == "edge_assessed" and d["service"] == svc and inw(utc(d["window_to"])):
            tr.setdefault(SVC(d["caller"]), []).append([utc(d["window_to"]), round(d["p95_ms"], 1) if d.get("p95_ms") else None, d["status"][0], d.get("transition", "none")[:6]])
    tb = {SVC(k[0]): v[0] for k, v in BASE.items() if k[1] == svc}
    tcards = [[utc(d["at"]), SVC(next((e["caller"] for e in edges if e["service"] == d["service"] and e["window_to"] == d["window_to"] and e["status"] != "within_baseline"), d["service"]))] for d in TL if d["event"] == "card_created" and d["service"] == svc and inw(utc(d["at"]))]
    ks = []
    for line in (R / "knowledge/knowledge-requests.log").read_text(encoding="utf-8").splitlines():
        mm = re.search(r"search_cases 받음=(\S+) 보냄=(\S+) \((\d+)ms\) \S+ INC-20261203-" + n + r" .*?hybrid 사례 \d건 (\S+) \| 정형 (\S+)", line)
        if mm:
            ks.append(dict(t=utc(mm[1]), t2=utc(mm[2]), ms=int(mm[3]), hy=[dict(id=c, **CASE.get(c, {})) for c in mm[4].split(",")], st=mm[5].split(",")))
    o["ag"] = dict(
        metric=m, log=lg, trace=dict(edges=tr, base=tb, cards=tcards),
        rca=dict(refuted=[dict(c=CAUSE.get(r["cause"], r["cause"]), r=r["reason"]) for r in j["refuted_causes"] or []],
                 gates=[dict(g=c["gate"], n=c["name"], r=c["result"], why=c["reason"]) for gd in (j["gate_decisions"] or []) for c in gd.get("checks", [])],
                 act=[dict(id=x2["action_id"], name=x2["name"], reward=(x2.get("reward") or {}).get("reward"), terms=(x2.get("reward") or {}).get("terms")) for x2 in j["actions"] or []],
                 plan=[dict(id=p2["action_id"], why=p2.get("reason"), score=p2.get("score")) for p2 in j["action_plan"] or []],
                 symptom=j["symptom"], note=j["note"]),
        kn=ks)
HERE = Path(__file__).parent
data = json.dumps(out, ensure_ascii=False).replace("</", r"<\/")
(HERE / "index.html").write_text((HERE / "template.html").read_text(encoding="utf-8").replace("__DATA__", data), encoding="utf-8")
print("dashboard/index.html", sum(len(o["ev"]) for o in out), "messages")
