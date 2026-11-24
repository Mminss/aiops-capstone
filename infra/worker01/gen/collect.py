#!/usr/bin/env python3
"""Prometheus·Loki 에서 한 실행 구간을 꺼내 RE2 형식으로 저장 (표준 라이브러리만 사용).

  python3 collect.py --dir ~/mins/data/20261120-1500_ts-order-service_mem --start <unix초> --end <unix초>

출력
- simple_metrics.csv : 5초 간격. time(unix 초, 정수) + 서비스마다 아래 6열
    {svc}_cpu         코어 (rate(container_cpu_usage_seconds_total[30s]), cAdvisor)
    {svc}_mem         바이트 (container_memory_working_set_bytes)
    {svc}_latency-50  초 (OTel http_server_request_duration_seconds, p50, 30초 창)
    {svc}_latency-90  초 (p90)
    {svc}_latency-99  초 (p99, Metric 에이전트 기준)
    {svc}_error       5xx 응답 수/초
    {svc}_workload    전체 응답 수/초
  OTel 에이전트가 없는 비Java 5개(avatar·voucher·news·ticket-office·ui-dashboard)는 HTTP 열을 뺀다 (collect.json 에 기록).
  열 구성은 실행마다 같고, 요청이 없던 칸은 빈 값.
- logs.csv : time(unix 초, Loki 수집 시각, 소수 6자리), container_name, message.
  (앱 로그 안의 시각은 컨테이너 시간대 UTC+8 이라 쓰지 않음)
- events.csv (--svc 를 줄 때): K8s 이벤트 중 대상 서비스 것만. Loki {job="k8s-events"} |= "<svc>".
  열: time(Loki 시각), type, reason, involved_kind, involved_name, message.
  장애 주입 도구 자신의 이벤트(involvedObject 가 chaos-mesh.org 의 StressChaos·NetworkChaos 등)는 정답 누설이라 뺀다.
  컨테이너 재시작(OOMKilled 등)은 kube-state-metrics 재시작 수 증가로 보강 (reason=ContainerRestart/<사유>, 5초 해상도).
전제: port-forward 세션 pf (Prometheus 127.0.0.1:19090, Loki 127.0.0.1:13100).
"""
import argparse, csv, json, math, os, sys, urllib.parse, urllib.request

PROM = os.getenv("PROM_URL", "http://127.0.0.1:19090")
LOKI = os.getenv("LOKI_URL", "http://127.0.0.1:13100")
NS = "train-ticket"
STEP = 5
NO_OTEL = {"ts-avatar-service", "ts-voucher-service", "ts-news-service", "ts-ticket-office-service", "ts-ui-dashboard"}
W = "30s"  # rate 창: 수집 5초 + OTel 내보내기 5초라 최소 4~6점이 들어가게

C = f'namespace="{NS}",container=~"ts-.*"'
H = 'service_name=~"ts-.*"'
QUERIES = {
    "cpu": (f"sum by (container) (rate(container_cpu_usage_seconds_total{{{C}}}[{W}]))", "container"),
    "mem": (f"sum by (container) (container_memory_working_set_bytes{{{C}}})", "container"),
    "latency-50": (f"histogram_quantile(0.5, sum by (service_name, le) (rate(http_server_request_duration_seconds_bucket{{{H}}}[{W}])))", "service_name"),
    "latency-90": (f"histogram_quantile(0.9, sum by (service_name, le) (rate(http_server_request_duration_seconds_bucket{{{H}}}[{W}])))", "service_name"),
    "latency-99": (f"histogram_quantile(0.99, sum by (service_name, le) (rate(http_server_request_duration_seconds_bucket{{{H}}}[{W}])))", "service_name"),
    "error": (f'sum by (service_name) (rate(http_server_request_duration_seconds_count{{{H},http_response_status_code=~"5.."}}[{W}]))', "service_name"),
    "workload": (f"sum by (service_name) (rate(http_server_request_duration_seconds_count{{{H}}}[{W}]))", "service_name"),
}


def get(url, params):
    with urllib.request.urlopen(url + "?" + urllib.parse.urlencode(params), timeout=120) as r:
        return json.load(r)


def prom_range(q, label, start, end):
    """{라벨값: {t: 값}} — 6시간씩 나눠 조회 (한 번에 11000점 제한)."""
    out = {}
    s = start
    while s <= end:
        e = min(end, s + 6 * 3600)
        d = get(f"{PROM}/api/v1/query_range", {"query": q, "start": s, "end": e, "step": STEP})
        for r in d["data"]["result"]:
            k = r["metric"].get(label)
            for t, v in r["values"]:
                v = float(v)
                if not math.isnan(v):
                    out.setdefault(k, {})[int(t)] = v
        s = e + STEP
    return out


def metrics(start, end, path):
    start, end = start - start % STEP, end - end % STEP
    data = {m: prom_range(q, lbl, start, end) for m, (q, lbl) in QUERIES.items()}
    svcs = sorted(data["cpu"])  # cAdvisor 기준 전체 서비스
    # 열 구성은 실행마다 같게: OTel 에이전트가 없는 비Java 5개만 HTTP 열(latency·error·workload)을 빼고,
    # 나머지는 그 구간에 요청이 없어도 열을 두고 값은 비움 (error 는 workload 가 있으면 0)
    cols = [(s, m) for s in svcs for m in QUERIES if m in ("cpu", "mem") or s not in NO_OTEL]
    dropped = [f"{s}_{m}" for s in svcs for m in QUERIES if (s, m) not in cols]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time"] + [f"{s}_{m}" for s, m in cols])
        for t in range(start, end + 1, STEP):
            row = [t]
            for s, m in cols:
                v = data[m].get(s, {}).get(t)
                if v is None and m == "error" and t in data["workload"].get(s, {}):
                    v = 0.0
                row.append("" if v is None else f"{v:.6g}")
            w.writerow(row)
    return {"services": svcs, "columns": len(cols), "dropped_columns": dropped, "rows": (end - start) // STEP + 1}


def loki_range(q, start, end):
    """[(ns 시각, stream 라벨, 줄)] — 5분씩, limit 에 걸리면 이어서."""
    rows, s, LIMIT = [], start * 10**9, 5000
    end_ns = end * 10**9
    while s < end_ns:
        e = min(end_ns, s + 300 * 10**9)
        d = get(f"{LOKI}/loki/api/v1/query_range",
                {"query": q, "start": s, "end": e, "limit": LIMIT, "direction": "forward"})
        got = [(int(ts), st["stream"], line) for st in d["data"]["result"] for ts, line in st["values"]]
        rows += got
        # limit 에 걸리면 받은 것 중 가장 늦은 시각 다음부터 다시, 아니면 다음 5분
        s = max(t for t, _, _ in got) + 1 if len(got) >= LIMIT else e
    rows.sort(key=lambda r: r[0])
    return rows


def logs(start, end, path):
    rows = loki_range(f'{{namespace="{NS}",container=~"ts-.*"}}', start, end)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "container_name", "message"])
        for ts, st, line in rows:
            w.writerow([f"{ts / 1e9:.6f}", st.get("container", ""), line.rstrip("\n")])
    return {"log_lines": len(rows)}


def events(start, end, svc, path):
    rows = loki_range(f'{{job="k8s-events"}} |= "{svc}"', start, end)
    n, hidden = 0, 0
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "type", "reason", "involved_kind", "involved_name", "message"])
        for ts, _, line in rows:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            io = e.get("involvedObject") or {}
            if "chaos-mesh.org" in io.get("apiVersion", "") or "chaos-mesh.org/id" in (e.get("metadata", {}).get("annotations") or {}):
                hidden += 1  # 장애 주입 도구 자신의 이벤트 = 정답 누설
                continue
            w.writerow([f"{ts / 1e9:.6f}", e.get("type", ""), e.get("reason", ""), io.get("kind", ""),
                        io.get("name", ""), (e.get("message") or "").replace("\n", " ")])
            n += 1
        # 재시작은 K8s 이벤트로 안 남는 경우가 많아(OOMKilled 는 파드 상태에만) kube-state-metrics 로 보강:
        # 재시작 수가 늘어난 5초 칸마다 한 줄, reason = 직전 종료 사유 (예: OOMKilled)
        for t, pod, reason in restarts(start, end, svc):
            w.writerow([t, "Warning", f"ContainerRestart/{reason}", "Pod", pod,
                        f"container {svc} restarted (last terminated: {reason}) [kube-state-metrics]"])
            n += 1
    return {"event_rows": n, "event_rows_hidden_chaos": hidden}


def restarts(start, end, svc):
    sel = f'namespace="{NS}",container="{svc}"'
    series = prom_range(f"kube_pod_container_status_restarts_total{{{sel}}}", "pod", start - 60, end)  # 6시간씩 나눠 조회
    reasons = {r["metric"]["pod"]: r["metric"].get("reason", "") for r in
               get(f"{PROM}/api/v1/query_range", {"query": f"kube_pod_container_status_last_terminated_reason{{{sel}}} == 1",
                                                  "start": start, "end": end + 600, "step": 60})["data"]["result"]}
    out = []
    for pod, pts in series.items():
        prev = None
        for t in sorted(pts):
            v = pts[t]
            if prev is not None and v > prev and t >= start:
                out.append((t, pod, reasons.get(pod, "unknown")))
            prev = v
    return sorted(out)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--start", type=int, required=True)
    ap.add_argument("--end", type=int, required=True)
    ap.add_argument("--svc", default=None, help="events.csv 대상 서비스 (없으면 events.csv 안 만듦)")
    a = ap.parse_args()
    os.makedirs(a.dir, exist_ok=True)
    info = metrics(a.start, a.end, os.path.join(a.dir, "simple_metrics.csv"))
    info |= logs(a.start, a.end, os.path.join(a.dir, "logs.csv"))
    if a.svc:
        info |= events(a.start, a.end, a.svc, os.path.join(a.dir, "events.csv"))
    info |= {"start": a.start, "end": a.end, "step_sec": STEP, "rate_window": W}
    json.dump(info, open(os.path.join(a.dir, "collect.json"), "w"), indent=1, ensure_ascii=False)
    print(json.dumps({k: v for k, v in info.items() if k != "dropped_columns"}, ensure_ascii=False))
    print("빠진 열:", len(info["dropped_columns"]), file=sys.stderr)
