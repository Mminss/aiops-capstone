#!/bin/bash
# 팀원용 상시 port-forward (127.0.0.1 전용). 끊기면 3초 뒤 다시 붙는다.
#   bash ~/mins/aiops-infra/port-forward.sh start   # tmux 세션 pf 생성 (창 3개)
#   bash ~/mins/aiops-infra/port-forward.sh stop    # 세션 종료
#   tmux attach -t pf                               # 상태 보기 (빠져나오기: Ctrl-b d)
# 팀원은 SSH 터널로 접속: ssh -p <포트> -L 19090:127.0.0.1:19090 -L 13100:127.0.0.1:13100 -L 13200:127.0.0.1:13200 <계정>@<서버>
set -u
ENV=${MINS_ENV:-$HOME/mins/env.sh}
SELF=$(readlink -f "$0")

loop() {  # loop <svc> <로컬포트> <원격포트>
  source "$ENV"
  while true; do
    echo "$(date '+%F %T') 연결: 127.0.0.1:$2 → monitoring/svc/$1:$3"
    kubectl --context kind-aiops-mins -n monitoring port-forward --address 127.0.0.1 "svc/$1" "$2:$3"
    echo "$(date '+%F %T') 끊김 (종료 코드 $?). 3초 뒤 재연결"; sleep 3
  done
}

case "${1:-}" in
  start)
    tmux has-session -t pf 2>/dev/null && { echo "tmux 세션 pf 가 이미 있음"; exit 1; }
    tmux new-session -d -s pf -n prometheus "bash '$SELF' loop prometheus-server 19090 80"
    tmux new-window  -t pf -n loki          "bash '$SELF' loop loki 13100 3100"
    tmux new-window  -t pf -n tempo         "bash '$SELF' loop tempo 13200 3200"
    tmux ls | grep '^pf:' ;;
  stop) tmux kill-session -t pf ;;
  loop) shift; loop "$@" ;;
  *) echo "사용: $0 start|stop"; exit 1 ;;
esac
