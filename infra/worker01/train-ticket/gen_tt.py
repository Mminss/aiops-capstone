#!/usr/bin/env python3
"""Train-Ticket v1.0.0 매니페스트를 우리 환경용으로 변환해 out/ 에 쓴다 (원본 레포는 수정 안 함).
- (--secrets) 서비스별 mysql 접속 Secret 을 파일 없이 stdout 으로: python3 gen_tt.py --secrets | kubectl -n train-ticket apply -f -
  (모두 tsdb-mysql-leader, 비밀번호는 환경 변수 TT_MYSQL_PASSWORD. 디스크에 남기지 않음)
- svc.yaml: NodePort → ClusterIP
- deploy-NN.yaml: 8개씩 묶음. nodeSelector role=app, 메모리 limit 조정, Java 서비스에 OTel Java 에이전트
"""
import copy, os, sys, yaml

TT_SRC = os.path.expanduser(os.environ.get("TT_SRC", "~/mins/train-ticket"))  # Train-Ticket v1.0.0 clone 위치
SRC = f"{TT_SRC}/deployment/kubernetes-manifests/quickstart-k8s/yamls"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")  # git 에 올리지 않음 (.gitignore)
OTEL_IMAGE = "ghcr.io/open-telemetry/opentelemetry-operator/autoinstrumentation-java:2.33.1"
OTLP = "http://otel-collector-opentelemetry-collector.monitoring.svc.cluster.local:4318"
NON_JAVA = {"ts-avatar-service", "ts-voucher-service", "ts-news-service", "ts-ticket-office-service"}
LIMITS = {"ts-gateway-service": "1536Mi", "ts-ui-dashboard": "500Mi", **{s: "384Mi" for s in NON_JAVA}}
JAVA_LIMIT, JAVA_REQ = "768Mi", "384Mi"
# 장애 대상 5개: 누수 실험 여유(메모리 1Gi)와 정상 상태 throttling 제거(CPU 1코어). 가벼운 부하에서 768Mi 의 82~83%, throttled 13~27% 였음
FAULT_TARGETS = {"ts-order-service", "ts-auth-service", "ts-route-service", "ts-train-service", "ts-travel-service"}
TARGET_MEM_LIMIT, TARGET_CPU_LIMIT = "1024Mi", "1"
# 첫 묶음: 장애 대상(order·auth·route·train) + 이들이 기대는 서비스. travel 은 2번째 묶음
FIRST = ["ts-auth-service", "ts-user-service", "ts-verification-code-service", "ts-route-service",
         "ts-train-service", "ts-station-service", "ts-config-service", "ts-order-service"]
SECOND = ["ts-travel-service", "ts-basic-service", "ts-price-service", "ts-seat-service",
          "ts-order-other-service", "ts-travel2-service", "ts-contacts-service", "ts-gateway-service"]
SVC_LIST = ("assurance auth config consign-price consign contacts delivery food food-delivery inside-payment "
            "notification order-other order payment price route security station-food station ticket-office "
            "train-food train travel travel2 user voucher wait-order").split()

os.makedirs(OUT, exist_ok=True)

# 1) secrets → stdout 전용 (파일로 쓰지 않음)
if "--secrets" in sys.argv:
    TT_MYSQL_PASSWORD = os.environ["TT_MYSQL_PASSWORD"]
    secrets = []
    for s in SVC_LIST:
        p = s.replace("-", "_").upper() + "_MYSQL_"
        secrets.append({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": f"ts-{s}-mysql"}, "type": "Opaque",
                        "stringData": {p + "HOST": "tsdb-mysql-leader", p + "PORT": "3306", p + "DATABASE": "ts",
                                       p + "USER": "ts", p + "PASSWORD": TT_MYSQL_PASSWORD}})
    sys.stdout.write(yaml.safe_dump_all(secrets, sort_keys=False))
    sys.exit(0)

# 2) services
svcs = [d for d in yaml.safe_load_all(open(f"{SRC}/svc.yaml")) if d]
for d in svcs:
    if d["spec"].get("type") in ("NodePort", "LoadBalancer"):
        d["spec"]["type"] = "ClusterIP"
        for p in d["spec"].get("ports", []):
            p.pop("nodePort", None)
yaml.safe_dump_all(svcs, open(f"{OUT}/svc.yaml", "w"), sort_keys=False)

# 3) deployments (원본 update_tt_dp_cm 은 nacos/rabbitmq 이름 치환인데 릴리스 이름이 같아 그대로)
deps = {d["metadata"]["name"]: d for d in yaml.safe_load_all(open(f"{SRC}/deploy.yaml.sample")) if d and d.get("kind") == "Deployment"}
for name, d in deps.items():
    pod = d["spec"]["template"]["spec"]
    assert not pod.get("hostNetwork") and not any("hostPath" in v for v in pod.get("volumes", []) or [])
    pod["nodeSelector"] = {"role": "app"}
    c = pod["containers"][0]
    if name == "ts-wait-order-service":
        # 원본 버그 2개: secretRef 이름이 ts-wait-order-service(실제 Secret 은 ts-wait-order-mysql),
        # application.yml 은 비밀번호를 WAIT_ORDER_PASSWORD 로 읽음 (Secret 키는 WAIT_ORDER_MYSQL_PASSWORD)
        for ef in c.get("envFrom", []):
            if ef.get("secretRef", {}).get("name") == "ts-wait-order-service":
                ef["secretRef"]["name"] = "ts-wait-order-mysql"
        c.setdefault("env", []).append({"name": "WAIT_ORDER_PASSWORD", "valueFrom": {"secretKeyRef": {
            "name": "ts-wait-order-mysql", "key": "WAIT_ORDER_MYSQL_PASSWORD"}}})
    lim = TARGET_MEM_LIMIT if name in FAULT_TARGETS else LIMITS.get(name, JAVA_LIMIT)
    c.setdefault("resources", {}).setdefault("limits", {})["memory"] = lim
    if name in FAULT_TARGETS:
        c["resources"]["limits"]["cpu"] = TARGET_CPU_LIMIT
    req = JAVA_REQ if name not in LIMITS else ("768Mi" if name == "ts-gateway-service" else min(lim, "256Mi", key=lambda x: int(x[:-2])))
    c["resources"].setdefault("requests", {})["memory"] = req
    if name in NON_JAVA or name == "ts-ui-dashboard":
        continue
    # OTel Java 에이전트 (initContainer 로 jar 복사 → JAVA_TOOL_OPTIONS)
    pod.setdefault("volumes", []).append({"name": "otel-agent", "emptyDir": {}})
    pod.setdefault("initContainers", []).append({
        "name": "otel-agent", "image": OTEL_IMAGE, "imagePullPolicy": "IfNotPresent",
        "command": ["cp", "/javaagent.jar", "/otel/javaagent.jar"],
        "resources": {"requests": {"memory": "32Mi", "cpu": "50m"}, "limits": {"memory": "64Mi"}},
        "volumeMounts": [{"name": "otel-agent", "mountPath": "/otel"}]})
    c.setdefault("volumeMounts", []).append({"name": "otel-agent", "mountPath": "/otel"})
    c.setdefault("env", []).extend([
        {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
        {"name": "POD_NAMESPACE", "valueFrom": {"fieldRef": {"fieldPath": "metadata.namespace"}}},
        {"name": "JAVA_TOOL_OPTIONS", "value": "-javaagent:/otel/javaagent.jar"},
        {"name": "OTEL_SERVICE_NAME", "value": name},
        {"name": "OTEL_RESOURCE_ATTRIBUTES", "value": "k8s.pod.name=$(POD_NAME),k8s.namespace.name=$(POD_NAMESPACE)"},
        {"name": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": OTLP},
        {"name": "OTEL_EXPORTER_OTLP_PROTOCOL", "value": "http/protobuf"},
        {"name": "OTEL_TRACES_EXPORTER", "value": "otlp"},
        {"name": "OTEL_METRICS_EXPORTER", "value": "otlp"},
        {"name": "OTEL_LOGS_EXPORTER", "value": "none"},
        {"name": "OTEL_METRIC_EXPORT_INTERVAL", "value": "5000"},
    ])
    # 에이전트로 시작이 느려져 readiness 첫 확인을 늦춤 (재시작은 안 일으킴)
    if "readinessProbe" in c:
        c["readinessProbe"]["initialDelaySeconds"] = 90

order = FIRST + SECOND + sorted(n for n in deps if n not in FIRST + SECOND)
assert set(order) == set(deps), set(deps) ^ set(order)
for i in range(0, len(order), 8):
    batch = [deps[n] for n in order[i:i + 8]]
    yaml.safe_dump_all(batch, open(f"{OUT}/deploy-{i // 8 + 1:02d}.yaml", "w"), sort_keys=False)

tot = 0
for n in order:
    m = deps[n]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]
    tot += int(m[:-2])
print(f"Deployment {len(order)}개, 묶음 {(len(order) + 7) // 8}개, 서비스 limit 합 {tot / 1024:.2f}Gi")
for i in range(0, len(order), 8):
    print(f"  deploy-{i // 8 + 1:02d}: " + ", ".join(order[i:i + 8]))
