"""Knowledge 문서 임베딩 저장(6단계)·벡터 검색(7단계).

기본은 모델 없이(HashEmbedder) SQLite 로 돈다. 선택:
  KNOWLEDGE_TEST_PG_URL=postgresql+psycopg://…/knowledge_vec_test  → pgvector 경로도 확인
  KNOWLEDGE_TEST_EMBED=1                                             → 실제 다국어 모델로 검색 품질 확인 (모델 내려받음)
"""
import math
import os

import pytest
from sqlalchemy import create_engine, inspect

from knowledge_agent.documents import Section, load_sections
from knowledge_agent.embedding import HashEmbedder, build_embedder
from knowledge_agent.store import KnowledgeStore
from knowledge_agent.vectors import DocIndex, chunk_ids


@pytest.fixture
def index(tmp_path):
    return DocIndex(create_engine(f"sqlite:///{tmp_path / 'v.db'}"), HashEmbedder())


def test_hash_embedder_is_deterministic_and_normalized():
    embedder = HashEmbedder()
    a, b = embedder.embed_documents(["메모리 누수 OOMKilled", "메모리 누수 OOMKilled"])
    assert a == b and math.isclose(sum(x * x for x in a), 1.0)
    assert build_embedder("hash").name == "hash-256"


def test_sync_embeds_only_changed_chunks(index):
    sections = load_sections()
    assert index.sync(sections) == {"added": len(sections), "updated": 0, "removed": 0, "kept": 0}
    assert index.sync(sections) == {"added": 0, "updated": 0, "removed": 0, "kept": len(sections)}
    changed = [sections[0].__class__(s.doc_id, s.section, s.text + " 추가", s.metadata) if i == 0 else s
               for i, s in enumerate(sections)]
    assert index.sync(changed[:-1]) == {"added": 0, "updated": 1, "removed": 1, "kept": len(sections) - 2}


class CountingEmbedder(HashEmbedder):
    def __init__(self):
        super().__init__()
        self.documents = 0

    def embed_documents(self, texts):
        self.documents += len(texts)
        return super().embed_documents(texts)


def relabel(section, **changes):
    return Section(section.doc_id, section.section, section.text, {**section.metadata, **changes})


def test_metadata_only_change_updates_row_without_reembedding(tmp_path):
    """리뷰 1: front matter(원인·서비스 등)만 바꿔도 DB 와 필터 결과에 반영된다. 본문이 같으면 다시 임베딩하지 않는다."""
    embedder = CountingEmbedder()
    index = DocIndex(create_engine(f"sqlite:///{tmp_path / 'v.db'}"), embedder)
    sections = load_sections()
    index.sync(sections)
    embedder.documents = 0
    leak = next(i for i, s in enumerate(sections) if s.doc_id == "RB-CAUSE-memory_leak")
    changed = list(sections)
    changed[leak] = relabel(sections[leak], causes=["config_error"], services=["ts-order-service"])
    assert index.sync(changed) == {"added": 0, "updated": 1, "removed": 0, "kept": len(sections) - 1}
    assert embedder.documents == 0
    hit = index.search(sections[leak].text, k=1, causes=["config_error"])[0]
    assert hit.chunk_id == "RB-CAUSE-memory_leak#증상 (Symptoms)" and hit.causes == ["config_error"]
    assert hit.services == ["ts-order-service"]
    assert index.sync(changed)["kept"] == len(sections)


def crowd(n: int) -> list[Section]:
    """query 와 아주 가까운 조각 n개 (resource_shortage) + 먼 조각 1개 (config_error)."""
    base = {"doc_type": "runbook_cause", "title": "t", "actions": [], "ev_codes": [], "services": []}
    near = [Section(f"RB-NEAR-{i}", "증상", f"메모리 누수 OOMKilled 재시작 {i}",
                    {**base, "doc_id": f"RB-NEAR-{i}", "section": "증상", "causes": ["resource_shortage"]})
            for i in range(n)]
    far = Section("RB-FAR", "증상", "설정 파일 오류로 기동 실패",
                  {**base, "doc_id": "RB-FAR", "section": "증상", "causes": ["config_error"]})
    return near + [far]


def check_filter_reaches_far_chunks(index: DocIndex) -> None:
    index.sync(crowd(150))
    hits = index.search("메모리 누수 OOMKilled 재시작", k=3, causes=["config_error"])
    assert [h.doc_id for h in hits] == ["RB-FAR"]
    assert len(index.search("메모리 누수 OOMKilled 재시작", k=3)) == 3


def test_filter_finds_matching_chunk_beyond_nearest_candidates(tmp_path):
    """리뷰 2: 조건에 맞는 조각이 가까운 순 앞쪽(예전 30개) 밖에 있어도 찾는다."""
    check_filter_reaches_far_chunks(DocIndex(create_engine(f"sqlite:///{tmp_path / 'v.db'}"), HashEmbedder()))


@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_PG_URL"), reason="KNOWLEDGE_TEST_PG_URL 없음")
def test_pgvector_filter_finds_matching_chunk_beyond_nearest_candidates():
    engine = create_engine(os.environ["KNOWLEDGE_TEST_PG_URL"])
    check_filter_reaches_far_chunks(DocIndex(engine, HashEmbedder()))
    DocIndex(engine, HashEmbedder()).sync()  # 다른 테스트가 쓰는 시드 문서 상태로 되돌린다


def test_chunk_ids_stay_stable_when_a_section_is_inserted():
    """절 순번이 아니라 제목으로 만든다: 앞에 절을 넣어도 뒤 절 ID 가 바뀌지 않는다. 같은 제목은 ~2."""
    meta = {"doc_type": "policy", "title": "t", "causes": [], "actions": [], "ev_codes": [], "services": []}
    a, b = (Section("RB-X", name, name, {**meta, "doc_id": "RB-X", "section": name}) for name in ("증상", "조치"))
    new = Section("RB-X", "확인", "확인", {**meta, "doc_id": "RB-X", "section": "확인"})
    assert chunk_ids([a, b]) == ["RB-X#증상", "RB-X#조치"]
    assert chunk_ids([a, new, b]) == ["RB-X#증상", "RB-X#확인", "RB-X#조치"]
    assert chunk_ids([a, a]) == ["RB-X#증상", "RB-X#증상~2"]
    assert len(set(chunk_ids(load_sections()))) == len(load_sections())


def test_search_rejects_non_positive_k(index):
    index.sync()
    for k in (0, -1):
        with pytest.raises(ValueError, match="k must be at least 1"):
            index.search("메모리", k=k)


def test_model_change_reembeds_everything(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'v.db'}")
    DocIndex(engine, HashEmbedder(256)).sync()
    result = DocIndex(engine, HashEmbedder(128)).sync()
    assert result["updated"] == len(load_sections()) and result["kept"] == 0


def test_search_finds_matching_runbook_and_filters(index):
    index.sync()
    hits = index.search("CrashLoopBackOff 설정 기동 실패 로그", k=3)
    assert hits[0].doc_id == "RB-CAUSE-config_error"
    assert all(-1 <= h.score <= 1 for h in hits) and hits == sorted(hits, key=lambda h: -h.score)
    actions_only = index.search("롤백", k=5, doc_types=["runbook_action"])
    assert actions_only and {h.doc_type for h in actions_only} == {"runbook_action"}
    leak = index.search("메모리", k=10, causes=["memory_leak"])
    assert leak and all(not h.causes or "memory_leak" in h.causes for h in leak)


def test_vector_table_stays_out_of_structured_tables(tmp_path):
    """doc_chunk 는 벡터 색인을 만들 때만 생긴다 (structured 6개 테이블과 별개)."""
    store = KnowledgeStore(f"sqlite:///{tmp_path / 'k.db'}")
    assert "doc_chunk" not in inspect(store.engine).get_table_names()
    DocIndex(store.engine, HashEmbedder()).sync()
    assert "doc_chunk" in inspect(store.engine).get_table_names()


@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_PG_URL"), reason="KNOWLEDGE_TEST_PG_URL 없음")
def test_pgvector_search_matches_python_cosine(tmp_path):
    pg = DocIndex(create_engine(os.environ["KNOWLEDGE_TEST_PG_URL"]), HashEmbedder())
    lite = DocIndex(create_engine(f"sqlite:///{tmp_path / 'v.db'}"), HashEmbedder())
    pg.sync(), lite.sync()
    query = "커넥션 풀 고갈 connection pool timeout"
    assert [h.chunk_id for h in pg.search(query, k=5)] == [h.chunk_id for h in lite.search(query, k=5)]
    assert [h.score for h in pg.search(query, k=5)] == pytest.approx([h.score for h in lite.search(query, k=5)], abs=1e-3)


@pytest.mark.skipif(not os.environ.get("KNOWLEDGE_TEST_EMBED"), reason="KNOWLEDGE_TEST_EMBED 없음 (모델 내려받음)")
@pytest.mark.parametrize("query, doc_id", [
    ("메모리 사용량이 계속 증가하다가 OOMKilled 발생", "RB-CAUSE-memory_leak"),
    ("connection pool exhausted, p99 latency increase", "RB-CAUSE-connection_pool_exhaustion"),
    ("배포 직후 오류율 상승", "RB-CAUSE-deploy_regression"),
    ("CrashLoopBackOff 설정 오류", "RB-CAUSE-config_error"),
])
def test_real_model_ranks_symptom_runbook_first(tmp_path, query, doc_id):
    index = DocIndex(create_engine(f"sqlite:///{tmp_path / 'v.db'}"), build_embedder())
    index.sync()
    assert index.search(query, k=1)[0].doc_id == doc_id
