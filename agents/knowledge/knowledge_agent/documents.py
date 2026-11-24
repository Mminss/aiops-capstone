"""시드 문서(런북·정책) 전처리: front matter 검사 → 본문 정리 → ## 절 단위로 나누기.

청크·임베딩(6단계)은 여기서 나온 Section 을 입력으로 쓴다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .agent import CAUSES

DOCS_DIR = Path(__file__).resolve().parent.parent / "docs" / "runbooks"
DOC_TYPES = {"runbook_cause", "runbook_action", "policy"}
ACTION_ID = re.compile(r"^A\d{1,2}$")
EV_CODE = re.compile(r"^EV-\d{2}$")
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)
SECTION = re.compile(r"^## +(.+)$", re.M)


class DocumentError(ValueError):
    """문서 형식 오류. 어느 파일의 어느 키가 틀렸는지 메시지에 넣는다."""


@dataclass
class Document:
    doc_id: str
    doc_type: str
    title: str
    path: str
    body: str
    causes: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    ev_codes: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)  # front matter 전체 (source·version·updated_at·status 등)


@dataclass
class Section:
    doc_id: str
    section: str   # ## 제목. 제목 앞 머리말은 "개요"
    text: str      # "문서 제목 > 절 제목" 머리줄 + 절 본문. 절만 떼어 봐도 무슨 문서인지 알게
    metadata: dict[str, Any]


def _list(meta: dict[str, Any], key: str, path: Path) -> list[str]:
    value = meta.get(key) or []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise DocumentError(f"{path.name}: {key} must be a list of strings")
    return value


def parse(text: str, path: Path) -> Document:
    match = FRONT_MATTER.match(text.replace("\r\n", "\n"))
    if not match:
        raise DocumentError(f"{path.name}: front matter(--- ... ---)가 없습니다")
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as error:
        raise DocumentError(f"{path.name}: front matter YAML 오류: {error}") from None
    if not isinstance(meta, dict):
        raise DocumentError(f"{path.name}: front matter must be a mapping")
    for key in ("doc_id", "doc_type", "title"):
        if not isinstance(meta.get(key), str) or not meta[key].strip():
            raise DocumentError(f"{path.name}: {key} is required")
    if meta["doc_type"] not in DOC_TYPES:
        raise DocumentError(f"{path.name}: unsupported doc_type: {meta['doc_type']}")
    causes = _list(meta, "causes", path)
    actions = _list(meta, "actions", path)
    ev_codes = _list(meta, "ev_codes", path)
    services = _list(meta, "services", path)
    if bad := next((c for c in causes if c not in CAUSES), None):
        raise DocumentError(f"{path.name}: unsupported cause: {bad}")
    if bad := next((a for a in actions if not ACTION_ID.fullmatch(a)), None):
        raise DocumentError(f"{path.name}: action must look like A1: {bad}")
    if bad := next((e for e in ev_codes if not EV_CODE.fullmatch(e)), None):
        raise DocumentError(f"{path.name}: ev_code must look like EV-01: {bad}")
    return Document(
        doc_id=meta["doc_id"], doc_type=meta["doc_type"], title=meta["title"], path=str(path),
        body=clean(text[match.end():]), causes=causes, actions=actions, ev_codes=ev_codes,
        services=services, meta=meta,
    )


def clean(body: str) -> str:
    """검색에 쓸모없는 것 정리: HTML 주석, 줄 끝 공백, 세 줄 이상 빈 줄."""
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    body = "\n".join(line.rstrip() for line in body.splitlines())
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def sections(doc: Document) -> list[Section]:
    """## 절 단위로 자른다. # 제목 줄은 머리줄로 옮기고, 비어 있는 절은 버린다."""
    body = re.sub(r"^# .+\n?", "", doc.body, count=1, flags=re.M)
    marks = list(SECTION.finditer(body))
    parts: list[tuple[str, str]] = []
    if (head := body[:marks[0].start()] if marks else body).strip():
        parts.append(("개요", head))
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        parts.append((mark.group(1).strip(), body[mark.end():end]))
    metadata = {
        "doc_id": doc.doc_id, "doc_type": doc.doc_type, "title": doc.title,
        "causes": doc.causes, "actions": doc.actions, "ev_codes": doc.ev_codes, "services": doc.services,
    }
    return [
        Section(doc.doc_id, name, f"{doc.title} > {name}\n{content.strip()}", {**metadata, "section": name})
        for name, content in parts if content.strip()
    ]


def load_documents(root: Path = DOCS_DIR) -> list[Document]:
    """root 아래 *.md (README 제외)를 읽는다. doc_id 가 겹치면 오류."""
    docs: list[Document] = []
    seen: dict[str, str] = {}
    for path in sorted(root.rglob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        doc = parse(path.read_text(encoding="utf-8"), path)
        if doc.doc_id in seen:
            raise DocumentError(f"{path.name}: duplicate doc_id {doc.doc_id} (also in {Path(seen[doc.doc_id]).name})")
        seen[doc.doc_id] = doc.path
        docs.append(doc)
    return docs


def load_sections(root: Path = DOCS_DIR) -> list[Section]:
    return [section for doc in load_documents(root) for section in sections(doc)]
