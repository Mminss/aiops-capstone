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


# 증상이 아닌 줄. 11/26 INC-004: route 지연 때 OTel 자바 에이전트가 collector 로 span 을 보내다 실패한 로그
# ("[otel.javaagent …] … Failed to export" 뒤 "java.io.InterruptedIOException: timeout") 가 EV-10(타임아웃)으로 세져
# downstream_dependency 근거가 됐고, 그 스택 줄("at <*>" 91회, "Caused by:", "... N more")도 줄마다 따로 템플릿이 됐다.
_OTEL = re.compile(r"otel\.javaagent|otel-collector|io\.opentelemetry", re.IGNORECASE)
_FRAME = re.compile(r"^\s*(?:at\s+\S|\.\.\.\s*\d+\s+more\b)")      # 스택 프레임: 정보가 없어 늘 버림
_EXC_TAIL = re.compile(r"^\s*(?:Caused by:|Suppressed:)|^\s*[\w$]+(?:\.[\w$]+)+(?:Exception|Error|Throwable)\b")  # 예외 이어지는 줄


def drop_noise(lines: list) -> list:
    """(시각, 줄) 목록에서 빈 줄 · OTel 에이전트 줄 · 그 뒤에 이어진 예외 줄 · 스택 프레임을 뺀다.
    예외 이어지는 줄(예외 이름 · Caused by)은 예외를 가질 수 있는 마지막 머리 줄(OTel 줄 또는 WARN 이상 줄)이 OTel 일 때만 뺀다
    — 앱 예외의 원인 줄은 남긴다. 사이에 끼는 INFO·DEBUG 줄(다른 스레드)은 상태를 바꾸지 않는다.
    ponytail: 예외 주인을 마지막 WARN 이상 머리 줄로 짐작. 파드 여러 개의 예외가 같은 순간에 섞이면 몇 줄 틀릴 수 있음."""
    out, in_otel = [], False
    for item in lines:
        line = item[1]
        if not line.strip() or _FRAME.match(line):   # 빈 줄: 11/29 INC-004 증거에 T0021 "" 4회로 들어감 (#54)
            continue
        if _EXC_TAIL.match(line):
            if not in_otel:
                out.append(item)
            continue
        if _OTEL.search(line):
            in_otel = True
            continue
        if level_of(line) in ("WARN", "ERROR", "FATAL"):
            in_otel = False
        out.append(item)
    return out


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
