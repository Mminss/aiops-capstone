"""MCP 재시도 1회를 포함해 호출 총합을 10초로 제한한다."""

import asyncio


MAX_TOTAL_S = 10.0


class CallUnavailable(RuntimeError):
    def __init__(self, attempts, reason):
        self.attempts = attempts
        self.reason = reason
        super().__init__(f"확인 불가: {reason}")


def _reason(exc):
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return str(exc) or type(exc).__name__


async def call_with_retry(operation, *, timeout_s):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + MAX_TOTAL_S
    attempts = 0
    reason = "응답을 확인하지 못했습니다"
    try:
        async with asyncio.timeout(MAX_TOTAL_S):
            for _ in range(2):
                remaining = deadline - loop.time()
                if remaining <= 0:
                    reason = f"재시도 포함 호출 총합 {MAX_TOTAL_S:g}초 초과"
                    break
                attempts += 1
                limit = min(timeout_s, remaining)
                try:
                    async with asyncio.timeout(limit):
                        return await operation(), attempts
                except TimeoutError:
                    reason = f"응답 시간 초과 ({limit:g}초)"
                except Exception as exc:
                    reason = _reason(exc)
    except TimeoutError:
        reason = f"재시도 포함 호출 총합 {MAX_TOTAL_S:g}초 초과"
    if loop.time() >= deadline:
        reason = f"재시도 포함 호출 총합 {MAX_TOTAL_S:g}초 초과"
    raise CallUnavailable(attempts, reason)
