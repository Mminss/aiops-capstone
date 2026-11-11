"""RCA 알고리즘 ① 품질 단계 판정
다중 창 번 레이트(Google SRE) + 예측 + 히스테리시스.

- 기준값은 모두 CONFIG로 빼 두었다. 실험(AIOpsLab 장애 주입)으로 조정하는 파라미터다.
- 이 모듈은 LLM을 쓰지 않는다. 같은 입력이면 항상 같은 결과.
"""
from dataclasses import dataclass, field

CONFIG = {
    # (창, 기준 배수, 단계) — 위에서부터 먼저 걸리는 것
    "burn": [("1h", 14.4, 3), ("6h", 6.0, 2), ("3d", 1.0, 1)],
    "forecast_prob": 0.6,        # 예측 확률 기준 (제안값)
    "l2_horizon_min": 10,        # 10분 안 위반 예측 → Level 2
    "l1_horizon_min": 20,        # 20분 안 위반 예측 → Level 1
    "log_max_level": 1,          # Log 패턴 예측은 Level 1까지 (팀 합의 대기)
    "down_confirm": 2,           # 단계를 내리려면 연속으로 낮게 나와야 하는 횟수
}


@dataclass
class Judgement:
    level: int          # 최종 단계 (히스테리시스 적용 후)
    raw: int            # 이번 계산값 = max(현재, 예측)
    current: int
    forecast: int
    reasons: list = field(default_factory=list)


def current_level(burn_rate: dict, no_response: bool, cfg=CONFIG):
    """실측: Metric 번 레이트 원값과 응답 여부."""
    if no_response:
        return 4, ["Metric 응답 없음 → 4"]
    for window, limit, lvl in cfg["burn"]:
        v = burn_rate.get(window)
        if v is not None and v >= limit:
            return lvl, [f"{window} 번 레이트 {v} ≥ {limit} → {lvl}"]
    return 0, ["모든 창 기준 미만 → 0"]


def forecast_level(forecasts: list, cfg=CONFIG):
    """예측: Level 1·2까지만 만든다 (3·4는 실측으로만)."""
    best, reasons = 0, []
    for f in forecasts:
        src, h, p = f["source"], f["horizon_min"], f["probability"]
        if src == "trace":                 # Trace 자원 예측은 단계 판정에 쓰지 않음
            continue
        if p < cfg["forecast_prob"]:
            continue
        if h <= cfg["l2_horizon_min"]:
            lvl = 2
        elif h <= cfg["l1_horizon_min"]:
            lvl = 1
        else:
            continue
        if src == "log":
            lvl = min(lvl, cfg["log_max_level"])
        if lvl > best:
            best, reasons = lvl, [f"{src} {h}분 안 확률 {p} ≥ {cfg['forecast_prob']} → {lvl}"]
    return best, reasons


class LevelJudge:
    """서비스마다 하나. 직전 최종 단계와 '낮게 나온 횟수'를 기억한다."""

    def __init__(self, cfg=CONFIG):
        self.cfg = cfg
        self.level = 0
        self._lower = []   # 최종 단계보다 낮게 나온 raw 값들 (연속)

    def judge(self, current: dict, forecasts: list) -> Judgement:
        cur, r1 = current_level(current.get("burn_rate", {}), current.get("no_response", False), self.cfg)
        fc, r2 = forecast_level(forecasts, self.cfg)
        raw = max(cur, fc)
        reasons = r1 + r2
        if raw >= self.level:                      # 올릴 때(또는 같을 때)는 즉시
            self.level, self._lower = raw, []
        else:                                      # 내릴 때는 연속 확인
            self._lower.append(raw)
            if len(self._lower) >= self.cfg["down_confirm"]:
                self.level = max(self._lower)      # 연속 구간 중 가장 높은 값까지만 내림
                self._lower = []
                reasons.append(f"{self.cfg['down_confirm']}회 연속 낮음 → {self.level}로 내림")
            else:
                reasons.append(f"낮게 나왔지만 유지 ({len(self._lower)}/{self.cfg['down_confirm']})")
        return Judgement(self.level, raw, cur, fc, reasons)
