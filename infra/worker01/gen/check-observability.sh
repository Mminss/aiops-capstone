#!/bin/bash
# 관측 점검: 장애 대상 5개의 메모리/CPU(limit 대비, throttling), 지표 이름·라벨, Loki 로그 샘플.
# 사용: source ~/mins/env.sh && bash ~/mins/aiops-infra/gen/check-observability.sh
# (부하를 건 상태에서 5분 이상 지난 뒤 실행하면 rate 값이 의미 있음)
set -u
TARGETS="ts-order-service ts-auth-service ts-route-service ts-train-service ts-travel-service"
NS=train-ticket
[ "$(kubectl config current-context)" = "kind-aiops-mins" ] || { echo "kubectl 컨텍스트가 kind-aiops-mins 가 아님"; exit 1; }

# tmux 세션 pf(port-forward.sh)가 이미 띄웠으면 그대로 쓰고, 없을 때만 임시로 띄움
PF=""
curl -s 127.0.0.1:19090/-/ready >/dev/null || { kubectl -n monitoring port-forward --address 127.0.0.1 svc/prometheus-server 19090:80 >/dev/null 2>&1 & PF="$PF $!"; }
curl -s 127.0.0.1:13100/ready   >/dev/null || { kubectl -n monitoring port-forward --address 127.0.0.1 svc/loki 13100:3100 >/dev/null 2>&1 & PF="$PF $!"; }
trap '[ -n "$PF" ] && kill $PF 2>/dev/null' EXIT
for i in $(seq 1 20); do curl -s 127.0.0.1:19090/-/ready >/dev/null && curl -s 127.0.0.1:13100/ready | grep -q ready && break; sleep 1; done

q() { curl -sG 127.0.0.1:19090/api/v1/query --data-urlencode "query=$1"; }
RE=$(echo $TARGETS | tr ' ' '|')
SEL="namespace=\"$NS\",container=~\"$RE\""

echo "## 1) 메모리 working set / limit"
python3 -I - "$(q "max by (container) (container_memory_working_set_bytes{$SEL})")" \
             "$(q "max by (container) (max_over_time(container_memory_working_set_bytes{$SEL}[10m]))")" \
             "$(q "max by (container) (kube_pod_container_resource_limits{namespace=\"$NS\",container=~\"$RE\",resource=\"memory\"})")" <<'EOF'
import json, sys
m = lambda s: {r["metric"]["container"]: float(r["value"][1]) for r in json.loads(s)["data"]["result"]}
now, peak, lim = (m(a) for a in sys.argv[1:4]); MB = 1048576
print(f"{'서비스':26}{'지금':>8}{'10분최대':>10}{'limit':>8}{'최대/limit':>11}")
for c in sorted(lim):
    r = peak.get(c, 0) / lim[c] * 100
    print(f"{c:26}{now.get(c,0)/MB:>7.0f}M{peak.get(c,0)/MB:>9.0f}M{lim[c]/MB:>7.0f}M{r:>10.0f}%{'  ← 85% 초과' if r > 85 else ''}")
EOF

echo; echo "## 2) CPU 사용 / limit, throttling (최근 5분)"
python3 -I - "$(q "sum by (container) (rate(container_cpu_usage_seconds_total{$SEL}[5m]))")" \
             "$(q "max by (container) (max_over_time(rate(container_cpu_usage_seconds_total{$SEL}[1m])[5m:15s]))")" \
             "$(q "max by (container) (kube_pod_container_resource_limits{namespace=\"$NS\",container=~\"$RE\",resource=\"cpu\"})")" \
             "$(q "sum by (container) (rate(container_cpu_cfs_throttled_periods_total{$SEL}[5m])) / sum by (container) (rate(container_cpu_cfs_periods_total{$SEL}[5m]))")" <<'EOF'
import json, sys
m = lambda s: {r["metric"]["container"]: float(r["value"][1]) for r in json.loads(s)["data"]["result"]}
avg, peak, lim, thr = (m(a) for a in sys.argv[1:5])
print(f"{'서비스':26}{'평균':>8}{'1분최대':>9}{'limit':>8}{'평균/limit':>11}{'throttled 비율':>15}")
for c in sorted(lim):
    print(f"{c:26}{avg.get(c,0)*1000:>6.0f}m{peak.get(c,0)*1000:>7.0f}m{lim[c]*1000:>6.0f}m{avg.get(c,0)/lim[c]*100:>10.0f}%{thr.get(c,0)*100:>14.1f}%")
EOF

echo; echo "## 3) HTTP 서버 지연 히스토그램 (OTel)"
curl -s 127.0.0.1:19090/api/v1/label/__name__/values | python3 -I -c "import json,sys; print('  이름:', [n for n in json.load(sys.stdin)['data'] if n.startswith('http_server')])"
q 'http_server_request_duration_seconds_bucket{service_name="ts-order-service"}' | python3 -I -c "
import json,sys
r=json.load(sys.stdin)['data']['result']
print('  시계열 수(ts-order-service):', len(r))
if r:
    print('  라벨:', sorted(r[0]['metric'].keys()))
    print('  예시:', {k:v for k,v in r[0]['metric'].items()})
    print('  le 버킷:', sorted({float(x['metric']['le']) for x in r if x['metric']['le']!='+Inf'}))"
curl -sG 127.0.0.1:19090/api/v1/metadata --data-urlencode 'metric=http_server_request_duration_seconds' | python3 -I -c "import json,sys; print('  메타데이터:', json.load(sys.stdin)['data'])"
echo "  p50/p90/p99 (ts-order-service, 5분, 초):"
for p in 0.5 0.9 0.99; do q "histogram_quantile($p, sum by (le) (rate(http_server_request_duration_seconds_bucket{service_name=\"ts-order-service\"}[5m])))" | python3 -I -c "import json,sys; r=json.load(sys.stdin)['data']['result']; print('   p$p =', r[0]['value'][1] if r else '없음')"; done

echo; echo "## 4) cAdvisor·kube-state-metrics 라벨 예시"
for mname in container_cpu_usage_seconds_total container_memory_working_set_bytes kube_pod_container_status_restarts_total; do
  q "$mname{namespace=\"$NS\",container=\"ts-order-service\"}" | python3 -I -c "
import json,sys
r=json.load(sys.stdin)['data']['result']
print('  $mname:', ('있음, ' + str(len(r)) + '개 → ' + json.dumps(r[0]['metric'], ensure_ascii=False)) if r else '없음')"
done

echo; echo "## 5) Loki {app=\"ts-order-service\"} 최근 로그"
curl -sG 127.0.0.1:13100/loki/api/v1/query_range --data-urlencode 'query={app="ts-order-service"}' --data-urlencode 'limit=5' \
  --data-urlencode "start=$(( $(date +%s) - 600 ))000000000" | python3 -I -c "
import json,sys
r=json.load(sys.stdin)['data']['result']
if r: print('  스트림 라벨:', r[0]['stream'])
for s in r:
    for v in s['values'][:5]: print('  ', v[1][:200])"
