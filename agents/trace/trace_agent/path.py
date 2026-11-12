"""Span 부모 관계로 요청의 관측된 경로를 복원한다."""

from dataclasses import dataclass

from .span import CommonSpan


@dataclass(frozen=True)
class RequestPath:
    trace_id: str
    span_ids: tuple[str, ...]
    services: tuple[str, ...]
    missing_parent_span_id: str | None = None


def build_request_paths(spans: list[CommonSpan]) -> list[RequestPath]:
    grouped: dict[str, dict[str, CommonSpan]] = {}
    for span in spans:
        by_id = grouped.setdefault(span.trace_id, {})
        previous = by_id.get(span.span_id)
        if previous is not None and previous != span:
            raise ValueError(f"내용이 다른 중복 span_id: {span.trace_id}/{span.span_id}")
        by_id[span.span_id] = span

    paths = []
    for trace_id, by_id in sorted(grouped.items()):
        # 부모 관계에 순환이 있으면 경로를 만들 수 없다.
        checked: set[str] = set()
        for span_id in by_id:
            visiting: set[str] = set()
            current: str | None = span_id
            while current is not None and current in by_id and current not in checked:
                if current in visiting:
                    raise ValueError(f"Span 부모 관계에 순환이 있습니다: {trace_id}")
                visiting.add(current)
                current = by_id[current].parent_span_id
            checked.update(visiting)

        parent_ids = {span.parent_span_id for span in by_id.values()}
        leaves = sorted(span_id for span_id in by_id if span_id not in parent_ids)

        # 각 끝 Span에서 부모를 거슬러 올라가 별도의 경로를 만든다.
        for leaf_id in leaves:
            chain = []
            current = leaf_id
            while current is not None and current in by_id:
                span = by_id[current]
                chain.append(span)
                current = span.parent_span_id
            chain.reverse()

            services = []
            for span in chain:
                if not services or services[-1] != span.service:
                    services.append(span.service)

            paths.append(RequestPath(
                trace_id=trace_id,
                span_ids=tuple(span.span_id for span in chain),
                services=tuple(services),
                missing_parent_span_id=current,
            ))

    return paths