#!/usr/bin/env python3
"""helm post-renderer (Train-Ticket 기반 서비스용). stdin 매니페스트 → stdout.
- 모든 파드 템플릿: nodeSelector role=app
- Service: NodePort/LoadBalancer → ClusterIP (nodePort 제거)
- hostPath / hostNetwork / hostPort 가 있으면 중단 (서버 설정 보호)
- nacos StatefulSet: replicas 1, MODE=standalone, NACOS_REPLICAS=1, memory limit 1536Mi (request 1Gi 유지)
- rabbitmq: memory limit 512Mi
- nacos ConfigMap: NACOS_ADDRS 를 nacos-0 하나로
"""
import sys, yaml

docs = [d for d in yaml.safe_load_all(sys.stdin) if d]
out = []
for d in docs:
    kind, name = d.get("kind"), d.get("metadata", {}).get("name", "")
    if kind == "Service" and d["spec"].get("type") in ("NodePort", "LoadBalancer"):
        d["spec"]["type"] = "ClusterIP"
        for p in d["spec"].get("ports", []):
            p.pop("nodePort", None)
    pod = d.get("spec", {}).get("template", {}).get("spec") if kind in ("Deployment", "StatefulSet", "DaemonSet", "Job") else None
    if pod is not None:
        if pod.get("hostNetwork"):
            sys.exit(f"[postrender] 중단: {kind}/{name} hostNetwork")
        for v in pod.get("volumes", []) or []:
            if "hostPath" in v:
                sys.exit(f"[postrender] 중단: {kind}/{name} hostPath {v['hostPath']}")
        for c in (pod.get("containers") or []) + (pod.get("initContainers") or []):
            for p in c.get("ports", []) or []:
                if p.get("hostPort"):
                    sys.exit(f"[postrender] 중단: {kind}/{name} hostPort")
        pod["nodeSelector"] = {"role": "app"}
        if kind == "StatefulSet" and name == "nacos":
            d["spec"]["replicas"] = 1
            c = pod["containers"][0]
            env = {e["name"]: e for e in c.get("env", [])}
            env["MODE"]["value"] = "standalone"
            env["NACOS_REPLICAS"]["value"] = "1"
            c["resources"].setdefault("limits", {})["memory"] = "1536Mi"
        if kind == "Deployment" and name == "rabbitmq":
            pod["containers"][0]["resources"].setdefault("limits", {})["memory"] = "512Mi"
    # nacos 를 1개로 줄였으므로 클라이언트 주소도 nacos-0 하나만 (원본 템플릿은 0·1·2 고정)
    if kind == "ConfigMap" and name == "nacos" and "NACOS_ADDRS" in d.get("data", {}):
        d["data"]["NACOS_ADDRS"] = d["data"]["NACOS_ADDRS"].split(",")[0]
    out.append(d)
sys.stdout.write(yaml.safe_dump_all(out, sort_keys=False))
