"""Knowledge 시드 문서 전처리 (5단계)."""
from pathlib import Path

import pytest

from knowledge_agent.agent import CAUSES
from knowledge_agent.documents import DocumentError, load_documents, load_sections, parse, sections

DOC = """---
doc_id: RB-TEST
doc_type: runbook_cause
title: 테스트 런북
causes: [memory_leak]
actions: [A11]
ev_codes: [EV-05]
---

# 테스트 런북

머리말 한 줄

## 증상
- 메모리 우상향 (EV-05)
<!-- 내부 메모 -->


## 빈 절

## 조치
1. A11 롤백
"""


def test_seed_documents_load_and_cover_all_causes():
    docs = load_documents()
    assert {d.doc_type for d in docs} == {"runbook_cause", "runbook_action", "policy"}
    covered = {c for d in docs if d.doc_type == "runbook_cause" for c in d.causes}
    assert covered == CAUSES
    actions = {a for d in docs if d.doc_type == "runbook_action" for a in d.actions}
    assert actions == {"A1", "A3", "A6", "A7", "A11", "A12"}


def test_seed_sections_carry_metadata():
    found = [s for s in load_sections() if s.doc_id == "RB-CAUSE-memory_leak"]
    names = [s.section for s in found]
    assert "증상 (Symptoms)" in names and "조치 (Actions, 위에서부터 우선)" in names
    assert all(s.metadata["causes"] == ["memory_leak"] for s in found)
    assert all(s.text.startswith("메모리 누수 (memory_leak) 대응 런북 > ") for s in found)


def test_sections_split_on_h2_and_clean_noise():
    doc = parse(DOC, Path("t.md"))
    parts = sections(doc)
    assert [p.section for p in parts] == ["개요", "증상", "조치"]  # 빈 절은 버린다
    assert "내부 메모" not in parts[1].text
    assert "\n\n\n" not in doc.body
    assert parts[2].metadata["section"] == "조치"


@pytest.mark.parametrize("old, new, message", [
    ("doc_id: RB-TEST\n", "", "doc_id is required"),
    ("runbook_cause", "memo", "unsupported doc_type"),
    ("[memory_leak]", "[oom]", "unsupported cause: oom"),
    ("[A11]", "[rollback]", "action must look like A1"),
    ("[EV-05]", "[EV5]", "ev_code must look like EV-01"),
    ("causes: [memory_leak]", "causes: memory_leak", "causes must be a list"),
])
def test_bad_front_matter_is_rejected(old, new, message):
    with pytest.raises(DocumentError, match=message):
        parse(DOC.replace(old, new, 1), Path("t.md"))


def test_missing_front_matter_is_rejected():
    with pytest.raises(DocumentError, match="front matter"):
        parse("# 제목\n\n## 절\n내용\n", Path("t.md"))


def test_duplicate_doc_id_is_rejected(tmp_path):
    (tmp_path / "a.md").write_text(DOC, encoding="utf-8")
    (tmp_path / "b.md").write_text(DOC, encoding="utf-8")
    (tmp_path / "README.md").write_text("설명", encoding="utf-8")  # README 는 건너뛴다
    with pytest.raises(DocumentError, match="duplicate doc_id RB-TEST"):
        load_documents(tmp_path)
