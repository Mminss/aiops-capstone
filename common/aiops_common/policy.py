"""common/policy.yaml 읽기. 파일이 바뀌면 다음 접근 때 다시 읽는다."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "policy.yaml"


class Policy:
    def __init__(self, path: str | Path | None = None, overrides: dict[str, Any] | None = None):
        self.path = Path(path or os.environ.get("AIOPS_POLICY", DEFAULT_PATH))
        self._overrides = overrides or {}
        self._mtime = None
        self._data: dict[str, Any] = {}

    @property
    def data(self) -> dict[str, Any]:
        mtime = self.path.stat().st_mtime
        if mtime != self._mtime:
            self._data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
            self._mtime = mtime
        return {**self._data, **self._overrides}

    def __getitem__(self, key: str) -> Any:
        return self.data[key]
