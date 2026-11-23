"""문장 → 벡터. 모델은 환경 변수 하나로 바꿔 끼운다.

KNOWLEDGE_EMBED_MODEL
  (기본) sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2  384차원, 0.22GB, 한국어·영어 같은 공간
  intfloat/multilingual-e5-large 등 fastembed 지원 다국어 모델
  hash  모델 없이 단어 해시로 만든 벡터. 테스트·CI용 (의미 유사도는 없고 단어가 겹쳐야 가깝다)
KNOWLEDGE_EMBED_CACHE  모델 파일을 내려받을 폴더 (서버는 ~/mins 아래로)

fastembed(ONNX, torch 없음)는 선택 설치다: pip install -e ".[rag]"
"""
from __future__ import annotations

import hashlib
import math
import os
import re
from typing import Protocol

DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
WORD = re.compile(r"\w+")


class Embedder(Protocol):
    name: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector] if norm else vector


class HashEmbedder:
    """단어(2글자 이상)를 해시해 고정 차원에 더한다. 같은 입력이면 늘 같은 벡터."""

    def __init__(self, dim: int = 256):
        self.dim = dim
        self.name = f"hash-{dim}"

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for word in WORD.findall(text.lower()):
            if len(word) < 2:
                continue
            digest = hashlib.md5(word.encode()).digest()
            vector[int.from_bytes(digest[:4], "little") % self.dim] += 1.0 if digest[4] % 2 else -1.0
        return normalize(vector)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._one(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._one(text)


class FastEmbedder:
    """fastembed 모델. 처음 쓸 때 내려받고 불러온다 (서버 시작을 늦추지 않게)."""

    def __init__(self, model: str = DEFAULT_MODEL, cache_dir: str | None = None):
        self.name = model
        self.cache_dir = cache_dir
        self._model = None
        # e5 계열은 학습 때 붙인 머리말을 같이 써야 성능이 나온다
        self._prefix = ("query: ", "passage: ") if "e5" in model.lower() else ("", "")

    def _load(self):
        if self._model is None:
            from fastembed import TextEmbedding  # 선택 설치라 여기서 부른다

            self._model = TextEmbedding(model_name=self.name, cache_dir=self.cache_dir)
        return self._model

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        passages = [self._prefix[1] + text for text in texts]
        return [normalize([float(x) for x in vector]) for vector in self._load().embed(passages)]

    def embed_query(self, text: str) -> list[float]:
        vector = next(iter(self._load().embed([self._prefix[0] + text])))
        return normalize([float(x) for x in vector])


def build_embedder(name: str | None = None) -> Embedder:
    name = name or os.environ.get("KNOWLEDGE_EMBED_MODEL") or DEFAULT_MODEL
    if name == "hash":
        return HashEmbedder()
    return FastEmbedder(name, os.environ.get("KNOWLEDGE_EMBED_CACHE"))
