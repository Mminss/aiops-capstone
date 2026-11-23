# aiops-infra — AIOps 캡스톤 실험 환경 (kind + Train-Ticket + 관측 도구)

연구실 공용 서버에서 **우리 전용 kind 클러스터**에 Train-Ticket과 Prometheus·Loki·Tempo를 띄워
"서서히 커지는 장애"와 "주기적 부하" 데이터를 모으기 위한 설정 모음. 처음부터 다시 띄울 수 있게 순서대로 적는다.

> 비밀번호·토큰·키는 이 폴더에 두지 않는다. 필요한 값은 설치할 때 환경 변수로 만들어 쓴다.
> `train-ticket/out/`(생성물, Secret 포함)은 `.gitignore` 로 제외.

## 공용 서버 규칙 (요약)
- 모든 파일은 `~/mins` 안에. `~/.kube/config`·`~/.bashrc`·`~/.gitconfig` 수정 금지 → 항상 `source env.sh`
- 기존 kind 클러스터 `sregym-ubuntu244`, nginx, PostgreSQL, sshd, sysctl 은 건드리지 않음. sudo 안 씀
- 포트는 전부 127.0.0.1. k8s Service 는 ClusterIP, 밖에서는 `kubectl port-forward --address 127.0.0.1` + SSH 터널

## 구성

```
kind 클러스터 aiops-mins (kindest/node:v1.27.3)
├─ control-plane            docker 메모리 상한 4g
├─ aiops-mins-worker        role=app         상한 44g  ← Train-Ticket (ns train-ticket, quota 42Gi)
└─ aiops-mins-worker2       role=monitoring  상한 22g  ← Prometheus·OTel Collector·Loki·Tempo·Grafana·이벤트 수집기
                                                         (6단계: Chaos Mesh controller, Locust)
Train-Ticket Java 서비스 ──OTel Java 에이전트(OTLP)──▶ OTel Collector ─┬─ 지표 ▶ Prometheus (:8889 scrape, 5s)
                                                                       └─ 트레이스 ▶ Tempo
파드 로그 ── promtail(DaemonSet) ──▶ Loki  {app="<배포 이름>"}
K8s 이벤트 ── kubernetes-event-exporter ──▶ Loki  {job="k8s-events"}
파드 CPU·메모리 ── kubelet/cAdvisor, 재시작 ── kube-state-metrics ──▶ Prometheus
```

## 파일

| 파일 | 내용 |
|---|---|
| `env.example.sh` | 작업 환경 변수. 서버에서는 `~/mins/env.sh` 로 복사해 `source` |
| `kind-aiops-mins.yaml` | kind 클러스터 설정 (노드 3개, 라벨, 이미지 sha 고정, API 서버 127.0.0.1) |
| `ns-train-ticket.yaml` | 네임스페이스 train-ticket + ResourceQuota 42Gi + LimitRange |
| `monitoring/*.values.yaml` | 관측 도구 helm values |
| `monitoring/event-exporter.yaml` | K8s 이벤트 → Loki 매니페스트 |
| `train-ticket/postrender.py` | 기반 서비스 helm post-renderer (role=app, ClusterIP, hostPath 차단, nacos standalone) |
| `train-ticket/gen_tt.py` | Train-Ticket 매니페스트 변환기 → `train-ticket/out/` (limit 조정, OTel 에이전트, 8개씩 묶음) |
| `train-ticket/mysql.yaml` | MySQL 5.7 단일 StatefulSet ×2 (nacosdb, tsdb). 비밀번호는 Secret 에서 |
| `port-forward.sh` | 팀원용 상시 port-forward (tmux 세션 pf, 127.0.0.1:19090/13100/13200, 자동 재연결) |
| `gen/` | (6단계) 부하·장애 주입·데이터 수집 스크립트 (`smoke-load.yaml`, `check-observability.sh` 는 점검용) |

## 버전 (공개 2주 이상 지난 버전으로 고정)

| 구성 | 차트 / 이미지 | 버전 |
|---|---|---|
| kind / kubectl / helm | 바이너리 | v0.20.0 / v1.32.3 / v3.16.4 |
| 노드 | kindest/node | v1.27.3@sha256:3966ac76…ba72 |
| Prometheus + kube-state-metrics | prometheus-community/prometheus | 29.43.0 (Prometheus v3.16.0) |
| OTel Collector | open-telemetry/opentelemetry-collector | 0.178.2 (contrib 0.163.2, ghcr) |
| Loki | grafana/loki | 7.5.0 (SingleBinary) |
| promtail | grafana/promtail | 6.17.1 (3.5.1) |
| Tempo | grafana/tempo | 1.24.4 (2.9.0) |
| Grafana | grafana/grafana | 10.5.15 (12.3.1) |
| 이벤트 수집기 | ghcr.io/resmoio/kubernetes-event-exporter | v1.7 |
| OTel Java 에이전트 | ghcr.io/open-telemetry/opentelemetry-operator/autoinstrumentation-java | 2.33.1 (Java 8+) |
| Train-Ticket | FudanSELab/train-ticket | v1.0.0 (codewisdom/ts-*:1.0.0) |

## 설치 순서

### 0. 준비
```bash
cp ~/mins/aiops-infra/env.example.sh ~/mins/env.sh      # 처음 한 번
source ~/mins/env.sh                                     # 매번
kind version; kubectl version --client; helm version --short

# helm 저장소 (캐시는 env.sh 의 HELM_*_HOME = ~/mins/.helm)
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo add grafana https://grafana.github.io/helm-charts
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update
```

### 1. kind 클러스터 + 메모리 상한
```bash
cd ~/mins/aiops-infra
# --kubeconfig 필수: 빼면 ~/.kube/config(sregym 사용자 것)의 현재 컨텍스트가 바뀜
kind create cluster --name aiops-mins --config kind-aiops-mins.yaml --kubeconfig ~/mins/.kube/config

# 우리 노드 컨테이너에만 docker 메모리 상한 (OOM 이 우리 컨테이너 안에서만 나게)
docker update --memory 4g  --memory-swap 4g  aiops-mins-control-plane
docker update --memory 44g --memory-swap 44g aiops-mins-worker
docker update --memory 22g --memory-swap 22g aiops-mins-worker2
for c in aiops-mins-control-plane aiops-mins-worker aiops-mins-worker2; do
  docker inspect -f '{{.Name}} {{.HostConfig.Memory}} {{.HostConfig.MemorySwap}}' $c; done

kubectl get nodes --show-labels        # worker=role=app, worker2=role=monitoring
kubectl apply -f ns-train-ticket.yaml  # quota 42Gi, LimitRange
```
주의: kubelet 은 docker 상한을 모르고 노드마다 호스트 전체 메모리로 인식한다. quota 와 docker 상한이 실제 안전장치.

### 2. 관측 도구 (namespace monitoring, 모두 role=monitoring)
```bash
cd ~/mins/aiops-infra/monitoring
kubectl create namespace monitoring
helm upgrade --install prometheus     prometheus-community/prometheus        --version 29.43.0 -n monitoring -f prometheus.values.yaml     --wait --timeout 12m
helm upgrade --install tempo          grafana/tempo                          --version 1.24.4  -n monitoring -f tempo.values.yaml          --wait --timeout 12m
helm upgrade --install otel-collector open-telemetry/opentelemetry-collector --version 0.178.2 -n monitoring -f otel-collector.values.yaml --wait --timeout 12m
helm upgrade --install loki           grafana/loki                           --version 7.5.0   -n monitoring -f loki.values.yaml           --wait --timeout 12m
helm upgrade --install promtail       grafana/promtail                       --version 6.17.1  -n monitoring -f promtail.values.yaml       --wait --timeout 12m
kubectl apply -f event-exporter.yaml
helm upgrade --install grafana        grafana/grafana                        --version 10.5.15 -n monitoring -f grafana.values.yaml        --wait --timeout 12m
kubectl -n monitoring get pods -o wide
```
- Grafana admin 비밀번호는 차트가 무작위로 만들어 k8s Secret 에 넣는다 (파일에 없음). 볼 때:
  `kubectl -n monitoring get secret grafana -o jsonpath='{.data.admin-password}' | base64 -d; echo`

### 3. Train-Ticket (namespace train-ticket, 모두 role=app)
```bash
# Train-Ticket 원본 (git 에 올리지 않음)
git clone --depth 1 --branch v1.0.0 https://github.com/FudanSELab/train-ticket.git ~/mins/train-ticket

```

#### 3-1. 기반 서비스: MySQL ×2 → nacos → rabbitmq
레포 내장 MySQL 차트(radondb percona + xenon)는 replica 1 로는 xenon 이 리더가 되지 못해(`MySQLUnpromotable`,
postStart 무한 대기) 뜨지 않는다 → **공식 `mysql:5.7.44` 단일 StatefulSet 2개**(`train-ticket/mysql.yaml`)로 대체.
Service 이름(`nacosdb-mysql-leader`, `tsdb-mysql-leader`)은 원본과 같다.

DB 비밀번호는 무작위로 만들어 **k8s Secret 에만** 넣는다 (파일·화면에 남기지 않음). 나중에 필요하면 Secret 에서 다시 읽는다.
```bash
NS=train-ticket
kubectl -n $NS create secret generic nacosdb-mysql-auth \
  --from-literal=MYSQL_ROOT_PASSWORD="$(openssl rand -hex 12)" --from-literal=MYSQL_PASSWORD="$(openssl rand -hex 12)"
kubectl -n $NS create secret generic tsdb-mysql-auth \
  --from-literal=MYSQL_ROOT_PASSWORD="$(openssl rand -hex 12)" --from-literal=MYSQL_PASSWORD="$(openssl rand -hex 12)"
kubectl -n $NS apply -f ~/mins/aiops-infra/train-ticket/mysql.yaml
kubectl -n $NS rollout status statefulset/nacosdb-mysql --timeout=8m
kubectl -n $NS rollout status statefulset/tsdb-mysql --timeout=8m

# Secret 에서 비밀번호 읽기 (이 셸에서만)
export NACOS_DB_PASSWORD=$(kubectl -n $NS get secret nacosdb-mysql-auth -o jsonpath='{.data.MYSQL_PASSWORD}' | base64 -d)
export TT_MYSQL_PASSWORD=$(kubectl -n $NS get secret tsdb-mysql-auth -o jsonpath='{.data.MYSQL_PASSWORD}' | base64 -d)

cd ~/mins/train-ticket
C=deployment/kubernetes-manifests/quickstart-k8s/charts
PR=~/mins/aiops-infra/train-ticket/postrender.py   # role=app, ClusterIP, hostPath 차단, nacos standalone·limit 1.5Gi, rabbitmq limit 512Mi

# 주의: 원본 nacos 차트 Secret 템플릿이 `.Values.nacos.db.passowrd`(오타)를 읽는다 → 반드시 passowrd 키로 넘긴다
helm upgrade --install nacos $C/nacos -n $NS --post-renderer $PR \
  --set nacos.db.host=nacosdb-mysql-leader --set nacos.db.username=nacos --set nacos.db.name=nacos \
  --set-string nacos.db.passowrd="$NACOS_DB_PASSWORD"
kubectl -n $NS rollout status statefulset/nacos --timeout=8m
helm upgrade --install rabbitmq $C/rabbitmq -n $NS --post-renderer $PR
kubectl -n $NS rollout status deployment/rabbitmq --timeout=8m
```

#### 3-2. 서비스 46개 (8개씩)
```bash
cd ~/mins/aiops-infra/train-ticket
python3 gen_tt.py                   # → out/svc.yaml, out/deploy-01..06.yaml (Secret 은 파일로 안 씀)
python3 gen_tt.py --secrets | kubectl -n train-ticket apply -f -   # 서비스별 DB Secret (TT_MYSQL_PASSWORD 필요)
kubectl -n train-ticket apply -f out/svc.yaml
for f in out/deploy-0*.yaml; do
  kubectl -n train-ticket apply -f $f
  kubectl -n train-ticket wait --for=condition=Available -f $f --timeout=15m   # 묶음마다 Ready 확인
  kubectl -n train-ticket get resourcequota tt-quota
done
```
- 메모리 limit: Java 768Mi(request 384Mi), ts-gateway-service 1.5Gi(이미지에 -Xmx1024m), 비Java 4개(avatar·voucher·news·ticket-office) 384Mi, ui-dashboard 500Mi
- OTel Java 에이전트: Java 서비스만. `OTEL_SERVICE_NAME`=배포 이름, `OTEL_METRIC_EXPORT_INTERVAL=5000`, `OTEL_LOGS_EXPORTER=none`
- Nacos·MySQL·RabbitMQ 는 장애 주입 대상에서 제외 (죽으면 전체가 같이 죽음)

### 4. 밖에서 보기 (127.0.0.1 전용 → SSH 터널)
상시 port-forward 는 tmux 세션 `pf` 에서 돈다 (창 3개, 끊기면 3초 뒤 자동 재연결).
```bash
bash ~/mins/aiops-infra/port-forward.sh start   # 세션 pf 생성 (이미 있으면 그대로 둠)
tmux attach -t pf                               # 상태 보기 (Ctrl-b n 다음 창, Ctrl-b d 빠져나오기)
bash ~/mins/aiops-infra/port-forward.sh stop    # 종료
```

| 도구 | 서버 주소 (127.0.0.1 만) | 대상 | 확인 |
|---|---|---|---|
| Prometheus | 127.0.0.1:19090 | monitoring svc/prometheus-server:80 | `curl -s 127.0.0.1:19090/-/ready` |
| Loki | 127.0.0.1:13100 | monitoring svc/loki:3100 | `curl -s 127.0.0.1:13100/ready` |
| Tempo | 127.0.0.1:13200 | monitoring svc/tempo:3200 | `curl -s 127.0.0.1:13200/ready` |
| Grafana (필요할 때만) | 127.0.0.1:13000 | monitoring svc/grafana:80 | 아래 수동 명령 |

```bash
# 팀원 PC 에서 (Xshell 이면 연결 속성 → 터널링에 같은 3개 추가)
ssh -p 7877 -L 19090:127.0.0.1:19090 -L 13100:127.0.0.1:13100 -L 13200:127.0.0.1:13200 <계정>@<서버>
# Tempo 검색 예
curl -s "127.0.0.1:13200/api/search?q=%7Bresource.service.name%3D%22ts-order-service%22%7D&limit=3"
# Grafana 는 상시로 띄우지 않음. 필요하면 수동으로:
kubectl -n monitoring port-forward --address 127.0.0.1 svc/grafana 13000:80
```

### 5. 점검 (가벼운 부하 + 지표·로그 확인)
```bash
kubectl apply -f ~/mins/aiops-infra/gen/smoke-load.yaml     # 약 4~5 req/s, 장애 대상 5개를 gateway 로 호출
kubectl -n load logs -f smoke-load                          # 응답 코드가 전부 200 인지
# 5분 정도 지난 뒤
bash ~/mins/aiops-infra/gen/check-observability.sh          # 메모리·CPU/limit, throttling, 지표 이름·라벨, Loki 샘플
kubectl delete -f ~/mins/aiops-infra/gen/smoke-load.yaml
```
- 원본 Train-Ticket 버그로 `gen_tt.py` 가 고치는 것: ts-wait-order-service 의 secretRef 이름(→ `ts-wait-order-mysql`)과
  비밀번호 환경 변수(`WAIT_ORDER_PASSWORD`).
- 로그인(`/api/v1/users/login`)은 BCrypt 라 CPU limit 500m 에서 1회 약 4초. 부하 스크립트에서 로그인을 매번 부르면 auth 앞에 줄이 선다.

### 6. 부하·장애·수집
| 파일 | 역할 |
|---|---|
| `gen/locustfile.py` | Locust. `MODE=base` 30분 주기 사인파(평소 rps 의 0.5~1.5배, 로그인 약 3.8% 포함), `MODE=surge` 대상 엔드포인트만 선형 증가. 세션 토큰은 프로세스당 1번 로그인해 공유(50분마다 갱신) |
| `gen/load-base.yaml` | 상시 부하 Deployment (namespace load, role=monitoring, locustio/locust:2.31.8) |
| `gen/chaos-mesh.values.yaml` | Chaos Mesh 2.8.7 values (controller → monitoring 노드, chaos-daemon → app 노드만, train-ticket namespace 만 주입 허용) |
| `gen/run_experiment.py` | 실행 1회: 정상(기본 60분 = 부하 2바퀴) → 장애 서서히(20~40분) → 제거 → 수집. `--fault none` = 정상만. `--dry-run` 으로 만들 객체만 확인 |
| `gen/collect.py` | Prometheus·Loki → `~/mins/data/<날짜-시각>_<서비스>_<장애>/` (RE2 형식) |
| `gen/run_campaign.sh` | 정상 전용 3시간 → 여러 장애 실행을 차례로 (tmux 세션 exp). 실행마다 시작 전 `df` 로 홈 여유 공간 확인, `MIN_FREE_GB`(기본 50GB) 미만이면 로그 남기고 멈춤 |

```bash
# (1) Chaos Mesh (우리 클러스터에만, 설치됨 2026-11-20)
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh --version 2.8.7 -n chaos-mesh --create-namespace \
  --kube-context kind-aiops-mins -f ~/mins/aiops-infra/gen/chaos-mesh.values.yaml
kubectl annotate ns train-ticket chaos-mesh.org/inject=enabled
# (2) 상시 주기 부하
kubectl create ns load --dry-run=client -o yaml | kubectl apply -f -
kubectl -n load create configmap locustfile --from-file=locustfile.py=$HOME/mins/aiops-infra/gen/locustfile.py --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f ~/mins/aiops-infra/gen/load-base.yaml
# (3) 실행 1회 (port-forward 세션 pf 필요)
python3 ~/mins/aiops-infra/gen/run_experiment.py --svc ts-order-service --fault mem            # 램프 20~40분 무작위
python3 ~/mins/aiops-infra/gen/run_experiment.py --svc ts-order-service --fault delay --dry-run
# (4) 몇 시간
tmux new -d -s exp "bash ~/mins/aiops-infra/gen/run_campaign.sh 2>&1 | tee -a ~/mins/data/campaign.log"
```

| 장애 | 방법 | 서서히 키우는 방식 (기본 60초마다 한 칸) |
|---|---|---|
| mem (메모리 누수) | StressChaos memory (memStress) | 칸마다 객체 1개 **추가** → 계단식 증가. 목표 = limit × 무작위 90~110% (`--leak-frac-min/max`), 총량 = 목표 − 시작 때 working set → 절반쯤 OOMKilled 로 재시작하고, 재시작돼도 끝까지 계속. 목표는 ramp.csv `target_total`·meta.json `leak_target` 에 기록. 2026-11-20 캠페인: order 94.5%·auth 107.8% 둘 다 OOM. 2.8.7 CRD 에 `time`(서서히) 필드 없음. 시험: 100MB 5분 동안 CPU 증가 없음(5.2m→4.9m) |
| cpu (CPU 증가) | StressChaos cpu | 칸마다 worker(load=칸 크기 %) **추가** → 총 +0.8코어 |
| traffic (트래픽 증가) | Locust `MODE=surge` Deployment | 대상 엔드포인트만 0 → 20 rps 선형 (auth 는 로그인이라 rps 를 낮게) |
| delay (네트워크 지연) | NetworkChaos delay (나가는 방향) | 칸마다 새 값으로 **교체**, 0 → 300ms (교체 사이 1~2초 빈틈) |

데이터 폴더: `simple_metrics.csv`(5초, time=unix 초; cpu=코어, mem=바이트, latency-50/90/99=초, error·workload=건/초, rate 창 30초),
`logs.csv`(time=Loki 수집 시각 unix 초), `events.csv`(대상 서비스 K8s 이벤트, Chaos Mesh 자신의 이벤트는 정답 누설이라 제외. 재시작은 K8s 이벤트에 안 남는 경우가 있어 kube-state-metrics `kube_pod_container_status_restarts_total` 증가를 `ContainerRestart/<마지막 종료 이유>`(예: OOMKilled) 행으로 보강),
`inject_time.txt`, `inject_end.txt`(unix 초), `ramp.csv`(칸마다 time, step, intensity, unit: MB·core·ms·rps, target_total: 목표 총량), `meta.json`(실행 설정), `collect.json`(행 수·빠진 열).
`simple_metrics.csv` 는 time + **297열로 고정**: 서비스 46개 × 7지표(cpu, mem, latency-50/90/99, error, workload) = 322 에서, OTel 에이전트가 없는 5개(avatar, voucher, news, ticket-office, ui-dashboard)의 cpu·mem 외 5지표 = 25열을 뺌 (로그의 `빠진 열: 25`).
정상 전용(`_normal_none`) 폴더엔 inject_*.txt·ramp.csv·events.csv 없음.

## 정리
```bash
kind delete cluster --name aiops-mins --kubeconfig ~/mins/.kube/config   # sregym 영향 없음
```

## 관리자에게 요청할 것 (직접 하지 않음)
`vm.max_map_count` 3096 → 262144 (Java 다수 실행 시 위험), inotify 한도, 팀원 개인 계정, 학교 밖 접속(VPN 등), sshd `PermitRootLogin no`
