from __future__ import annotations

from bisect import bisect_left, bisect_right

from tuomin_gateway.schemas import DetectionSpan
from tuomin_gateway.spans import overlaps, resolve_overlaps


SOURCE_PRIORITY = {
    "manual": 100,
    "declared_value": 95,
    "session_mapping": 90,
    "dictionary": 80,
    "rule": 70,
    "public_context_rule": 70,
    "openai_privacy_filter": 55,
    "model": 50,
}

_GENERIC_CLIPPED_ORG_FRAGMENTS = {
    "公司",
    "有限公司",
    "有限责任公司",
    "股份公司",
    "股份有限公司",
    "份公司",
    "展有限公司",
    "开发有限公司",
    "总公司",
    "集团",
}


def fuse_detections(spans: list[DetectionSpan], text: str) -> list[DetectionSpan]:
    """Reconcile detections from every detector into non-overlapping spans.

    Spans are ranked highest-priority-first; on overlap the winner keeps the
    contested characters and the loser is clipped to the remainder. The sole
    exception is a contained alternative from the same NER source: same-label
    variants follow normal ranking, while a materially shorter cross-label
    variant yields to the longer surface. Clipping either would manufacture a
    fragment.
    ``text`` is required so a clipped span's hash can be recomputed.
    """
    ranked = sorted(_drop_contained_session_values(spans), key=_selection_key)
    resolved = resolve_overlaps(_drop_contained_model_alternatives(ranked), text)
    domain_intervals: list[tuple[int, int]] | None = None

    def intervals() -> list[tuple[int, int]]:
        # Located once per call and only if some clipped name fragment needs it.
        nonlocal domain_intervals
        if domain_intervals is None:
            from tuomin_gateway.detectors.domain_terms import domain_term_intervals

            domain_intervals = domain_term_intervals(text)
        return domain_intervals

    return [
        span for span in resolved if not _is_generic_clipped_fragment(span, text, intervals)
    ]


def _drop_contained_session_values(spans: list[DetectionSpan]) -> list[DetectionSpan]:
    """A remembered value inside a longer fresh detection yields to it.

    Session values outrank fresh hits, so "5万" (remembered from "罚款5万")
    used to win inside a fresh "人民币5万元" and clip it into "人民币" and "元",
    each with its own placeholder. When a fresh detection fully
    contains the remembered value it is the better boundary: the longer
    surface is protected whole, nothing is fragmented.
    """
    fresh = sorted(
        (span for span in spans if span.source not in _REMEMBERED_SOURCES),
        key=lambda item: (item.start, -item.end),
    )
    if not fresh:
        return spans
    starts = [span.start for span in fresh]
    longest = max(span.length() for span in fresh)
    kept: list[DetectionSpan] = []
    for span in spans:
        if span.source in _REMEMBERED_SOURCES:
            low = bisect_left(starts, span.start - longest)
            high = bisect_right(starts, span.start)
            if any(
                other.start <= span.start
                and other.end >= span.end
                and other.length() > span.length()
                for other in fresh[low:high]
            ):
                continue
        kept.append(span)
    return kept


_REMEMBERED_SOURCES = frozenset({"session_mapping"})


def _is_generic_clipped_fragment(span: DetectionSpan, text: str, intervals=None) -> bool:
    if span.metadata.get("fusion_clipped") is not True:
        return False
    compact = "".join(text[span.start : span.end].split())
    if not any(character.isalnum() for character in compact):
        return True  # punctuation left over from a clip
    if span.label in {"ORG", "ADDRESS"} and len(compact) == 1:
        return True
    if span.label == "AMOUNT" and not any(character.isdigit() for character in compact):
        return True  # "人民币" / "元" around a number claimed by another span
    if span.source == "model" and len(compact) <= 2:
        return True  # "员会": too short to be the entity the model meant
    if span.source in {"model", "session_mapping"}:
        # A clipped remainder that only makes sense as part of a generic
        # phrase ("管理部门" left over from "行政管理部门") is not an entity.
        from tuomin_gateway.detectors.domain_terms import screen_name_span

        if screen_name_span(text, span.start, span.end, span.label, intervals() if intervals else None) is None:
            return True
    return span.label == "ORG" and compact in _GENERIC_CLIPPED_ORG_FRAGMENTS


def _drop_contained_model_alternatives(
    ranked: list[DetectionSpan],
) -> list[DetectionSpan]:
    """Drop lower-ranked model alternatives that describe the same entity.

    Overlapping-window NER can return ``上海市`` and ``上海市建`` (or label the
    ``苏州`` prefix inside one longer company as ADDRESS). Clipping a competing
    boundary would manufacture a fragment. Same-label alternatives retain the
    ranked winner; a materially shorter cross-label alternative yields to its
    containing surface. Partial overlaps and every cross-source overlap still
    use the fail-closed clipping rule.

    Only model spans take part, and a containing span must start within one
    maximum model-span length of the contained one, so both passes look at a
    small window of neighbours instead of every pair (the all-pairs version
    took tens of seconds on large documents and could not be cancelled).
    """
    from tuomin_gateway.cancellation import check as check_cancelled

    models = sorted((span for span in ranked if span.source == "model"), key=lambda item: (item.start, item.end))
    model_starts = [span.start for span in models]
    longest = max((span.length() for span in models), default=0)
    cross_label_contained: set[int] = set()
    for position, shorter in enumerate(models):
        if position % 1024 == 0:
            check_cancelled()
        low = bisect_left(model_starts, shorter.start - longest)
        high = bisect_right(model_starts, shorter.start)
        for longer in models[low:high]:
            if (
                longer is not shorter
                and shorter.label != longer.label
                and longer.start <= shorter.start
                and longer.end >= shorter.end
                and longer.length() >= shorter.length() + 2
            ):
                cross_label_contained.add(id(shorter))
                break

    kept: list[DetectionSpan] = []
    kept_starts: list[int] = []
    kept_models: list[DetectionSpan] = []
    for position, span in enumerate(ranked):
        if position % 1024 == 0:
            check_cancelled()
        if id(span) in cross_label_contained:
            continue
        redundant = False
        if span.source == "model":
            # A kept model span overlapping `span` starts before span.end and
            # no earlier than span.start - longest.
            low = bisect_left(kept_starts, span.start - longest)
            high = bisect_left(kept_starts, span.end)
            redundant = any(
                span.label == existing.label
                and overlaps(span, existing)
                and (
                    (span.start <= existing.start and span.end >= existing.end)
                    or (existing.start <= span.start and existing.end >= span.end)
                )
                for existing in kept_models[low:high]
            )
        if not redundant:
            kept.append(span)
            if span.source == "model":
                index = bisect_right(kept_starts, span.start)
                kept_starts.insert(index, span.start)
                kept_models.insert(index, span)
    return kept


def _selection_key(span: DetectionSpan) -> tuple[int, float, int, int, int, str, str]:
    priority, confidence, length = _rank(span)
    return (-priority, -confidence, -length, span.start, span.end, span.label, span.source)


def _rank(span: DetectionSpan) -> tuple[int, float, int]:
    # A whole private key must never be fragmented by a dictionary/pass span.
    if span.metadata.get("whole_private_key") and span.label == "CREDENTIAL":
        return (110, span.confidence, span.length())
    priority = SOURCE_PRIORITY.get(span.source, 40)
    if span.source == "rule" and span.confidence >= 0.95:
        priority += 5
    return (priority, span.confidence, span.length())


# Re-exported for callers that still import it from fusion.
_overlaps = overlaps
