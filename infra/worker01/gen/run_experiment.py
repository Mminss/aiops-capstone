#!/usr/bin/env python3
"""실행 1회: 정상(기본 60분) → 장애를 서서히(20~40분) → 끝 → 수집.

  source ~/mins/env.sh
  python3 run_experiment.py --svc ts-order-service --fault mem            # 램프 길이는 20~40분 중 무작위
  python3 run_experiment.py --svc ts-route-service --fault delay --normal-min 35 --ramp-min 30
  python3 run_experiment.py ... --dry-run                                  # 만들 장애 객체만 출력, 아무것도 안 바꿈

장애 4종 (모두 STEP_SEC(기본 60초)마다 한 칸씩 키움):
  mem     메모리 누수: StressChaos(memory) 를 칸마다 1개씩 '추가' → 계단식 선형 증가.
          총량 기본 = 시작 시점 working set 에서 limit 의 95% 까지 (OOM 직전). --leak-mb 로 직접 지정 가능.
  cpu     CPU 증가: StressChaos(cpu, worker 1개, load=칸 크기%) 를 칸마다 추가 → 총 +CPU_MAX(기본 0.8코어).
  traffic 트래픽 증가: Locust(MODE=surge) Deployment 를 따로 띄워 대상 엔드포인트만 0 → SURGE_RPS 로 선형 증가.
  delay   네트워크 지연: NetworkChaos(delay) 를 칸마다 새 값으로 교체(이전 것 삭제 → 새로 생성), 0 → DELAY_MAX_MS.
          교체 사이 1~2초 동안은 지연이 빠질 수 있음.
  none    장애 없이 정상 구간만 수집 (예: --fault none --normal-min 180). inject_*.txt·ramp.csv 없음.
기록: inject_time.txt = 첫 칸을 넣은 시각, inject_end.txt = 장애를 걷어낸 시각 (둘 다 unix 초 정수),
      ramp.csv = 칸마다 (time, step, intensity, unit, target_total). mem=누적 MB, cpu=누적 코어, delay=ms, traffic=목표 rps.
      mem 총량은 실행마다 무작위: 끝났을 때 limit 의 90~110% → 절반쯤 OOMKill. OOM 으로 재시작돼도 그대로 진행
      (남은 칸은 새 컨테이너에 다시 쌓임). meta.json 의 leak_target 에 목표 총량 기록.
      memory stressor 는 2.8.7 CRD 에 '목표까지 걸리는 시간' 필드가 없어 칸마다 객체를 추가하는 방식 유지.
안전: 모든 장애 객체에 라벨 aiops-run=<실행 ID> + duration(램프+10분) → 스크립트가 죽어도 Chaos Mesh 가 스스로 멈춤.
      Ctrl-C·오류 때도 finally 에서 라벨로 전부 지움.
"""
import argparse, csv, datetime, json, os, random, signal, subprocess, sys, time, urllib.parse, urllib.request

NS, LOAD_NS = "train-ticket", "load"
TARGETS = ["ts-order-service", "ts-auth-service", "ts-route-service", "ts-train-service", "ts-travel-service"]
PROM = os.getenv("PROM_URL", "http://127.0.0.1:19090")
DATA = os.path.expanduser(os.getenv("AIOPS_DATA", "~/mins/data"))
HERE = os.path.dirname(os.path.abspath(__file__))


def kubectl(*args, stdin=None, check=True):
    cmd = ["kubectl", "--context", "kind-aiops-mins", *args]
    return subprocess.run(cmd, input=stdin, text=True, capture_output=True, check=check).stdout


def prom(q):
    with urllib.request.urlopen(f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": q}), timeout=30) as r:
        res = json.load(r)["data"]["result"]
    return float(res[0]["value"][1]) if res else None


def log(msg):
    print(f"{datetime.datetime.now():%H:%M:%S} {msg}", flush=True)


def wait_until(t, what):
    while (left := t - time.time()) > 0:
        log(f"{what}: {left / 60:.1f}분 남음")
        time.sleep(min(60, left))


def meta_obj(kind, name, run, spec, api="chaos-mesh.org/v1alpha1", ns=NS):
    return {"apiVersion": api, "kind": kind,
            "metadata": {"name": name, "namespace": ns, "labels": {"aiops-run": run}}, "spec": spec}


def selector(svc):
    return {"mode": "all", "selector": {"namespaces": [NS], "labelSelectors": {"app": svc}}}


def plan(a, run, steps, ramp_sec):
    """칸 번호(0..steps-1) → (만들 객체 목록, 지울 객체 이름 목록)."""
    dur = f"{int(ramp_sec // 60) + 10}m"
    if a.fault == "mem":
        per = max(1, round(a.leak_mb / steps))
        return lambda k: ([meta_obj("StressChaos", f"{run}-{k:02d}", run, {
            **selector(a.svc), "containerNames": [a.svc], "duration": dur,
            "stressors": {"memory": {"workers": 1, "size": f"{per}MB"}}})], [])
    if a.fault == "cpu":
        per = max(1, round(a.cpu_max * 100 / steps))
        return lambda k: ([meta_obj("StressChaos", f"{run}-{k:02d}", run, {
            **selector(a.svc), "containerNames": [a.svc], "duration": dur,
            "stressors": {"cpu": {"workers": 1, "load": per}}})], [])
    if a.fault == "delay":
        def f(k):
            ms = round(a.delay_max_ms * (k + 1) / steps)
            obj = meta_obj("NetworkChaos", f"{run}-{k:02d}", run, {
                **selector(a.svc), "action": "delay", "direction": "to", "duration": dur,
                "delay": {"latency": f"{ms}ms", "jitter": f"{max(1, ms // 10)}ms", "correlation": "25"}})
            return [obj], ([f"networkchaos/{run}-{k - 1:02d}"] if k else [])
        return f
    if a.fault == "traffic":
        dep = meta_obj("Deployment", f"{run}-surge", run, api="apps/v1", ns=LOAD_NS, spec={
            "replicas": 1, "selector": {"matchLabels": {"app": f"{run}-surge"}},
            "template": {"metadata": {"labels": {"app": f"{run}-surge", "aiops-run": run}}, "spec": {
                "nodeSelector": {"role": "monitoring"},
                "containers": [{"name": "locust", "image": "locustio/locust:2.31.8",
                                "args": ["-f", "/mnt/locust/locustfile.py", "--headless", "--only-summary",
                                         "--host", "http://ts-gateway-service.train-ticket.svc.cluster.local:18888",
                                         "--users", str(a.surge_users), "--spawn-rate", str(a.surge_users)],
                                "env": [{"name": "MODE", "value": "surge"}, {"name": "TARGET", "value": a.svc},
                                        {"name": "USERS", "value": str(a.surge_users)},
                                        {"name": "SURGE_RPS", "value": str(a.surge_rps)},
                                        {"name": "RAMP_SEC", "value": str(int(ramp_sec))}],
                                "resources": {"requests": {"cpu": "200m", "memory": "128Mi"},
                                              "limits": {"cpu": "1", "memory": "512Mi"}},
                                "volumeMounts": [{"name": "lf", "mountPath": "/mnt/locust"}]}],
                "volumes": [{"name": "lf", "configMap": {"name": "locustfile"}}]}}})
        return lambda k: ([dep] if k == 0 else [], [])  # 램프는 Locust 안에서 (RAMP_SEC)
    raise SystemExit(f"모르는 장애: {a.fault}")


def cleanup(run):
    for ns, kinds in ((NS, "stresschaos,networkchaos"), (LOAD_NS, "deployment")):
        kubectl("-n", ns, "delete", kinds, "-l", f"aiops-run={run}", "--wait=false", "--ignore-not-found", check=False)


def preflight(a):
    assert subprocess.run(["kubectl", "config", "current-context"], capture_output=True, text=True).stdout.strip() == "kind-aiops-mins"
    assert prom("up") is not None, "Prometheus 127.0.0.1:19090 응답 없음 (tmux 세션 pf 확인)"
    ready = kubectl("-n", LOAD_NS, "get", "deploy", "locust-base", "-o", "jsonpath={.status.readyReplicas}", check=False)
    assert ready.strip() == "1", "상시 부하 locust-base 가 안 떠 있음"
    if a.svc:
        ready = kubectl("-n", NS, "get", "deploy", a.svc, "-o", "jsonpath={.status.readyReplicas}")
        assert ready.strip() == "1", f"{a.svc} 가 Ready 가 아님"
    left = kubectl("get", "stresschaos,networkchaos", "-A", "-l", "aiops-run", "-o", "name", check=False).strip()
    assert not left, f"이전 실행의 장애 객체가 남아 있음:\n{left}"


def intensity(a, k, steps, t, t_inj, ramp_sec):
    """칸 k 를 넣은 직후의 누적 강도와 단위 (ramp.csv 용)."""
    if a.fault == "mem":
        return max(1, round(a.leak_mb / steps)) * (k + 1), "MB"
    if a.fault == "cpu":
        return max(1, round(a.cpu_max * 100 / steps)) * (k + 1) / 100, "core"
    if a.fault == "delay":
        return round(a.delay_max_ms * (k + 1) / steps), "ms"
    # traffic: Locust 안에서 연속 선형 증가 → 그 시각의 목표 rps (파드 시작 지연 수 초는 무시)
    return round(a.surge_rps * min(1.0, max(0.0, (t - t_inj) / ramp_sec)), 3), "rps"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--svc", default=None, choices=TARGETS, help="--fault none 이면 생략")
    ap.add_argument("--fault", required=True, choices=["none", "mem", "cpu", "traffic", "delay"],
                    help="none = 장애 없이 정상 구간만 수집 (--normal-min 길이)")
    ap.add_argument("--normal-min", type=float, default=60, help="정상 구간 (기본 60분 = 30분 주기 부하 2바퀴)")
    ap.add_argument("--ramp-min", type=float, default=None, help="기본: 20~40 무작위")
    ap.add_argument("--post-min", type=float, default=0, help="장애 제거 뒤 더 모을 시간")
    ap.add_argument("--step-sec", type=int, default=60)
    ap.add_argument("--leak-mb", type=float, default=None, help="직접 지정 (없으면 limit 의 --leak-frac-min~max 까지)")
    ap.add_argument("--leak-frac-min", type=float, default=0.90)
    ap.add_argument("--leak-frac-max", type=float, default=1.10)
    ap.add_argument("--cpu-max", type=float, default=0.8, help="추가 CPU 총량(코어)")
    ap.add_argument("--delay-max-ms", type=int, default=300)
    ap.add_argument("--surge-rps", type=float, default=20)
    ap.add_argument("--surge-users", type=int, default=40)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.fault != "none" and not a.svc:
        ap.error("--svc 필요")

    if a.fault == "none":
        preflight(a)
        out = os.path.join(DATA, f"{datetime.datetime.now():%Y%m%d-%H%M}_normal_none")
        os.makedirs(out, exist_ok=False)
        t_start = int(time.time())
        json.dump({"fault": "none", "normal_min": a.normal_min, "start": t_start}, open(f"{out}/meta.json", "w"), indent=1)
        log(f"정상 전용 실행 → {out}")
        wait_until(t_start + a.normal_min * 60, "정상 구간")
        t_end = int(time.time())
        time.sleep(30)
        subprocess.run([sys.executable, "-I", os.path.join(HERE, "collect.py"), "--dir", out,
                        "--start", str(t_start), "--end", str(t_end)], check=True)
        log(f"끝: {out}")
        return

    rnd = random.Random(a.seed)
    ramp_min = a.ramp_min if a.ramp_min is not None else rnd.randint(20, 40)
    ramp_sec = ramp_min * 60
    steps = max(1, int(ramp_sec // a.step_sec))
    short = a.svc.removeprefix("ts-").removesuffix("-service")
    run = f"r{datetime.datetime.now():%m%d%H%M}-{short}-{a.fault}"
    if a.fault == "mem" and a.leak_mb is None:
        if a.dry_run:
            a.leak_mb = 300
        else:
            # 목표 = 끝났을 때 working set 이 limit 의 90~110% (무작위) → 절반쯤은 OOMKill
            ws = prom(f'max(container_memory_working_set_bytes{{namespace="{NS}",container="{a.svc}"}})')
            lim = prom(f'max(kube_pod_container_resource_limits{{namespace="{NS}",container="{a.svc}",resource="memory"}})')
            a.target_frac = round(rnd.uniform(a.leak_frac_min, a.leak_frac_max), 3)
            a.start_ws_mb, a.limit_mb = round(ws / 2**20), round(lim / 2**20)
            a.leak_mb = max(50, a.target_frac * a.limit_mb - a.start_ws_mb)
    mk = plan(a, run, steps, ramp_sec)

    if a.dry_run:
        for k in sorted({0, 1, steps - 1}):
            objs, dels = mk(k)
            print(f"# 칸 {k + 1}/{steps}  지울 것: {dels}  강도: {intensity(a, k, steps, time.time() + k * a.step_sec, time.time(), ramp_sec)}")
            for o in objs:
                print(json.dumps(o, ensure_ascii=False))
        print(f"# run={run} ramp={ramp_min}분 steps={steps} leak_mb={a.leak_mb}  (실제 실행 땐 limit 의 {a.leak_frac_min}~{a.leak_frac_max} 까지)")
        return

    preflight(a)
    out = os.path.join(DATA, f"{datetime.datetime.now():%Y%m%d-%H%M}_{a.svc}_{a.fault}")
    os.makedirs(out, exist_ok=False)
    meta = {"run": run, "svc": a.svc, "fault": a.fault, "normal_min": a.normal_min, "ramp_min": ramp_min,
            "step_sec": a.step_sec, "steps": steps, "params": {k: v for k, v in vars(a).items() if k != "dry_run"}}
    if a.fault == "mem":
        total = max(1, round(a.leak_mb / steps)) * steps
        meta["leak_target"] = {"total_mb": total, "target_frac_of_limit": getattr(a, "target_frac", None),
                               "start_working_set_mb": getattr(a, "start_ws_mb", None), "limit_mb": getattr(a, "limit_mb", None)}
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    t_start = int(time.time())
    meta["start"] = t_start
    json.dump(meta, open(f"{out}/meta.json", "w"), indent=1, ensure_ascii=False)
    log(f"실행 {run} → {out}")
    t_inj = None
    try:
        wait_until(t_start + a.normal_min * 60, "정상 구간")
        t_inj = int(time.time())
        open(f"{out}/inject_time.txt", "w").write(f"{t_inj}\n")
        with open(f"{out}/ramp.csv", "w", newline="") as rf:
            rw = csv.writer(rf)
            rw.writerow(["time", "step", "intensity", "unit", "target_total"])
            target_total = intensity(a, steps - 1, steps, t_inj + ramp_sec, t_inj, ramp_sec)[0]
            for k in range(steps):
                objs, dels = mk(k)
                for d in dels:
                    kubectl("-n", NS, "delete", d, "--ignore-not-found")
                for o in objs:
                    kubectl("apply", "-f", "-", stdin=json.dumps(o))
                t = int(time.time())
                val, unit = intensity(a, k, steps, t, t_inj, ramp_sec)
                rw.writerow([t, k + 1, val, unit, target_total])
                rf.flush()
                log(f"장애 {a.fault} 칸 {k + 1}/{steps}: {val} {unit}")
                wait_until(t_inj + (k + 1) * a.step_sec, f"칸 {k + 1}")
    finally:
        cleanup(run)
        t_end = int(time.time())
        if t_inj is None:
            log("장애 넣기 전에 멈춤 → 수집 안 함")
            return
        open(f"{out}/inject_end.txt", "w").write(f"{t_end}\n")
        log("장애 제거")
    wait_until(t_end + a.post_min * 60, "제거 뒤 구간")
    time.sleep(30)  # 마지막 지표가 Prometheus·Loki 에 들어올 때까지
    subprocess.run([sys.executable, "-I", os.path.join(HERE, "collect.py"), "--dir", out, "--svc", a.svc,
                    "--start", str(t_start), "--end", str(int(t_end + a.post_min * 60))], check=True)
    log(f"끝: {out}")


if __name__ == "__main__":
    main()
