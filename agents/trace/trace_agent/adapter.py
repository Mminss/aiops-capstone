"""샘플 JSON의 Backend 필드를 CommonSpan으로 변환한다."""

import json
from pathlib import Path

from pydantic import ValidationError

from .span import CommonSpan


class MockTraceAdapter:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load_spans(self) -> list[CommonSpan]:
        payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, list):
            raise ValueError("샘플 JSON의 최상위 값은 배열이어야 합니다")

        spans = []
        for position, item in enumerate(payload, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"{position}번째 Span은 객체여야 합니다")
            if "service" in item or "start_ts" in item:
                raise ValueError(
                    f"{position}번째 Span은 service_name/start_time 형식을 사용해야 합니다"
                )

            data = item.copy()
            try:
                data["service"] = data.pop("service_name")
                data["start_ts"] = data.pop("start_time")
                spans.append(CommonSpan.model_validate(data))
            except (KeyError, ValidationError) as exc:
                raise ValueError(f"{position}번째 Span 입력 오류: {exc}") from exc

        return spans