# AIOps 캡스톤 작업 환경. 사용법:  source ~/mins/env.sh
# 공용 계정이라 ~/.bashrc 대신 이 파일로만 환경을 바꾼다. 이 셸 창에만 적용된다.

export MINS="$HOME/mins"
export PATH="$MINS/bin:$PATH"

# kubectl / kind / helm 은 반드시 우리 설정 파일만 사용 (~/.kube/config = sregym 쪽, 건드리지 않음)
export KUBECONFIG="$MINS/.kube/config"
export KUBECACHEDIR="$MINS/.kube/cache"

# helm 이 ~/.cache, ~/.config 에 쓰지 않도록
export HELM_CACHE_HOME="$MINS/.helm/cache"
export HELM_CONFIG_HOME="$MINS/.helm/config"
export HELM_DATA_HOME="$MINS/.helm/data"

# pip 캐시도 ~/mins 안으로
export PIP_CACHE_DIR="$MINS/.cache/pip"

# 레포 venv (팀 공용, Python 3.13)
export AIOPS_VENV="$MINS/aiops-capstone/.venv"

# GitHub 읽기 전용 deploy key (known_hosts 도 ~/mins 안의 것만 사용)
export AIOPS_GIT_SSH="ssh -i $MINS/.ssh/aiops_deploy -o IdentitiesOnly=yes -o UserKnownHostsFile=$MINS/.ssh/known_hosts"

# 에이전트 MCP 서버는 127.0.0.1 에만 (코드 기본값이 0.0.0.0 이라 꼭 필요)
# (Metric·Log·RCA 는 코드 기본값도 127.0.0.1, Trace 는 --host 인자 기본 127.0.0.1)
# Knowledge 는 코드 기본값이 아직 0.0.0.0 → KNOWLEDGE_HOST 로 막아 둠 (담당 팀원 수정 전까지 유지)
export METRIC_HOST=127.0.0.1 LOG_HOST=127.0.0.1 KNOWLEDGE_HOST=127.0.0.1 RCA_HOST=127.0.0.1
# RCA 가 kubectl 을 보낼 네임스페이스 (코드 기본값 default)
export RCA_NAMESPACE=train-ticket

# 안전 확인: 현재 kubectl 대상 표시
if [ "${KUBECONFIG}" != "$MINS/.kube/config" ]; then echo "[env.sh] 경고: KUBECONFIG 가 우리 것이 아님" >&2; fi
