"""search_cases 결과 → RCA LLM 입력용 정리본 (context.brief · context.sources). LLM 을 부르지 않는다.

11/29 RCA 와 합의: Knowledge 는 LLM 으로 요약하지 않는다 (RCA 호출 제한 5초 안에 LLM 응답 4~7초가 안 들어가고,
요약을 RCA LLM 이 또 읽으면 원본에 없는 말을 확인할 수 없고, 공용 서버라 키 보관 문제도 있다).
대신 출처가 남는 정리만 한다. 같은 입력이면 항상 같은 결과다.
1. 사례 한 줄 = "증상 → 원인 → 조치 → 결과" (evidence detail 과 같은 글).
2. 결론(원인 · 조치 · 결과 · 검증 상태)이 같은 사례는 한 줄로 합친다 ("INC-a 외 1건"). evidence[] 는 그대로 3건이다.
3. 순서: validated 사례 → 미검증 사례, 사이사이 런북 (사례1, 런북1, 사례2, …). RCA 원인 판단은 validated 만 쓴다.
4. 토큰 예산 안에서 앞에서부터 넣는다. 하나라도 넘으면 그 뒤는 모두 뺀다 (낮은 순위가 끼어들지 않게).
5. 라벨([사례1] · [런북1]) → 원본 ID 를 sources 로 준다. 사례는 evidence id(kn-ev-N, RCA 가 evidence_refs 로 다시 보냄),
   런북은 chunk_id. 원문 안의 [ ] 는 ( ) 로 바꿔 라벨을 흉내 내지 못하게 한다.
원인별 건수 같은 집계는 넣지 않는다. 다수결처럼 읽혀 판단 재료가 되지 않게 출처 라벨만 남긴다.
"""
from __future__ import annotations

import math
import re
from typing import Any

BUDGET_TOKENS = 1500   # 사례 3 + 런북 2 가 보통 1000 토큰 안쪽. RCA 설명 · 보고서 프롬프트에 붙는 몫
SYMPTOM_CHARS = 80     # 사례 증상 (RCA query 그대로 저장돼 길 수 있다)
RUNBOOK_CHARS = 400    # 런북 조각 본문

OUTCOME = {1: "성공", 0: "효과 없음", -1: "악화"}
BULLET = re.compile(r"^\s*(?:[-*]|\d+\.)\s+")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
HANGUL = re.compile(r"[가-힣]")
SENTENCE_END = re.compile(r"[.!?。](?=\s)|다\.(?=\s)")


def estimate_tokens(text: str) -> int:
    """토큰 수 어림값: 한글 음절 1개 = 1토큰, 그 밖의 공백 아닌 문자 3개 = 1토큰."""
    hangul = len(HANGUL.findall(text))
    other = len(re.sub(r"\s", "", text)) - hangul
    return hangul + math.ceil(other / 3)


def safe(text: Any) -> str:
    """원문을 한 줄 데이터로: 제어 문자 제거, 공백 정리, [ ] → ( )."""
    text = CONTROL.sub(" ", str(text if text is not None else ""))
    return " ".join(text.replace("[", "(").replace("]", ")").split())


def clip(text: str, limit: int) -> str:
    """limit 글자 안으로. 넘으면 문장 끝 → 단어 경계 → 글자 순으로 자를 곳을 찾고 … 를 붙인다."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    ends = [m.end() for m in SENTENCE_END.finditer(cut + " ") if m.end() > limit // 2]
    if ends:
        cut = cut[: ends[-1]]
    elif " " in cut[limit // 2:]:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,·") + "…"


def case_line(past_incident_id: Any, symptom: Any, data: dict[str, Any]) -> str:
    """사례 한 줄 "유사 사례 INC-x: 증상 → 원인 → 조치 → 결과". evidence detail 로도 쓴다."""
    outcome = OUTCOME.get(data.get("outcome"), safe(data.get("outcome")))
    recovery = data.get("recovery_s")
    result = f"{outcome}({recovery:g}초 회복)" if isinstance(recovery, (int, float)) else outcome
    seen = clip(safe(symptom), SYMPTOM_CHARS) or "증상 기록 없음"
    return (f"유사 사례 {safe(past_incident_id)}: {seen} → {safe(data.get('cause'))} → "
            f"{safe(data.get('action_id'))} → {result}")


def flatten(text: str) -> str:
    """런북 조각 본문을 한 줄로: 머리줄(문서 > 절) · 코드 울타리 · 목록 기호를 걷어내고,
    마크다운 표는 머리 행과 구분선을 빼고 행마다 "첫 칸: 나머지;"로 바꾼다."""
    lines = text.splitlines()
    if lines and " > " in lines[0]:
        lines = lines[1:]
    out: list[str] = []
    in_table = False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("```"):
            in_table = False
            continue
        if line.startswith("|"):
            cells = [cell.strip() for cell in line.strip("|").split("|") if cell.strip()]
            if all(set(cell) <= set("-: ") for cell in cells):
                continue
            if not in_table:
                in_table = True
                continue
            out.append(f"{cells[0]}: {', '.join(cells[1:])};" if len(cells) > 1 else f"{cells[0]};" if cells else "")
            continue
        in_table = False
        out.append(BULLET.sub("", line))
    return " ".join(part for part in out if part)


def runbook_line(chunk: dict[str, Any]) -> str:
    meta = [f"{safe(chunk.get('title'))} > {safe(chunk.get('section'))}"]
    if chunk.get("actions"):
        meta.append("조치 " + ", ".join(safe(a) for a in chunk["actions"]))
    return " · ".join(meta) + ": " + clip(safe(flatten(chunk.get("text") or "")), RUNBOOK_CHARS)


def case_rows(evidence: list[dict[str, Any]]) -> list[tuple[list[str], str]]:
    """(evidence id 들, 본문) — 결론이 같은 사례를 합치고 validated 를 앞으로 (안정 정렬이라 검색 순위 유지)."""
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for item in evidence:
        data = item["data"]
        key = (data.get("cause"), data.get("action_id"), data.get("outcome"), data.get("validation_status"))
        groups.setdefault(key, []).append(item)
    ordered = sorted(groups.values(), key=lambda g: g[0]["data"].get("validation_status") != "validated")
    rows = []
    for group in ordered:
        first = group[0]
        body = safe(first["detail"])
        if len(group) > 1:
            body += f" (같은 결론 {', '.join(safe(i['data'].get('past_incident_id')) for i in group[1:])})"
        body += f" · {safe(first['data'].get('validation_status'))}"
        rows.append(([item["id"] for item in group], body))
    return rows


def build(evidence: list[dict[str, Any]], runbooks: list[dict[str, Any]],
          budget: int = BUDGET_TOKENS) -> tuple[str, dict[str, list[str]]]:
    """evidence(EV-15 사례) · context.runbooks → (정리본 글, 라벨 → 원본 ID). 찾은 게 없으면 ("", {})."""
    cases = [("사례", ids, body) for ids, body in case_rows(evidence)]
    books = [("런북", [safe(c.get("chunk_id"))], runbook_line(c)) for c in runbooks]
    rows = [row for i in range(max(len(cases), len(books))) for row in (cases[i:i + 1] + books[i:i + 1])]
    lines: list[str] = []
    sources: dict[str, list[str]] = {}
    counts = {"사례": 0, "런북": 0}
    for kind, ids, body in rows:
        label = f"[{kind}{counts[kind] + 1}]"
        line = f"{label} {body}"
        if estimate_tokens("\n".join(lines + [line])) > budget:
            break
        lines.append(line)
        sources[label] = ids
        counts[kind] += 1
    return "\n".join(lines), sources
