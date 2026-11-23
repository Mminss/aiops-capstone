"""문서 조각 임베딩 저장(6단계)과 벡터 검색(7단계).

- 청크 = documents.py 의 ## 절 하나. 기본 모델(MiniLM)은 입력을 128토큰 근처에서 자르므로
  명세의 500~800토큰으로 이어 붙이면 뒷부분이 버려진다. 절 크기(평균 150자)가 이 모델에 맞다.
- 저장: KnowledgeStore 와 같은 DB 의 doc_chunk 테이블.
  PostgreSQL 이면 pgvector `vector` 열 + `<=>`(코사인 거리)로 DB 안에서 정렬,
  SQLite(테스트·CI)면 JSON 으로 두고 파이썬에서 코사인 계산 (조각 100개 수준이라 충분).
- sync: 문서가 바뀐 조각만 다시 임베딩. 모델을 바꾸면 전부 다시 만든다.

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

SEARCH_POOL = 30  # 조건 필터 전에 가까운 순으로 먼저 가져올 수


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

    chunk_id: Mapped[str] = mapped_column(String(160), primary_key=True)  # <doc_id>#<절 번호>
    doc_id: Mapped[str] = mapped_column(String(128), index=True)
    doc_type: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(Text)
    section: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String(64))  # 본문 + 모델 이름. 바뀐 것만 다시 임베딩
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
    counts: dict[str, int] = {}
    ids = []
    for section in sections:
        counts[section.doc_id] = counts.get(section.doc_id, 0) + 1
        ids.append(f"{section.doc_id}#{counts[section.doc_id]}")
    return ids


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

    def sync(self, sections: list[Section] | None = None) -> dict[str, int]:
        """문서 조각을 DB 에 맞춘다. 반환: 새로 넣음·다시 임베딩·지움·그대로 개수."""
        sections = load_sections() if sections is None else sections
        wanted = dict(zip(chunk_ids(sections), sections))
        hashes = {
            cid: hashlib.sha256(f"{self.embedder.name}\n{s.text}".encode()).hexdigest() for cid, s in wanted.items()
        }
        with Session(self.engine) as session:
            existing = {row.chunk_id: row for row in session.scalars(select(DocChunk))}
            stale = [cid for cid in wanted if cid not in existing or existing[cid].text_hash != hashes[cid]]
            vectors = self.embedder.embed_documents([wanted[cid].text for cid in stale]) if stale else []
            for cid, vector in zip(stale, vectors):
                s = wanted[cid]
                session.merge(DocChunk(
                    chunk_id=cid, doc_id=s.doc_id, doc_type=s.metadata["doc_type"], title=s.metadata["title"],
                    section=s.section, text=s.text, text_hash=hashes[cid], model=self.embedder.name,
                    causes=s.metadata["causes"], actions=s.metadata["actions"], ev_codes=s.metadata["ev_codes"],
                    services=s.metadata["services"], embedding=vector,
                ))
            removed = [cid for cid in existing if cid not in wanted]
            if removed:
                session.execute(delete(DocChunk).where(DocChunk.chunk_id.in_(removed)))
            session.commit()
        added = sum(cid not in existing for cid in stale)
        return {"added": added, "updated": len(stale) - added, "removed": len(removed),
                "kept": len(wanted) - len(stale)}

    def search(self, query: str, k: int = 5, *, doc_types: list[str] | None = None,
               causes: list[str] | None = None, services: list[str] | None = None) -> list[Hit]:
        """query 와 가까운 조각 k개. causes·services 는 걸러내기 (문서에 값이 없으면 공통 문서로 보고 남긴다)."""
        vector = self.embedder.embed_query(query)
        with Session(self.engine) as session:
            stmt = select(DocChunk).where(DocChunk.model == self.embedder.name)
            if doc_types:
                stmt = stmt.where(DocChunk.doc_type.in_(doc_types))
            if self.postgres:
                # <=> = 코사인 거리 (0 이 같음). 유사도 = 1 - 거리
                dist = DocChunk.embedding.op("<=>", return_type=Float)(literal(vector, PgVector())).label("dist")
                scored = [
                    (row, 1 - float(d))
                    for row, d in session.execute(stmt.add_columns(dist).order_by(dist).limit(SEARCH_POOL)).all()
                ]
            else:
                scored = sorted(
                    ((row, cosine(vector, row.embedding)) for row in session.scalars(stmt)),
                    key=lambda item: item[1], reverse=True,
                )[:SEARCH_POOL]
        hits = []
        for row, score in scored:
            if causes and row.causes and not set(row.causes) & set(causes):
                continue
            if services and row.services and not set(row.services) & set(services):
                continue
            hits.append(Hit(row.chunk_id, row.doc_id, row.doc_type, row.title, row.section, row.text,
                            round(score, 4), row.causes, row.actions, row.ev_codes, row.services))
        return hits[:k]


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
