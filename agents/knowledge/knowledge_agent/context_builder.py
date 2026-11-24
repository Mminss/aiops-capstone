"""Context Builder (구현 9단계): search_cases 결과 + 현재 장애 → LLM 입력.

구현 계획 7단계(Top-k · Filtering · Token Budget)와 멘토 지적("입력은 상위 3~5개 조각, 핵심만")을 따른다.
걸러내기(서비스 · 버전 · validated · 중복 · 유사도 기준값)는 search_cases(8단계)가 이미 했다. 여기서는
1. 같은 결론의 사례를 한 줄로 합친다 (원인 · 조치 · 결과 · 검증 상태가 같으면 "INC-a 외 1건").
2. 순서를 정한다: validated 사례 → 미검증 사례, 그 사이에 런북을 번갈아 (사례1, 런북1, 사례2, 런북2, …).
   RCA 가 원인 판단에 쓰는 건 validated 사례뿐이라 미검증 사례는 뒤로 보내고 표시한다.
3. 토큰 예산 안에서 앞에서부터 넣는다. 하나라도 예산을 넘으면 그 뒤는 모두 뺀다 (낮은 순위가 높은 순위를
   제치고 들어가는 일이 없다). 뺀 것은 이유와 함께 dropped 에 남긴다.
4. 항목마다 라벨([사례1], [런북1])을 붙이고 라벨 → 원본 ID 를 돌려준다. 10단계 LLM 이 라벨로 출처를 대면
   unknown_labels() 로 없는 라벨을 지어냈는지 검사한다. 원문 안의 대괄호는 () 로 바꿔 라벨을 흉내 내지 못하게 한다.
5. 근거 분포(사례 원인별 건수, 런북이 다루는 원인)를 한 줄로 앞에 둔다. 근거끼리 엇갈리는지 바로 보이게.

LLM 을 부르지 않는다. 같은 입력이면 항상 같은 결과다.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any, Callable

BUDGET_TOKENS = 3000   # 구현 계획 초기값 "전체 Context 약 3~4k tokens" 의 아래쪽 (1차 실험값)
MAX_ITEMS = 5          # 사례 + 런북 (멘토: 상위 3~5개)
QUERY_CHARS = 400      # RCA query 는 증거 detail 을 이어 붙여 길 수 있다
RUNBOOK_CHARS = 400    # 런북 조각 본문 상한 (조각 평균 150자, 긴 절만 잘림)

OUTCOME = {1: "성공", 0: "효과 없음", -1: "악화"}
BULLET = re.compile(r"^\s*(?:[-*]|\d+\.)\s+")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
HANGUL = re.compile(r"[가-힣]")
LABEL = re.compile(r"\[(?:사례|런북)\d+\]")
SENTENCE_END = re.compile(r"[.!?。](?=\s)|다\.(?=\s)")

TokenCounter = Callable[[str], int]


def estimate_tokens(text: str) -> int:
    """LLM 토큰 수 어림값. 한글 음절 1개 = 1토큰, 그 밖의 공백 아닌 문자 3개 = 1토큰.

    다국어 토크나이저는 한글 음절 하나를 대개 1토큰 안팎으로 자른다. 공급자가 정해지지 않아 어림값을 쓰고,
    10단계에서 실제 토크나이저를 counter 로 넘긴다.
    """
    hangul = len(HANGUL.findall(text))
    other = len(re.sub(r"\s", "", text)) - hangul
    return hangul + math.ceil(other / 3)


def safe(text: Any) -> str:
    """원문을 한 줄 데이터로: 제어 문자 제거, 공백 정리, [ ] → ( ) (라벨 흉내 방지)."""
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


def table_row(cells: list[str]) -> str:
    """표 한 행 → "첫 칸: 나머지 칸, …;" (예: "A11 롤백: 되돌릴 수 있음, L2 이상;")."""
    cells = [cell for cell in cells if cell]
    if not cells:
        return ""
    return f"{cells[0]}: {', '.join(cells[1:])};" if len(cells) > 1 else f"{cells[0]};"


def flatten(text: str) -> str:
    """런북 조각 본문을 한 줄로: 머리줄(문서 제목 > 절) · 코드 울타리 · 목록 기호를 걷어내고,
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
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if all(set(cell) <= set("-: ") for cell in cells):   # |---|---| 구분선
                continue
            if not in_table:                                   # 표의 첫 행 = 머리 행
                in_table = True
                continue
            out.append(table_row(cells))
            continue
        in_table = False
        out.append(BULLET.sub("", line))
    return " ".join(part for part in out if part)


@dataclass(frozen=True)
class ContextItem:
    label: str                 # [사례1] 의 사례1
    kind: str                  # case | runbook
    sources: tuple[str, ...]   # past_incident_id 들 (합친 사례) 또는 chunk_id
    causes: tuple[str, ...]
    validated: bool | None     # 사례만 (런북은 None)
    line: str
    tokens: int


@dataclass(frozen=True)
class Dropped:
    kind: str
    sources: tuple[str, ...]
    reason: str                # budget | max_items


@dataclass(frozen=True)
class LlmContext:
    text: str
    items: tuple[ContextItem, ...]
    dropped: tuple[Dropped, ...]
    tokens: int                # text 전체 (counter 기준)
    budget: int

    @property
    def sources(self) -> dict[str, list[str]]:
        """라벨 → 원본 ID (넣은 순서)."""
        return {item.label: list(item.sources) for item in self.items}

    def unknown_labels(self, answer: str) -> list[str]:
        """LLM 답에 나온 라벨 중 이 context 에 없는 것 (지어낸 출처)."""
        known = {f"[{label}]" for label in self.sources}
        return sorted({label for label in LABEL.findall(answer) if label not in known})

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "sources": self.sources}


# ---------- 재료 만들기 ----------

def merge_cases(cases: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """같은 결론(원인 · 조치 · 결과 · 검증 상태)의 사례를 묶는다. 묶음 순서 = 묶음 안 첫 사례의 검색 순위."""
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for data in cases:
        key = (data.get("cause"), data.get("action_id"), data.get("outcome"), data.get("validation_status"))
        groups.setdefault(key, []).append(data)
    return list(groups.values())


def case_text(group: list[dict[str, Any]]) -> str:
    """사례 묶음 한 줄 (라벨 뒤): ID · 검증 상태 · 원인(기각) · 조치 결과 · 회복 시간 · 버전 일치."""
    first = group[0]
    ids = safe(first.get("past_incident_id")) + (f" 외 {len(group) - 1}건" if len(group) > 1 else "")
    refuted = sorted({cause for data in group for cause in data.get("refuted_causes") or []})
    cause = f"원인 {safe(first.get('cause'))}" + (f" (기각 {', '.join(refuted)})" if refuted else "")
    outcome = OUTCOME.get(first.get("outcome"), safe(first.get("outcome")))
    parts = [ids, safe(first.get("validation_status")), cause, f"조치 {safe(first.get('action_id'))} {outcome}"]
    recovery = sorted(float(data["recovery_s"]) for data in group if data.get("recovery_s") is not None)
    if recovery:
        span = f"{recovery[0]:g}" if recovery[0] == recovery[-1] else f"{recovery[0]:g}~{recovery[-1]:g}"
        parts.append(f"회복 {span}초")
    matched = sorted({name for data in group for name, ok in (data.get("context_match") or {}).items() if ok})
    parts += [f"{name} 일치" for name in matched]
    return " · ".join(parts)


def runbook_text(chunk: dict[str, Any]) -> str:
    """런북 조각 한 줄 (라벨 뒤): 문서 > 절 · 원인 · 조치: 본문."""
    meta = [f"{safe(chunk.get('title'))} > {safe(chunk.get('section'))}"]
    if chunk.get("causes"):
        meta.append("원인 " + ", ".join(safe(c) for c in chunk["causes"]))
    if chunk.get("actions"):
        meta.append("조치 " + ", ".join(safe(a) for a in chunk["actions"]))
    return " · ".join(meta) + ": " + clip(safe(flatten(chunk.get("text") or "")), RUNBOOK_CHARS)


def candidates(card: dict[str, Any]) -> list[tuple[str, tuple[str, ...], tuple[str, ...], bool | None, str]]:
    """(kind, 원본 ID들, 원인들, validated, 본문) 을 우선순위대로."""
    cases = [item["data"] for item in card.get("evidence") or [] if item.get("ev_code") == "EV-15"]
    groups = merge_cases(cases)
    groups.sort(key=lambda g: g[0].get("validation_status") != "validated")  # 안정 정렬: 검증된 것 먼저, 순위 유지
    case_rows = [("case", tuple(safe(d.get("past_incident_id")) for d in g), (safe(g[0].get("cause")),),
                  g[0].get("validation_status") == "validated", case_text(g)) for g in groups]
    runbooks = (card.get("context") or {}).get("runbooks") or []
    runbook_rows = [("runbook", (safe(c.get("chunk_id")),), tuple(safe(x) for x in c.get("causes") or []), None,
                     runbook_text(c)) for c in runbooks]
    ordered = []
    for i in range(max(len(case_rows), len(runbook_rows))):
        ordered += [rows[i] for rows in (case_rows, runbook_rows) if i < len(rows)]
    return ordered


def header(card: dict[str, Any], query: str, version: str | None, config_version: str | None) -> list[str]:
    lines = ["[현재 장애]"]
    if card.get("incident_id"):
        lines.append(f"장애 ID: {safe(card['incident_id'])}")
    lines.append(f"서비스: {safe(card.get('service')) or '미상'}")
    versions = [f"버전 {safe(version)}" if version else "", f"설정 버전 {safe(config_version)}" if config_version else ""]
    if any(versions):
        lines.append(" · ".join(v for v in versions if v))
    lines.append(f"증상: {clip(safe(query), QUERY_CHARS)}")
    return lines


def distribution(items: list[ContextItem]) -> str:
    """근거 분포 한 줄. 사례는 원인별 건수(합친 사례 포함), 런북은 다루는 원인."""
    case_causes = Counter()
    for item in items:
        if item.kind == "case":
            case_causes[item.causes[0]] += len(item.sources)
    runbook_causes = sorted({c for item in items if item.kind == "runbook" for c in item.causes})
    left = ", ".join(f"{cause} {n}건" for cause, n in case_causes.most_common()) or "없음"
    return f"근거 분포: 사례 원인 {left} | 런북 원인 {', '.join(runbook_causes) or '없음'}"


# ---------- 조립 ----------

def build_context(card: dict[str, Any], query: str, *, version: str | None = None,
                  config_version: str | None = None, budget: int = BUDGET_TOKENS,
                  max_items: int = MAX_ITEMS, counter: TokenCounter = estimate_tokens) -> LlmContext:
    """search_cases 응답 카드 + 원래 요청(query · version · config_version) → LLM 입력.

    머리(현재 장애)와 근거 분포는 항상 넣는다. 항목은 우선순위대로 예산 안에 들어가는 데까지.
    """
    head = header(card, query, version, config_version)
    rows = candidates(card)
    counts = Counter()
    picked: list[ContextItem] = []
    dropped: list[Dropped] = []
    for kind, sources, causes, validated, body in rows:
        if dropped:                                        # 앞에서 하나라도 뺐으면 뒤는 모두 뺀다
            dropped.append(Dropped(kind, sources, dropped[-1].reason))
            continue
        if len(picked) >= max_items:
            dropped.append(Dropped(kind, sources, "max_items"))
            continue
        label = f"{'사례' if kind == 'case' else '런북'}{counts[kind] + 1}"
        line = f"[{label}] {body}"
        item = ContextItem(label, kind, sources, causes, validated, line, counter(line))
        if counter(render(head, picked + [item])) > budget:
            dropped.append(Dropped(kind, sources, "budget"))
            continue
        picked.append(item)
        counts[kind] += 1
    text = render(head, picked)
    return LlmContext(text, tuple(picked), tuple(dropped), counter(text), budget)


def render(head: list[str], items: list[ContextItem]) -> str:
    cases = sum(len(item.sources) for item in items if item.kind == "case")
    runbooks = sum(item.kind == "runbook" for item in items)
    body = [f"[참고 자료] 과거 사례 {cases}건 · 런북 조각 {runbooks}개", distribution(items), *(i.line for i in items)]
    if not items:
        body = ["[참고 자료] 찾은 사례와 런북 없음"]
    return "\n".join(head + [""] + body)
