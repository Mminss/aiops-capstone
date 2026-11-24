"""Knowledge 검색 평가기 (eval/questions.json, knowledge_agent.evaluate)."""
import json
from collections import Counter
from dataclasses import asdict

import pytest

from knowledge_agent.agent import CAUSES
from knowledge_agent.documents import load_documents
from knowledge_agent.embedding import HashEmbedder
from knowledge_agent.evaluate import (
    CASE_GRID, QUESTIONS, RUNBOOK_GRID, WEIGHTS_FILE, Evaluator, Score, case_metrics, load_questions, load_weights, main, rank_of,
    runbook_metrics, tune,
)
from knowledge_agent.weights import INITIAL, Weights


def test_question_set_is_balanced_and_answers_exist():
    questions = load_questions()
    assert len(questions) == 32
    per_cause = Counter((q["expected_causes"][0], q["split"]) for q in questions)
    assert per_cause == {(cause, split): 2 for cause in CAUSES for split in ("dev", "test")}
    docs = {doc.doc_id for doc in load_documents()}
    for q in questions:
        assert set(q["expected_causes"]) <= CAUSES
        assert set(q["expected_doc_ids"]) <= docs, q["id"]
        assert q["service_relation"] in {"same", "other", "new"}
    assert {q["service_relation"] for q in questions if q["split"] == "test"} == {"same", "other", "new"}


def test_load_questions_rejects_bad_file(tmp_path):
    bad = tmp_path / "q.json"
    bad.write_text(json.dumps({"questions": [{"id": "Q1", "split": "dev"}]}))
    with pytest.raises(ValueError, match="missing"):
        load_questions(bad)


def test_metrics_accept_any_of_several_answers_and_show_counts():
    assert rank_of(["a", "b", "c"], ["c", "b"]) == 2 and rank_of(["a"], ["z"]) is None
    qs = [{"id": "1", "expected_causes": ["x"], "expected_doc_ids": ["D1", "D2"], "expected_actions": ["A1"]},
          {"id": "2", "expected_causes": ["y"], "expected_doc_ids": ["D3"], "expected_actions": []}]
    cases = case_metrics({"1": ["x", "y"], "2": ["x", "z", "y"]}, qs)
    assert (cases["top1"].hit, cases["recall3"].hit) == (1, 2)
    books = runbook_metrics({"1": [("D2", ["A1"]), ("D9", [])], "2": [("D9", []), ("D8", []), ("D7", []), ("D3", [])]}, qs)
    assert (books["recall1"].hit, books["recall3"].hit, books["mrr"]) == (1, 1, round((1 + 1 / 4) / 2, 4))
    assert str(books["action1"]) == "1/1 (100%)"   # expected_actions 가 빈 질문은 조치 적중률에서 뺀다
    assert str(Score(13, 16)) == "13/16 (81%)"


def test_cli_keeps_test_split_out_of_tuning():
    with pytest.raises(SystemExit):
        main(["--split", "test", "--tune"])
    with pytest.raises(SystemExit):
        main(["--split", "test"])          # 테스트셋은 고정한 가중치 파일이 있어야 돈다


def test_tune_searches_case_then_runbook_within_grid(tmp_path):
    ev = Evaluator(HashEmbedder(), tmp_path)
    prepared = ev.prepare(load_questions(split="dev"))
    best, why = tune(ev, prepared)
    for key, values in {**CASE_GRID, **RUNBOOK_GRID}.items():
        assert getattr(best, key) in values
    assert why["case"]["tried"] == 3 * 3 * 4 * 3 and why["runbook"]["tried"] == 4 * 5 * 3 * 3


def test_cli_writes_results_with_counts(tmp_path):
    out_weights = tmp_path / "w.json"
    main(["--split", "dev", "--tune", "--embed", "hash", "--out-weights", str(out_weights), "--out-dir", str(tmp_path)])
    saved = json.loads(out_weights.read_text())
    assert saved["chosen_on"] == "dev" and set(saved["weights"]) == set(asdict(Weights()))
    main(["--split", "test", "--embed", "hash", "--weights", str(out_weights), "--out-dir", str(tmp_path)])
    text = (tmp_path / "results_test.md").read_text()
    assert "/16 (" in text and "구조화" in text and "벡터만" in text
    cross = json.loads((tmp_path / "results_test.json").read_text())["cause_vs_doc"]
    assert sorted(sum(cross.values(), [])) == sorted(q["id"] for q in load_questions(QUESTIONS, "test"))
    assert "원인 정확도와 문서 적중" in text
    context = json.loads((tmp_path / "results_test.json").read_text())["context"]
    assert context["cause"]["context"]["total"] == 16 and context["tokens"]["over_budget"] == 0
    assert "Context Builder (LLM 입력" in text


def test_code_defaults_match_selected_weights():
    """Weights() 기본값 = eval/weights.json 에 기록한 (dev 에서 고른) 값."""
    assert load_weights(WEIGHTS_FILE) == Weights()


def test_saved_initial_weights_are_the_hand_set_start_not_the_tuned_defaults():
    """weights.json 의 initial_weights 는 탐색 전 시작값이다 (탐색 후 바뀐 Weights() 기본값이 아니라)."""
    saved = json.loads(WEIGHTS_FILE.read_text())
    assert saved["initial_weights"] == asdict(INITIAL)
    assert INITIAL.keyword == 0.5 and INITIAL != Weights()
