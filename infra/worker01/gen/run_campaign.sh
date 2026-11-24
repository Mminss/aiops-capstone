#!/bin/bash
# 여러 실행을 차례로 (몇 시간). 실행마다 시작 전에 디스크 여유 확인 (MIN_FREE_GB, 기본 50GB 아래면 중단). tmux 세션 exp 에서 돌린다:
#   tmux new -d -s exp "bash ~/mins/aiops-infra/gen/run_campaign.sh 2>&1 | tee -a ~/mins/data/campaign.log"
# 첫 번째는 장애 없는 정상 구간(NORMAL_FIRST_MIN, 기본 180분 = 3시간). 0 이면 건너뜀.
# 실행 사이 쉬는 시간(COOLDOWN_MIN, 기본 10분): 장애 흔적(메모리 해제, 재시작 등)이 가라앉게.
# 다음 실행의 정상 구간(기본 60분)이 그 뒤에 따로 있으므로 쉬는 구간은 데이터에 넣지 않음.
set -u
source ~/mins/env.sh
NORMAL_FIRST_MIN=${NORMAL_FIRST_MIN:-180}
COOLDOWN_MIN=${COOLDOWN_MIN:-10}
RUNS=${RUNS:-"ts-order-service:mem ts-route-service:cpu ts-train-service:delay ts-travel-service:traffic ts-auth-service:mem"}
GEN=~/mins/aiops-infra/gen
MIN_FREE_GB=${MIN_FREE_GB:-50}

disk_ok() {  # 실행 시작 전마다: ~ 가 있는 디스크 여유가 MIN_FREE_GB 아래면 이유를 남기고 캠페인 종료
  local free=$(df -BG --output=avail ~ | tail -1 | tr -dc 0-9)
  if [ "$free" -lt "$MIN_FREE_GB" ]; then
    echo "!!! $(date '+%F %T') 디스크 여유 ${free}GB < ${MIN_FREE_GB}GB → 캠페인 중단 (다음 실행: $1)"
    exit 1
  fi
  echo "--- 디스크 여유 ${free}GB"
}

if [ "$NORMAL_FIRST_MIN" != 0 ]; then
  disk_ok "정상 전용"
  echo "=== $(date '+%F %T') 정상 전용 ${NORMAL_FIRST_MIN}분"
  python3 -I $GEN/run_experiment.py --fault none --normal-min "$NORMAL_FIRST_MIN" || echo "!!! 실패: 정상 전용"
fi
for r in $RUNS; do
  svc=${r%%:*}; fault=${r##*:}
  disk_ok "$svc $fault"
  echo "=== $(date '+%F %T') $svc $fault"
  python3 -I $GEN/run_experiment.py --svc "$svc" --fault "$fault" || echo "!!! 실패: $svc $fault"
  kubectl -n train-ticket rollout status deploy/"$svc" --timeout=15m
  echo "--- 쉬는 중 ${COOLDOWN_MIN}분"; sleep $((COOLDOWN_MIN * 60))
done
echo "=== $(date '+%F %T') 캠페인 끝"
