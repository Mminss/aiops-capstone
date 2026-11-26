"""문서 조각 임베딩 저장(6단계)과 벡터 검색(7단계).

- 청크 = documents.py 의 ## 절 하나. 기본 모델(MiniLM)은 입력을 128토큰 근처에서 자르므로
  명세의 500~800토큰으로 이어 붙이면 뒷부분이 버려진다. 절 크기(평균 150자)가 이 모델에 맞다.
- 저장: KnowledgeStore 와 같은 DB 의 doc_chunk 테이블. vector 열은 차원을 고정하지 않아 모델을 바꿔도
  테이블을 다시 만들 필요가 없다. 대신 pgvector 인덱스(HNSW 등)를 붙일 수 없어 전부 비교한다 — 조각 100개 수준이면 충분,
  수천 개가 되면 모델을 고정하고 vector(차원) + 인덱스로 바꾼다.
  PostgreSQL 이면 pgvector `vector` 열 + `<=>`(코사인 거리)로 DB 안에서 정렬,
  SQLite(테스트·CI)면 JSON 으로 두고 파이썬에서 코사인 계산 (조각 100개 수준이라 충분).
- sync: 본문이 바뀐 조각만 다시 임베딩, front matter(원인·조치·서비스 등)만 바뀐 조각은 임베딩 없이 그 칸만 고친다.
  모델을 바꾸면 전부 다시 만든다.
- search: 조건 필터(causes·services)는 거리 순으로 읽으면서 k개가 찰 때까지 적용한다 (앞 N개만 보고 거르지 않음).

수동 확인 (레포 루트):
  PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.vectors sync
  PYTHONPATH=.:agents/knowledge .venv/bin/python -m knowledge_agent.vectors search "메모리 계속 증가 후 OOMKilled"
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import JSON, Float, String, Text, delete, literal, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.types import UserDefinedType

from .documents import Section, load_sections
from .embedding import Embedder

META = ("doc_id", "doc_type", "title", "section", "causes", "actions", "ev_codes", "services")
SCAN_BATCH = 100  # 조건 필터가 있을 때 거리 순으로 한 번에 읽을 수


class PgVector(UserDefinedType):
    """pgvector `vector` 열 (차원 없음: 모델을 바꿔도 테이블을 다시 만들 필요 없음).

    pgvector 파이썬 패키지는 numpy 를 끌고 와서 쓰지 않고 문자열 '[0.1,0.2]' 로 주고받는다.
    """

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "vector"

    def bind_processor(self, dialect):
        return lambda value: None if value is None else "[" + ",".join(repr(float(x)) for x in value) + "]"

    def result_processor(self, dialect, coltype):
        return lambda value: None if value is None else [float(x) for x in value.strip("[]").split(",") if x]


class VectorBase(DeclarativeBase):
    """structured 6개 테이블(models.Base)과 따로 둔다: 벡터 검색을 안 쓰면 테이블도 안 생긴다."""


class DocChunk(VectorBase):
    __tablename__ = "doc_chunk"

    chunk_id: Mapped[str] = mapped_column(String(160), primary_key=True)  # <doc_id>#<절 제목>
    doc_id: Mapped[str] = mapped_column(String(128), index=True)
    doc_type: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(Text)
    section: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String(64))  # 본문 + 모델 이름. 바뀌면 다시 임베딩 (메타데이터는 따로 비교)
    model: Mapped[str] = mapped_column(String(128))
    causes: Mapped[list[str]] = mapped_column(JSON, default=list)
    actions: Mapped[list[str]] = mapped_column(JSON, default=list)
    ev_codes: Mapped[list[str]] = mapped_column(JSON, default=list)
    services: Mapped[list[str]] = mapped_column(JSON, default=list)
    embedding: Mapped[list[float]] = mapped_column(PgVector().with_variant(JSON(), "sqlite"))


@dataclass
class Hit:
    chunk_id: str
    doc_id: str
    doc_type: str
    title: str
    section: str
    text: str
    score: float  # 코사인 유사도 (1 이 같음)
    causes: list[str]
    actions: list[str]
    ev_codes: list[str]
    services: list[str]


def chunk_ids(sections: list[Section]) -> list[str]:
    """<doc_id>#<절 제목>. 절을 중간에 넣거나 빼도 다른 절 ID 는 그대로다 (RCA 증거 참조로 나갈 ID).

    같은 문서에 같은 제목이 또 나오면 ~2, ~3 을 붙인다.
    """
    seen: dict[str, int] = {}
    ids = []
    for section in sections:
        base = f"{section.doc_id}#{section.section}"[:150]
        seen[base] = seen.get(base, 0) + 1
        ids.append(base if seen[base] == 1 else f"{base}~{seen[base]}")
    return ids


def chunk_meta(section: Section) -> dict[str, Any]:
    """검색·필터에 쓰는 칸. 이 중 하나라도 바뀌면 sync 가 DB 를 고친다."""
    return {key: section.metadata[key] for key in META}


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))  # 둘 다 정규화돼 있다


class DocIndex:
    def __init__(self, engine: Engine, embedder: Embedder):
        self.engine = engine
        self.embedder = embedder
        self.postgres = engine.dialect.name == "postgresql"
        if self.postgres:
            with engine.begin() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        VectorBase.metadata.create_all(engine)

    def sync(self, sections: list[Section] | None = None, scope: set[str] | None = None) -> dict[str, int]:
        """문서 조각을 DB 에 맞춘다. 반환: 새로 넣음·고침(다시 임베딩 또는 메타데이터만)·지움·그대로 개수.

        scope: 이 doc_type 들만 맞춘다 (밖의 조각은 지우지 않음). 런북과 사례를 같은 테이블에 따로 맞출 때 쓴다.
        """
        sections = load_sections() if sections is None else sections
        wanted = dict(zip(chunk_ids(sections), sections))
        hashes = {
            cid: hashlib.sha256(f"{self.embedder.name}\n{s.text}".encode()).hexdigest() for cid, s in wanted.items()
        }
        meta = {cid: chunk_meta(s) for cid, s in wanted.items()}
        with Session(self.engine) as session:
            rows = select(DocChunk) if scope is None else select(DocChunk).where(DocChunk.doc_type.in_(scope))
            existing = {row.chunk_id: row for row in session.scalars(rows)}
            stale = [cid for cid in wanted if cid not in existing or existing[cid].text_hash != hashes[cid]]
            relabel = [cid for cid in wanted if cid not in stale
                       and any(getattr(existing[cid], key) != value for key, value in meta[cid].items())]
            vectors = self.embedder.embed_documents([wanted[cid].text for cid in stale]) if stale else []
            for cid, vector in zip(stale, vectors):
                session.merge(DocChunk(
                    chunk_id=cid, text=wanted[cid].text, text_hash=hashes[cid], model=self.embedder.name,
                    embedding=vector, **meta[cid],
                ))
            for cid in relabel:  # 본문이 같으면 벡터도 같다: 임베딩 없이 메타데이터만
                for key, value in meta[cid].items():
                    setattr(existing[cid], key, value)
            removed = [cid for cid in existing if cid not in wanted]
            if removed:
                session.execute(delete(DocChunk).where(DocChunk.chunk_id.in_(removed)))
            session.commit()
        added = sum(cid not in existing for cid in stale)
        updated = len(stale) - added + len(relabel)
        return {"added": added, "updated": updated, "removed": len(removed), "kept": len(wanted) - added - updated}

    def search(self, query: str, k: int = 5, *, doc_types: list[str] | None = None,
               causes: list[str] | None = None, services: list[str] | None = None,
               vector: list[float] | None = None) -> list[Hit]:
        """query 와 가까운 조각 k개. causes·services 는 걸러내기 (문서에 값이 없으면 공통 문서로 보고 남긴다).

        필터는 거리 순으로 읽으면서 적용하고 k개가 차면 멈춘다. 그래서 조건에 맞는 조각이 전체에서
        멀리 있어도 빠지지 않는다. 필터가 없으면 DB 에서 바로 k개만 가져온다.
        """
        def keep(row: DocChunk) -> bool:
            if causes and row.causes and not set(row.causes) & set(causes):
                return False
            return not (services and row.services and not set(row.services) & set(services))

        if k < 1:
            raise ValueError("k must be at least 1")
        filtered = bool(causes or services)
        vector = vector if vector is not None else self.embedder.embed_query(query)  # 이미 만든 query 벡터 재사용
        hits: list[Hit] = []
        with Session(self.engine) as session:
            stmt = select(DocChunk).where(DocChunk.model == self.embedder.name)
            if doc_types:
                stmt = stmt.where(DocChunk.doc_type.in_(doc_types))
            if self.postgres:
                # <=> = 코사인 거리 (0 이 같음). 유사도 = 1 - 거리
                dist = DocChunk.embedding.op("<=>", return_type=Float)(literal(vector, PgVector())).label("dist")
                # 동점은 chunk_id 문자 코드 순 (파이썬 정렬과 같게. 기본 로캘 정렬은 한글 순서가 다르다)
                ordered = stmt.add_columns(dist).order_by(dist, DocChunk.chunk_id.collate("C"))
                rows = session.execute(ordered.execution_options(yield_per=SCAN_BATCH) if filtered else ordered.limit(k))
                scored = ((row, 1 - float(d)) for row, d in rows)
            else:
                scored = iter(sorted(
                    ((row, cosine(vector, row.embedding)) for row in session.scalars(stmt)),
                    key=lambda item: (-item[1], item[0].chunk_id),
                ))
            for row, score in scored:
                if not keep(row):
                    continue
                hits.append(Hit(row.chunk_id, row.doc_id, row.doc_type, row.title, row.section, row.text,
                                round(score, 4), row.causes, row.actions, row.ev_codes, row.services))
                if len(hits) == k:
                    break
        return hits


def main() -> None:
    import argparse
    import os

    from sqlalchemy import create_engine

    from .embedding import build_embedder
    from .store import DEFAULT_DB

    parser = argparse.ArgumentParser(description="Knowledge 문서 벡터 색인·검색")
    parser.add_argument("command", choices=["sync", "search"])
    parser.add_argument("query", nargs="?")
    parser.add_argument("-k", type=int, default=5)
    args = parser.parse_args()
    url = os.environ.get("KNOWLEDGE_DB_URL", f"sqlite:///{DEFAULT_DB}")
    index = DocIndex(create_engine(url), build_embedder())
    if args.command == "sync":
        print(json.dumps(index.sync(), ensure_ascii=False))
        return
    for hit in index.search(args.query or "", args.k):
        print(f"{hit.score:.3f}  {hit.chunk_id:40s} {hit.section}")


if __name__ == "__main__":
    main()
