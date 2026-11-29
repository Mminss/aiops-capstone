"""Service window selection and backwards-compatible frozen baseline bundles."""

from dataclasses import dataclass
import json
from pathlib import Path
import yaml

from .baseline import BaselineSettings, load_baseline_settings


@dataclass(frozen=True)
class BaselineGroup:
    window_s: int
    services: tuple[str, ...]
    settings: BaselineSettings


def service_windows(services, default, overrides=()):
    result = dict.fromkeys(services, default)
    for value in overrides:
        try:
            name, raw = value.split("=", 1)
            seconds = int(raw)
        except (ValueError, AttributeError) as exc:
            raise ValueError("service-window must be SERVICE=SECONDS") from exc
        if name not in result:
            raise ValueError("service-window service must be included in --services")
        if not 5 <= seconds <= 300 or seconds % 5:
            raise ValueError("service-window must be a multiple of 5, between 5 and 300")
        result[name] = seconds
    return result


def save_groups(path, groups):
    if len(groups) == 1:
        payload = groups[0].settings.model_dump(mode="json")
    else:
        payload = {"format": "trace_live_baselines_v2", "groups": [
            {"window_s": g.window_s, "services": list(g.services),
             "settings": g.settings.model_dump(mode="json")} for g in groups
        ]}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def load_groups(path, windows):
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(raw, dict) and raw.get("format") == "trace_live_baselines_v2":
        try:
            groups = [BaselineGroup(row["window_s"], tuple(row["services"]),
                                    BaselineSettings.model_validate(row["settings"]))
                      for row in raw["groups"]]
        except (KeyError, TypeError) as exc:
            raise ValueError("Invalid baseline bundle") from exc
    else:
        if len(set(windows.values())) != 1:
            raise ValueError("Separate service windows need a newly calibrated baseline bundle")
        groups = [BaselineGroup(next(iter(windows.values())), tuple(windows),
                                load_baseline_settings(path))]
    selected = []
    for width in sorted(set(windows.values())):
        services = tuple(s for s, value in windows.items() if value == width)
        matches = [g for g in groups if g.window_s == width and set(services) <= set(g.services)]
        if len(matches) != 1:
            raise ValueError("Missing or conflicting baseline for service window: " + str(width))
        settings = matches[0].settings
        if settings.version.startswith("tempo-normal-") and not settings.version.endswith(f"-w{width}"):
            raise ValueError("기준선 작성 때와 분석 window-s가 다릅니다")
        ready = {b.callee for b in settings.baselines if b.baseline_ready}
        if set(services) - ready:
            raise ValueError("사용 가능한 기준선이 없는 서비스: " + ", ".join(sorted(set(services) - ready)))
        selected.append(BaselineGroup(width, services, settings))
    return selected
