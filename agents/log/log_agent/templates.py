"""Drain3 로 로그 한 줄을 템플릿 번호(T0042)로 바꾼다."""
from __future__ import annotations

import re
from pathlib import Path

from drain3 import TemplateMiner
from drain3.file_persistence import FilePersistence
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig

_LEVEL = re.compile(r"\b(FATAL|ERROR|WARN(?:ING)?|INFO|DEBUG|TRACE)\b", re.IGNORECASE)
ERROR_LEVELS = {"ERROR", "FATAL"}

# 바뀌는 값은 가려야 같은 템플릿으로 묶인다. 위에서부터 적용.
_MASKS = [
    (r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b", "UUID"),
    (r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?Z?", "TIME"),
    (r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b", "IP"),
    (r"\b0x[0-9a-fA-F]+\b", "HEX"),
    (r"\b[0-9a-f]{16,}\b", "ID"),
    (r"(?<![A-Za-z])-?\d+(?:\.\d+)?(?![A-Za-z])", "NUM"),
]


# Spring Boot 기본 형식 "2024-01-25 15:56:22.369  INFO 1 --- [io-8080-exec-7] c.x.OrderServiceImpl : 메시지"
# 앞머리(시각·레벨·PID·스레드)가 토큰 대부분을 차지하면 Drain3 가 서로 다른 메시지를 한 템플릿으로 묶는다 → 로거 + 메시지만 남긴다.
_SPRING = re.compile(r"^\S+[ T]\S+\s+[A-Z]+\s+\d+\s+---\s+\[[^\]]*\]\s+(\S+)\s*:\s?(.*)$")


MAX_TOKENS = 15  # ponytail: 앞 15토큰만 본다. 뒤에 붙는 객체 덤프(Response(...), [..])는 길이가 매번 달라 템플릿이 쪼개짐. 의미가 뒤에 있는 로그가 보이면 늘리기


def normalize(line: str) -> str:
    m = _SPRING.match(line)
    text = f"{m.group(1).rsplit('.', 1)[-1]}: {m.group(2)}" if m else line
    return " ".join(text.split()[:MAX_TOKENS])


def level_of(line: str) -> str | None:
    m = _LEVEL.search(line)
    if not m:
        return None
    lv = m.group(1).upper()
    return "WARN" if lv == "WARNING" else lv


class TemplateBook:
    def __init__(self, state_path: str | Path | None = None):
        config = TemplateMinerConfig()
        config.profiling_enabled = False
        config.masking_instructions = [MaskingInstruction(p, m) for p, m in _MASKS]
        persistence = None
        if state_path:
            Path(state_path).parent.mkdir(parents=True, exist_ok=True)
            persistence = FilePersistence(str(state_path))
        self.miner = TemplateMiner(persistence, config)

    @staticmethod
    def template_id(cluster_id: int) -> str:
        return f"T{cluster_id:04d}"

    def add(self, line: str) -> str:
        return self.template_id(self.miner.add_log_message(normalize(line))["cluster_id"])

    def text(self, template_id: str) -> str | None:
        try:
            cid = int(template_id.lstrip("T"))
        except ValueError:
            return None
        for c in self.miner.drain.clusters:
            if c.cluster_id == cid:
                return c.get_template()
        return None
