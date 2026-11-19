# worker01 실험 환경 (kind `aiops-mins` + Train-Ticket + 관측 도구)

연구실 공용 서버 worker01에 우리 전용 클러스터를 띄워서 "서서히 커지는 장애"와 "주기 부하" 데이터를 모으기 위한 설정이다.
RE2-TT는 24분짜리에 장애를 한 번에 넣는 방식이라 5~15분 전 예측을 학습할 수 없어서 만들었다.

## 공용 서버 규칙 (꼭 지키기)

- 공용 계정이다. 작업은 `~/mins` 안에서만 하고, 시작 전에 항상 `source ~/mins/env.sh`를 실행한다.
  - 이 파일이 `KUBECONFIG=~/mins/.kube/config`를 고정한다. `~/.kube/config`는 다른 사람의 sregym 클러스터를 가리킨다.
- kind 클러스터 `sregym-ubuntu244`와 astronomy-shop, nginx, PostgreSQL, sshd, sysctl은 건드리지 않는다.
- 포트는 127.0.0.1에만 연다. Service는 ClusterIP로 두고, 밖에서 볼 때는 `kubectl port-forward --address 127.0.0.1`과 SSH 터널을 쓴다.
- sudo를 쓰지 않는다.

## 자원 (우리 몫)

전체 110GB 중 우리 몫은 메모리 70GB, CPU 24스레드, 디스크 90GB다.

| 노드 | docker 메모리 상한 | 라벨 | 올라가는 것 |
|---|---|---|---|
| control-plane | 4g | | |
| worker | 44g | `role=app` | Train-Ticket |
| worker2 | 22g | `role=monitoring` | Prometheus, Loki, Tempo, OTel Collector, Grafana, Chaos Mesh, Locust |

- `train-ticket` 네임스페이스에는 ResourceQuota 40Gi와 LimitRange(기본 768Mi, 최대 4Gi)를 건다.
- kubelet은 docker 상한을 모르고 노드마다 110GB가 있다고 본다. 그래서 실제 안전장치는 docker 상한과 quota다.

## 파일

| 파일 | 내용 |
|---|---|
| `kind-aiops-mins.yaml` | 클러스터 정의: API 서버 127.0.0.1, node v1.27.3 (sha 고정), worker 라벨 |
| `ns-train-ticket.yaml` | 네임스페이스, ResourceQuota, LimitRange |
| `monitoring/*.values.yaml` | helm values (차트 버전은 각 파일 첫 줄) |
| `monitoring/event-exporter.yaml` | K8s 이벤트를 Loki로 보낸다 (`job="k8s-events"`, Log 에이전트가 OOMKilled나 재시작 이유를 볼 때 씀) |
| `train-ticket/gen_tt.py` | Train-Ticket v1.0.0 매니페스트를 우리 환경용으로 바꿔 `out/`에 쓴다 (원본은 수정하지 않음) |
| `train-ticket/postrender.py` | Nacos·MySQL·RabbitMQ helm 설치용 post-renderer |

`gen_tt.py`가 바꾸는 것:
- 모든 파드에 `nodeSelector role=app`을 붙인다.
- NodePort를 ClusterIP로 바꾼다.
- 메모리 limit을 조정한다. Java는 768Mi, gateway는 1.5Gi, 비Java는 384Mi다.
- Java 서비스에 OTel Java 에이전트 2.33.1을 initContainer로 붙인다.
  - `OTEL_SERVICE_NAME`은 배포 이름이다.
  - 지표는 5초마다 보낸다.
  - 로그는 OTel로 보내지 않는다 (promtail이 수집).
- 배포를 8개씩 묶어 `deploy-NN.yaml`로 쓴다.

`postrender.py`가 바꾸는 것:
- 모든 파드를 `role=app` 노드에 올린다.
- NodePort를 ClusterIP로 바꾼다.
- hostPath, hostNetwork, hostPort가 있으면 설치를 중단한다.
- Nacos는 1개 standalone, limit 1.5Gi로 바꾼다.
- RabbitMQ는 limit 512Mi로 바꾼다.

## 설치 순서

```bash
source ~/mins/env.sh
I=~/mins/aiops-capstone/infra/worker01     # 또는 이 폴더를 둔 곳

# 1) 클러스터 (만든 직후 docker 메모리 상한)
kind create cluster --name aiops-mins --config $I/kind-aiops-mins.yaml --kubeconfig ~/mins/.kube/config
docker update --memory 4g  --memory-swap 4g  aiops-mins-control-plane
docker update --memory 44g --memory-swap 44g aiops-mins-worker
docker update --memory 22g --memory-swap 22g aiops-mins-worker2
kubectl apply -f $I/ns-train-ticket.yaml

# 2) 관측 도구 (namespace monitoring, 모두 role=monitoring)
kubectl create namespace monitoring
helm install prometheus     prometheus-community/prometheus               --version 29.43.0 -n monitoring -f $I/monitoring/prometheus.values.yaml
helm install otel-collector open-telemetry/opentelemetry-collector        --version 0.178.2 -n monitoring -f $I/monitoring/otel-collector.values.yaml
helm install loki           grafana/loki                                  --version 7.5.0   -n monitoring -f $I/monitoring/loki.values.yaml
helm install promtail       grafana/promtail                              --version 6.17.1  -n monitoring -f $I/monitoring/promtail.values.yaml
helm install tempo          grafana/tempo                                 --version 1.24.4  -n monitoring -f $I/monitoring/tempo.values.yaml
helm install grafana        grafana/grafana                               --version 10.5.15 -n monitoring -f $I/monitoring/grafana.values.yaml
kubectl apply -f $I/monitoring/event-exporter.yaml

# 3) Train-Ticket 기반 (nacosdb → nacos → rabbitmq → tsdb, train-ticket v1.0.0 hack/deploy 의 helm 차트 + postrender.py, MySQL replica 1)
#    TODO: 정확한 helm 명령은 서버에서 설치 끝나면 채운다

# 4) Train-Ticket 서비스 (8개씩 나눠서, 하나씩 Ready 확인)
git clone --depth 1 --branch v1.0.0 https://github.com/FudanSELab/train-ticket ~/mins/train-ticket
python $I/train-ticket/gen_tt.py         # ~/mins/aiops-infra/train-ticket/out/ 에 씀 (스크립트 안 OUT 경로)
kubectl -n train-ticket apply -f .../out/secret.yaml -f .../out/svc.yaml
kubectl -n train-ticket apply -f .../out/deploy-01.yaml     # 장애 대상 order·auth·route·train 과 의존 서비스
# Ready 되면 deploy-02 … deploy-06
```

port-forward:

| 도구 | 로컬 포트 | 연결 대상 |
|---|---|---|
| Prometheus | 19090 | `svc/prometheus-server:80` |
| Loki | 13100 | `svc/loki:3100` |
| Tempo | 13200 | `svc/tempo:3200` |

## 지우기

```bash
source ~/mins/env.sh && kind delete cluster --name aiops-mins --kubeconfig ~/mins/.kube/config   # sregym 영향 없음
```
