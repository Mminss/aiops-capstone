# RCA 액추에이터 쿠버네티스 계정

클러스터 담당자가 할 것 (관리자 권한 필요, 5분):

- `rca-serviceaccount.yaml` 은 네임스페이스 `train-ticket` 기준이다. 다른 네임스페이스(예: 이 PC kind 의 `default`)면
  파일 안 `namespace:` **세 곳**(ServiceAccount · Role · RoleBinding) 을 치환해서 적용하고, RCA 쪽은 `RCA_NAMESPACE` 를 같은 값으로 둔다.
- kind 클러스터의 서버 주소는 `https://127.0.0.1:<포트>` 라서 아래서 만드는 kubeconfig 는 **같은 PC 에서만** 유효하다.

```bash
# 1. 계정·권한 만들기
kubectl apply -f rca-serviceaccount.yaml

# 2. RCA가 쓸 토큰 발급 (24시간짜리. 길게 하려면 --duration=720h)
kubectl -n train-ticket create token rca-actuator --duration=168h > rca-token.txt

# 3. 클러스터 주소와 CA 확인 (kubeconfig 만들 때 필요)
kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.server}'
kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}'
```

RCA 담당이 할 것 — 위 세 값으로 `rca-kubeconfig.yaml` 작성 (저장소에 올리지 말 것, .gitignore 에 있음):

```yaml
apiVersion: v1
kind: Config
clusters:
  - name: aiops
    cluster:
      server: https://<클러스터 주소>
      certificate-authority-data: <CA 값>
users:
  - name: rca-actuator
    user:
      token: <rca-token.txt 내용>
contexts:
  - name: rca
    context: {cluster: aiops, user: rca-actuator, namespace: train-ticket}
current-context: rca
```

확인 — 되는 것과 안 되는 것이 의도대로인지:

```bash
export KUBECONFIG=./rca-kubeconfig.yaml        # Windows: $env:KUBECONFIG = ".\rca-kubeconfig.yaml"
kubectl auth can-i patch deployments            # yes
kubectl auth can-i delete pods                  # yes
kubectl auth can-i delete deployments           # no  ← 이게 no 여야 한다
kubectl auth can-i get secrets                  # no
kubectl auth can-i get pods -n default          # no  (다른 네임스페이스)
kubectl scale deployment/ts-order-service --replicas=3 --dry-run=server   # dry-run 통과 확인
```

RCA 서버는 `KUBECONFIG` 환경변수가 가리키는 파일로 kubectl 을 실행하고, 모든 명령에 `-n $RCA_NAMESPACE`(기본 `default`) 를 붙인다.
실제 적용은 `RCA_EXECUTE=1` 일 때만 (기본 dry-run).
