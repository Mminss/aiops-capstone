"""MCP 서버 쪽 공용 도우미."""
from __future__ import annotations

import asyncio
import functools
import logging
import os
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)


def from_alias(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """명세의 인자 이름 `from` 은 파이썬 예약어라 함수에서는 `from_` 으로 받는다.

    도구 함수에 `from_: Annotated[str, Field(alias="from")]` 를 쓰고 이 데코레이터를 씌운다.
    """
    @functools.wraps(fn)
    async def wrapper(**kw: Any) -> Any:
        if "from" in kw:
            kw["from_"] = kw.pop("from")
        return await fn(**kw)
    return wrapper


async def every(interval_s: float, fn: Callable[[], Awaitable[Any]], name: str) -> None:
    """interval_s 마다 fn 을 부른다. 한 번 실패해도 다음 주기는 계속 돈다."""
    while True:
        try:
            await fn()
        except Exception:  # noqa: BLE001
            log.exception("%s 주기 작업 실패", name)
        await asyncio.sleep(interval_s)


def env_list(name: str, default: str = "") -> list[str]:
    return [s.strip() for s in os.environ.get(name, default).split(",") if s.strip()]
