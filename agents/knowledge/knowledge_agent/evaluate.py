"""검색 평가: 구조화·벡터·하이브리드를 같은 질문·정답으로 잰다.

질문셋 두 개 (둘 다 dev / test):
  eval/questions.json     사람이 쓴 짧은 질문 32개 (증상 · 로그 · 상황 · 조치 · 헷갈리는 질문)
  eval/rca_queries.json   RCA 가 실제로 보내는 모양 34개 (증거 detail 을 " · " 로 이어 붙임, 원인 8종 · 증거 섞임)

  두 질문셋의 dev 를 합쳐 가중치 탐색 (test 는 보지 않는다):
    PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.evaluate --split dev --tune \
        --questions agents/knowledge/eval/questions.json agents/knowledge/eval/rca_queries.json
  고른 가중치를 고정해 질문셋마다 테스트셋 한 번:
    PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.evaluate --split test --weights agents/knowledge/eval/weights.json
    PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.evaluate --split test --weights agents/knowledge/eval/weights.json \
        --questions agents/knowledge/eval/rca_queries.json

비교 대상은 작업마다 따로 둔다 (구조화 검색은 런북을 내지 않으므로 하나의 숫자로 섞지 않는다).
  사례 검색  구조화  vs 하이브리드   Top-1 원인 정확도, Recall@3 (상위 3건 안에 정답 원인)
  런북 검색  벡터만  vs 하이브리드   Recall@1, Recall@3, MRR (정답 문서), 조치 질문은 1위 조각의 조치 적중
정답이 여러 개면 그중 하나만 맞아도 정답. 결과에는 비율과 함께 맞은 수/전체를 적는다.

가중치 탐색 규칙 (미리 고정):
  - 사례 가중치와 런북 가중치는 따로 찾는다 (사례 먼저 고정 → 그 사례 1위 원인으로 런북 원인 가점).
  - 사례: Top-1 → Recall@3 순으로 높은 것. 런북: Recall@1 → MRR 순으로 높은 것.
  - 그래도 같으면 시작값(weights.INITIAL, 탐색 전에 손으로 정한 값)에 가까운 조합 → 가중치 합이 작은 조합.
  - 항목마다 후보 3~4개 (dev 34문항에 촘촘히 찾으면 과적합).
"""
from __future__ import annotations

import argparse
import itertools
import json
import tempfile
from dataclasses import asdict, dataclass, fields, replace
from datetime import date
from pathlib import Path
from typing import Any


from .agent import KnowledgeAgent
from .documents import load_sections
from .embedding import Embedder, build_embedder
from .hybrid import RUNBOOK_POOL, RUNBOOK_TYPES, Candidate, HybridRetriever
from .store import KnowledgeStore
from .vectors import DocIndex
from .query import ParsedQuery, parse
from .context_builder import BUDGET_TOKENS, build_context
from .weights import INITIAL, Weights

EVAL_DIR = Path(__file__).resolve().parents[1] / "eval"
QUESTIONS = EVAL_DIR / "questions.json"
RCA_QUESTIONS = EVAL_DIR / "rca_queries.json"   # RCA 가 실제로 보내는 모양 (증거 detail 이어 붙임)
WEIGHTS_FILE = EVAL_DIR / "weights.json"
CASE_GRID = {"cause": [6.0, 9.0, 12.0], "service": [2.0, 3.5, 5.0],
             "case_similarity": [4.0, 6.0, 8.0, 10.0], "case_min": [0.4, 0.5, 0.6]}
RUNBOOK_GRID = {
    "keyword": [0.25, 0.5, 0.75, 1.0], "cause_boost": [0.15, 0.3, 0.5, 0.75, 1.0],
    "action_boost": [0.1, 0.2, 0.3], "runbook_min": [0.35, 0.45, 0.55],
}
REQUIRED = ("id", "split", "service", "query", "expected_causes", "expected_doc_ids", "expected_actions")


def load_questions(path: Path = QUESTIONS, split: str | None = None) -> list[dict[str, Any]]:
    questions = json.loads(path.read_text(encoding="utf-8"))["questions"]
    for q in questions:
        missing = [key for key in REQUIRED if key not in q]
        if missing:
            raise ValueError(f"{q.get('id')}: missing {missing}")
        if q["split"] not in ("dev", "test"):
            raise ValueError(f"{q['id']}: split must be dev or test")
    if len({q["id"] for q in questions}) != len(questions):
        raise ValueError("duplicate question id")
    return [q for q in questions if split is None or q["split"] == split]


# ---------- 지표 ----------

def rank_of(found: list[str], expected: list[str]) -> int | None:
    """found 안에서 정답(여러 개면 아무거나) 처음 나온 순위 (1부터). 없으면 None."""
    return next((i for i, item in enumerate(found, 1) if item in expected), None)


@dataclass
class Score:
    hit: int
    total: int

    @property
    def rate(self) -> float:
        return self.hit / self.total if self.total else 0.0

    def __str__(self) -> str:
        return f"{self.hit}/{self.total} ({self.rate:.0%})"


def case_metrics(results: dict[str, list[str]], questions: list[dict]) -> dict[str, Score]:
    """results: 질문 id → 사례 원인 순위 목록."""
    ranks = [rank_of(results[q["id"]], q["expected_causes"]) for q in questions]
    return {"top1": Score(sum(r == 1 for r in ranks), len(ranks)),
            "recall3": Score(sum(r is not None and r <= 3 for r in ranks), len(ranks))}


def runbook_metrics(results: dict[str, list[tuple[str, list[str]]]], questions: list[dict]) -> dict[str, Any]:
    """results: 질문 id → [(doc_id, 그 조각의 actions)] 순위 목록 (문서마다 하나)."""
    ranks = [rank_of([doc for doc, _ in results[q["id"]]], q["expected_doc_ids"]) for q in questions]
    action_qs = [q for q in questions if q["expected_actions"]]
    action_hits = sum(bool(results[q["id"]]) and bool(set(results[q["id"]][0][1]) & set(q["expected_actions"]))
                      for q in action_qs)
    return {
        "recall1": Score(sum(r == 1 for r in ranks), len(ranks)),
        "recall3": Score(sum(r is not None and r <= 3 for r in ranks), len(ranks)),
        "mrr": round(sum(1 / r for r in ranks if r) / len(ranks), 4) if ranks else 0.0,
        "action1": Score(action_hits, len(action_qs)),
    }


# ---------- 질문마다 한 번 계산해 두는 재료 ----------

@dataclass
class Prepared:
    question: dict[str, Any]
    parsed: ParsedQuery                         # 원인 비중 · 검색어 (query.py)
    similarity: dict[str, float]
    candidates: list[Candidate]                 # 하이브리드 런북 재료
    vector_docs: list[tuple[str, list[str]]]    # 벡터만: 가까운 순 문서 (문서마다 첫 조각)


class Evaluator:
    """시드 사례 11건 + 시드 문서로 새 임시 DB 를 만들어 잰다 (서버 DB 와 무관, 매번 같은 결과)."""

    def __init__(self, embedder: Embedder, db_dir: Path | None = None):
        db_dir = db_dir or Path(tempfile.mkdtemp())
        self.store = KnowledgeStore(f"sqlite:///{db_dir / 'eval.db'}")
        self.store.seed()
        self.retriever = HybridRetriever(DocIndex(self.store.engine, embedder))
        self.retriever.warm_up(self.store)
        self.agent = KnowledgeAgent(self.store, retriever=self.retriever)

    def prepare(self, questions: list[dict]) -> list[Prepared]:
        prepared = []
        for q in questions:
            parsed = parse(q["query"], q["service"])
            vector = self.retriever.embed_query(parsed)
            hits = self.retriever.index.search(q["query"], k=RUNBOOK_POOL, doc_types=sorted(RUNBOOK_TYPES), vector=vector)
            vector_docs: list[tuple[str, list[str]]] = []
            for hit in hits:
                if hit.doc_id not in {doc for doc, _ in vector_docs}:
                    vector_docs.append((hit.doc_id, hit.actions))
            prepared.append(Prepared(
                q, parsed, self.retriever.case_similarity(self.store, vector),
                self.retriever.candidates(q["query"], vector, set(parsed.words)), vector_docs,
            ))
        return prepared

    def case_ranking(self, p: Prepared, weights: Weights | None) -> list[tuple[str, str]]:
        """[(원인, validation_status)] 순위. weights 가 None 이면 구조화 검색만."""
        q = p.question
        ranked = self.agent.rank_cases(q["service"], p.parsed, q.get("version"), q.get("config_version"),
                                       p.similarity if weights else None, weights or Weights())
        return [(incident.cause, record.validation_status) for _, incident, record in ranked]

    def cases(self, prepared: list[Prepared], weights: Weights | None) -> dict[str, list[str]]:
        return {p.question["id"]: [cause for cause, _ in self.case_ranking(p, weights)] for p in prepared}

    def runbooks(self, prepared: list[Prepared], weights: Weights) -> dict[str, list[tuple[str, list[str]]]]:
        """하이브리드: 서비스 응답과 같은 원인 가점(query 원인 비중, 없으면 1위 validated 사례 원인)으로 다시 매긴 문서 순위."""
        out = {}
        for p in prepared:
            top = next((cause for cause, status in self.case_ranking(p, weights) if status == "validated"), None)
            target = dict(p.parsed.causes) or ({top: 1.0} if top else {})   # agent.runbook_context 와 같은 규칙
            ranked = HybridRetriever.rank(p.candidates, target, weights, k=None)
            out[p.question["id"]] = [(item.hit.doc_id, item.hit.actions) for item in ranked]
        return out

    def vector_runbooks(self, prepared: list[Prepared]) -> dict[str, list[tuple[str, list[str]]]]:
        return {p.question["id"]: p.vector_docs for p in prepared}


# ---------- 가중치 탐색 ----------

def distance(weights: Weights, keys: list[str]) -> float:
    """시작값에서 얼마나 떨어졌나 (항목마다 비율). 동률 깨기용."""
    base = INITIAL
    return sum(abs(getattr(weights, k) - getattr(base, k)) / getattr(base, k) for k in keys)


def grid(base: Weights, space: dict[str, list[float]]) -> list[Weights]:
    keys = list(space)
    return [replace(base, **dict(zip(keys, values))) for values in itertools.product(*space.values())]


def tune(ev: Evaluator, prepared: list[Prepared]) -> tuple[Weights, dict[str, Any]]:
    """사례 → 런북 순서로 따로 찾는다. 반환: 고른 가중치, 근거(후보 수·순위 기준·상위 조합)."""
    questions = [p.question for p in prepared]
    case_keys, rb_keys = list(CASE_GRID), list(RUNBOOK_GRID)

    def case_key(w: Weights):
        m = case_metrics(ev.cases(prepared, w), questions)
        return (m["top1"].hit, m["recall3"].hit, -distance(w, case_keys), -sum(getattr(w, k) for k in case_keys))

    case_ranked = sorted(grid(INITIAL, CASE_GRID), key=case_key, reverse=True)
    best_case = case_ranked[0]

    def rb_key(w: Weights):
        m = runbook_metrics(ev.runbooks(prepared, w), questions)
        return (m["recall1"].hit, m["mrr"], -distance(w, rb_keys), -sum(getattr(w, k) for k in rb_keys))

    rb_ranked = sorted(grid(best_case, RUNBOOK_GRID), key=rb_key, reverse=True)
    best = rb_ranked[0]
    why = {
        "case": {"grid": CASE_GRID, "tried": len(case_ranked), "order": "top1 → recall3 → 시작값과 가까움 → 합이 작음",
                 "top": [{k: getattr(w, k) for k in case_keys} | {"top1": case_key(w)[0], "recall3": case_key(w)[1]}
                         for w in case_ranked[:5]]},
        "runbook": {"grid": RUNBOOK_GRID, "tried": len(rb_ranked), "order": "recall1 → mrr → 시작값과 가까움 → 합이 작음",
                    "top": [{k: getattr(w, k) for k in rb_keys} | {"recall1": rb_key(w)[0], "mrr": rb_key(w)[1]}
                            for w in rb_ranked[:5]]},
    }
    return best, why


# ---------- Context Builder (9단계) ----------

def context_metrics(ev: Evaluator, questions: list[dict], weights: Weights) -> dict[str, Any]:
    """실제 search_cases 카드 → build_context 를 질문마다 돌려, LLM 입력에 정답이 남는지와 크기를 잰다.

    검색 응답(사례 3건 · 런북 2개)에 있던 정답이 Context 에서 빠지면 "잃은 정답"으로 센다.
    """
    ev.agent.weights = weights
    search_cause = context_cause = search_doc = context_doc = 0
    tokens, lost, dropped = [], [], 0
    for q in questions:
        card = ev.agent.search_cases(q["service"], q["query"], version=q.get("version"),
                                     config_version=q.get("config_version"))
        ctx = build_context(card, q["query"], version=q.get("version"), config_version=q.get("config_version"))
        want_causes, want_docs = set(q["expected_causes"]), set(q["expected_doc_ids"])
        in_search = (bool({e["data"]["cause"] for e in card["evidence"]} & want_causes),
                     bool({c["doc_id"] for c in card["context"]["runbooks"]} & want_docs))
        in_context = (bool({c for i in ctx.items if i.kind == "case" for c in i.causes} & want_causes),
                      bool({s.split("#")[0] for i in ctx.items if i.kind == "runbook" for s in i.sources} & want_docs))
        search_cause += in_search[0]
        search_doc += in_search[1]
        context_cause += in_context[0]
        context_doc += in_context[1]
        if in_search[0] > in_context[0] or in_search[1] > in_context[1]:
            lost.append(q["id"])
        tokens.append(ctx.tokens)
        dropped += len(ctx.dropped)
    n = len(questions)
    return {
        "cause": {"search": Score(search_cause, n), "context": Score(context_cause, n)},
        "doc": {"search": Score(search_doc, n), "context": Score(context_doc, n)},
        "lost": lost, "dropped_items": dropped, "budget": BUDGET_TOKENS,
        "tokens": {"mean": round(sum(tokens) / n) if n else 0, "max": max(tokens, default=0),
                   "over_budget": sum(t > BUDGET_TOKENS for t in tokens)},
    }


# ---------- 보고 ----------

def report(ev: Evaluator, prepared: list[Prepared], weights: Weights) -> dict[str, Any]:
    questions = [p.question for p in prepared]
    structured = ev.cases(prepared, None)
    hybrid_cases = ev.cases(prepared, weights)
    vector_rb = ev.vector_runbooks(prepared)
    hybrid_rb = ev.runbooks(prepared, weights)
    failures = []
    cross = {"both": [], "doc_only": [], "cause_only": [], "neither": []}
    for q in questions:
        cause_rank = rank_of(hybrid_cases[q["id"]], q["expected_causes"])
        doc_rank = rank_of([doc for doc, _ in hybrid_rb[q["id"]]], q["expected_doc_ids"])
        cause_ok, doc_ok = cause_rank == 1, doc_rank is not None and doc_rank <= 3
        cross["both" if cause_ok and doc_ok else "doc_only" if doc_ok else "cause_only" if cause_ok else "neither"].append(q["id"])
        if cause_rank != 1 or doc_rank != 1:
            failures.append({
                "id": q["id"], "query": q["query"], "service": q["service"], "relation": q.get("service_relation"),
                "expected_causes": q["expected_causes"], "case_top3": hybrid_cases[q["id"]][:3],
                "expected_doc_ids": q["expected_doc_ids"], "runbook_top3": [doc for doc, _ in hybrid_rb[q["id"]][:3]],
            })
    by_relation = {}
    for relation in sorted({q.get("service_relation") for q in questions}):
        subset = [q for q in questions if q.get("service_relation") == relation]
        by_relation[relation] = {
            "structured_top1": str(case_metrics(structured, subset)["top1"]),
            "hybrid_top1": str(case_metrics(hybrid_cases, subset)["top1"]),
        }
    return {
        "cases": {"structured": case_metrics(structured, questions), "hybrid": case_metrics(hybrid_cases, questions)},
        "runbooks": {"vector": runbook_metrics(vector_rb, questions), "hybrid": runbook_metrics(hybrid_rb, questions)},
        "by_service_relation": by_relation,
        "cause_vs_doc": cross,
        "context": context_metrics(ev, questions, weights),
        "failures": failures,
    }


def to_markdown(split: str, result: dict[str, Any], weights: Weights, model: str) -> str:
    c, r = result["cases"], result["runbooks"]
    lines = [
        f"# Knowledge 검색 평가 — {split} ({c['structured']['top1'].total}문항)", "",
        f"- 임베딩 모델: `{model}`",
        f"- 가중치: `{json.dumps(asdict(weights), ensure_ascii=False)}`", "",
        "## 사례 검색 (정답 원인)", "",
        "| 방식 | Top-1 | Recall@3 |", "|---|---|---|",
        f"| 구조화 | {c['structured']['top1']} | {c['structured']['recall3']} |",
        f"| 하이브리드 | {c['hybrid']['top1']} | {c['hybrid']['recall3']} |", "",
        "## 런북 검색 (정답 문서)", "",
        "| 방식 | Recall@1 | Recall@3 | MRR | 조치 질문 1위 적중 |", "|---|---|---|---|---|",
        f"| 벡터만 | {r['vector']['recall1']} | {r['vector']['recall3']} | {r['vector']['mrr']} | {r['vector']['action1']} |",
        f"| 하이브리드 | {r['hybrid']['recall1']} | {r['hybrid']['recall3']} | {r['hybrid']['mrr']} | {r['hybrid']['action1']} |", "",
        "## 원인 정확도와 문서 적중 따로 보기 (하이브리드)", "",
        "정답 문서가 여러 개면 하나만 찾아도 문서 적중이라, 문서는 맞고 원인은 틀린 경우를 따로 센다.", "",
        "| 원인 Top-1 | 문서 Hit@3 | 문항 수 | 질문 |", "|---|---|---|---|",
        *[f"| {cause} | {doc} | {len(result['cause_vs_doc'][key])}/{c['hybrid']['top1'].total} "
          f"| {', '.join(result['cause_vs_doc'][key]) or '-'} |"
          for key, cause, doc in (("both", "맞음", "맞음"), ("doc_only", "틀림", "맞음"),
                                  ("cause_only", "맞음", "틀림"), ("neither", "틀림", "틀림"))], "",
        "## Context Builder (LLM 입력, 9단계)", "",
        "실제 search_cases 응답(사례 3건 · 런북 2개)을 build_context 로 정리했을 때 정답이 남는지와 크기.", "",
        "| | 검색 응답 | LLM 입력 |", "|---|---|---|",
        f"| 정답 원인 사례 포함 | {result['context']['cause']['search']} | {result['context']['cause']['context']} |",
        f"| 정답 런북 문서 포함 | {result['context']['doc']['search']} | {result['context']['doc']['context']} |", "",
        f"- 정리하면서 잃은 정답: {', '.join(result['context']['lost']) or '없음'}",
        f"- 토큰(어림값): 평균 {result['context']['tokens']['mean']} · 최대 {result['context']['tokens']['max']}"
        f" (예산 {result['context']['budget']}, 넘은 문항 {result['context']['tokens']['over_budget']})",
        f"- 예산 · 개수 상한으로 뺀 항목: {result['context']['dropped_items']}개", "",
        "## 서비스 조건별 사례 Top-1", "",
        "| 조건 | 구조화 | 하이브리드 |", "|---|---|---|",
        *[f"| {k} | {v['structured_top1']} | {v['hybrid_top1']} |" for k, v in result["by_service_relation"].items()], "",
        "same = 같은 서비스에 정답 원인 사례 있음, other = 정답 사례는 다른 서비스에만, new = 시드에 없는 서비스", "",
        "## 틀린 질문 (하이브리드, 사례 1위 또는 런북 1위가 틀림)", "",
        "| id | 서비스 조건 | query | 정답 원인 → 사례 상위 3 | 정답 문서 → 런북 상위 3 |", "|---|---|---|---|---|",
        *[f"| {f['id']} | {f['relation']} | {f['query']} | {', '.join(f['expected_causes'])} → {', '.join(f['case_top3'])} "
          f"| {', '.join(f['expected_doc_ids'])} → {', '.join(f['runbook_top3']) or '(없음)'} |" for f in result["failures"]],
    ]
    return "\n".join(lines) + "\n"


def jsonable(result: dict[str, Any]) -> dict[str, Any]:
    def conv(value):
        if isinstance(value, Score):
            return {"hit": value.hit, "total": value.total, "rate": round(value.rate, 4)}
        if isinstance(value, dict):
            return {k: conv(v) for k, v in value.items()}
        if isinstance(value, list):
            return [conv(v) for v in value]
        return value
    return conv(result)


def load_weights(path: Path) -> Weights:
    data = json.loads(path.read_text(encoding="utf-8"))["weights"]
    names = {f.name for f in fields(Weights)}
    return Weights(**{k: float(v) for k, v in data.items() if k in names})


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Knowledge 검색 평가")
    parser.add_argument("--split", choices=["dev", "test"], required=True)
    parser.add_argument("--tune", action="store_true", help="dev 에서 가중치 탐색 후 --out-weights 에 저장")
    parser.add_argument("--weights", type=Path, help="고정 가중치 파일 (없으면 Weights() 기본값)")
    parser.add_argument("--questions", type=Path, nargs="+", default=[QUESTIONS],
                        help="질문셋 파일 (여러 개면 합쳐서 잰다. 탐색은 두 질문셋 dev 를 합쳐서)")
    parser.add_argument("--out-weights", type=Path, default=WEIGHTS_FILE)
    parser.add_argument("--out-dir", type=Path, default=EVAL_DIR)
    parser.add_argument("--embed", help="임베딩 모델 (기본 KNOWLEDGE_EMBED_MODEL 또는 MiniLM, 테스트용 hash)")
    args = parser.parse_args(argv)
    if args.tune and args.split != "dev":
        parser.error("--tune 은 --split dev 에서만 (테스트셋은 튜닝에 쓰지 않는다)")
    if args.split == "test" and not args.weights:
        parser.error("--split test 는 --weights 로 고정한 가중치를 줘야 한다")

    embedder = build_embedder(args.embed)
    ev = Evaluator(embedder)
    prepared = ev.prepare([q for path in args.questions for q in load_questions(path, args.split)])
    weights = load_weights(args.weights) if args.weights else Weights()
    why = None
    if args.tune:
        initial = report(ev, prepared, INITIAL)
        weights, why = tune(ev, prepared)
        args.out_weights.parent.mkdir(parents=True, exist_ok=True)
        args.out_weights.write_text(json.dumps({
            "weights": asdict(weights), "chosen_on": "dev", "date": date.today().isoformat(), "model": embedder.name,
            "initial_weights": asdict(INITIAL), "initial_dev": jsonable({k: initial[k] for k in ("cases", "runbooks")}),
            "search": why,
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"가중치 저장: {args.out_weights}")
    result = report(ev, prepared, weights)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    stems = [path.stem for path in args.questions]
    prefix = "results" if stems == [QUESTIONS.stem] else "results_" + "+".join(stems)
    (args.out_dir / f"{prefix}_{args.split}.json").write_text(
        json.dumps({"split": args.split, "model": embedder.name, "weights": asdict(weights), **jsonable(result)},
                   ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    markdown = to_markdown(args.split, result, weights, embedder.name)
    (args.out_dir / f"{prefix}_{args.split}.md").write_text(markdown, encoding="utf-8")
    print(markdown)


if __name__ == "__main__":
    main()
