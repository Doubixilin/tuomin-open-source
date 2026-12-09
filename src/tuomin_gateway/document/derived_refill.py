"""Placeholder location and refill for derived work (跨格式还原).

A user hands redacted material to an online AI, the AI produces a NEW file
(Word / PPT / Excel / Markdown ...) that quotes some placeholders, and the user
restores it locally with the mapping of the original redaction. The AI may
have mangled the placeholders on the way (Markdown escapes, full-width
characters, zero-width joiners, lower case ...). This module finds every
placeholder-shaped fragment, normalises the ones whose owner is unambiguous,
and fails closed on everything else:

- a fragment that normalises to a placeholder of THIS mapping is a match;
  non-exact forms (``kind != "exact"``) are only refilled after the user
  confirms them (``confirm_normalized``);
- a fragment that normalises to a well-formed placeholder outside the mapping
  is ``unknown`` and blocks;
- a placeholder-looking fragment that cannot be normalised is ``altered`` and
  blocks (same口径 as ``placeholders.find_altered_placeholders``).

The strict refill contract in ``refill.py`` / ``placeholders.py`` is untouched.
"""
from __future__ import annotations

import html as _html
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

from tuomin_gateway.placeholders import PLACEHOLDER_RE, find_altered_placeholders
from tuomin_gateway.schemas import MappingEntry

KIND_EXACT = "exact"
# Table order of the spec: a fragment carrying several features takes the
# first one listed here (after exact).
KIND_ORDER = (
    "entity",
    "escaped",
    "fullwidth",
    "zero_width",
    "spacing",
    "case",
    "separator",
    "bracket",
    "bare",
)
KIND_TEXT = {
    "entity": "HTML 实体",
    "escaped": "转义符",
    "fullwidth": "全角括号",
    "zero_width": "零宽字符",
    "spacing": "空格",
    "case": "大小写",
    "separator": "分隔符",
    "bracket": "括号",
    "bare": "缺尖括号",
}

STATUS_OK = "ok"
STATUS_BLOCKED = "blocked"
STATUS_NEEDS_CONFIRMATION = "needs_confirmation"
REASON_NORMALIZED = "normalized"
REASON_EMPTY = "empty"

_ZERO_WIDTH = "​‌‍⁠﻿"
_ZERO_WIDTH_RE = re.compile(f"[{_ZERO_WIDTH}]")
_INNER_SPACE = " \t　"
_ANGLE_OPEN = ("<", "&lt;", "\\<", "＜")
_ANGLE_CLOSE = (">", "&gt;", "\\>", "＞")
_OPEN = r"&lt;|\\<|<|＜|【|\\\[|\[|〈|《|「|\\\{|\{"
_CLOSE = r"&gt;|\\>|>|＞|】|\\\]|\]|〉|》|」|\\\}|\}"
# Inner characters a damaged placeholder may carry: ASCII and full-width
# letters/digits/underscore/hyphen, Markdown backslashes, inline whitespace
# (no line breaks) and zero-width characters.
_INNER = r"[A-Za-z0-9_\-\\ \t　" + _ZERO_WIDTH + r"Ａ-Ｚａ-ｚ０-９＿－]{1,64}"
_BRACKETED = rf"(?P<open>{_OPEN})(?P<inner>{_INNER}?)(?P<close>{_CLOSE})"
# Bare tokens: BARE_PLACEHOLDER_RE shape, but with ASCII-only boundaries so a
# token glued to Chinese text (常见于中文正文) is still found. Markdown often
# escapes the underscores (``ORG\_001``), so ``\_`` counts as ``_``. Only ever
# a match when the bracketed form is in ``known``.
_BARE_TOKEN = r"[A-Z](?:[A-Z0-9]|\\?_)*\\?_\d{3,}"
_BARE = rf"(?<![A-Za-z0-9_<\\])(?P<bare>{_BARE_TOKEN})(?![A-Za-z0-9_>\\])"
_SCAN_RE = re.compile(rf"{_BRACKETED}|{_BARE}")
_BARE_SCAN_RE = re.compile(_BARE)
# Half-bracketed placeholders (``<ORG_001`` / ``ORG_001>``): the AI dropped one
# bracket. Their owner is guessable but not certain, so they are ``altered``
# (blocking) rather than silently left behind.
_HALF_RE = re.compile(
    rf"(?:<|＜|&lt;|\\<)\s*{_BARE_TOKEN}(?![\dA-Za-z_])(?!\s*(?:>|＞|&gt;|\\>))"
    rf"|(?<![<＜A-Za-z0-9_;\\])(?<!\\<){_BARE_TOKEN}\s*(?:>|＞|&gt;|\\>)"
)
# Label segments may be separated by ``-`` / ``_`` / inline whitespace, which
# all fold to ``_`` (``<BANK-ACCOUNT-001>`` → ``<BANK_ACCOUNT_001>``).
_CANONICAL_INNER_RE = re.compile(r"([A-Z][A-Z0-9]*?(?:[-_\s]+[A-Z0-9]+?)*?)[-_\s]*(\d{3,})")
_LABEL_SEPARATOR_RE = re.compile(r"[-_\s]+")
_LABEL_RE = re.compile(r"<([A-Z][A-Z0-9_]*)_\d{3,}>")
_FULLWIDTH_RE = re.compile("[！-～]")
_HTML_HEADING_RE = re.compile(r"\s*[hH][1-6]\s*")


@dataclass(frozen=True)
class PlaceholderMatch:
    start: int
    end: int
    placeholder: str  # canonical form, e.g. <ORG_001>
    kind: str
    # False for non-angle brackets (【】 [] 《》 …) and bare tokens: forms that
    # also occur in ordinary prose (standard numbers such as 《GB50300-2013》).
    angle: bool = field(default=True, compare=False)


@dataclass(frozen=True)
class LocateResult:
    matches: list[PlaceholderMatch] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)  # canonical forms, sorted
    altered: list[str] = field(default_factory=list)  # raw fragments, sorted
    # Every occurrence behind ``unknown`` (positions + kind), so callers can
    # tell an exact unknown placeholder from a damaged one.
    unknown_matches: list[PlaceholderMatch] = field(default_factory=list)

    @property
    def normalized(self) -> dict[str, int]:
        return normalized_counts(self.matches)


@dataclass(frozen=True)
class DerivedTextResult:
    status: str  # ok | blocked | needs_confirmation
    text: str | None
    restored_count: int = 0
    normalized: dict[str, int] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    error_types: list[str] = field(default_factory=list)
    diff: dict[str, list[str]] = field(default_factory=dict)
    residual: int = 0


def normalized_counts(matches: list[PlaceholderMatch]) -> dict[str, int]:
    counts = Counter(match.kind for match in matches if match.kind != KIND_EXACT)
    return {kind: counts[kind] for kind in KIND_ORDER if counts[kind]}


def _canonical_of(cleaned: str) -> str | None:
    match = _CANONICAL_INNER_RE.fullmatch(cleaned)
    if match is None:
        return None
    return f"<{_LABEL_SEPARATOR_RE.sub('_', match.group(1))}_{match.group(2)}>"


def _canonical(inner: str, known: set[str] | None = None) -> tuple[str | None, str]:
    """Normalise a fragment's inner text; returns (canonical or None, compact).

    Whitespace between label segments folds to ``_`` like ``-`` does
    (``<BANK ACCOUNT 001>`` → ``<BANK_ACCOUNT_001>``). When that form is not in
    ``known`` but the whitespace-deleted one is (``<OR G_001>``), the latter
    wins. ``compact`` is the whitespace-free text used for the altered check.
    """
    cleaned = _ZERO_WIDTH_RE.sub("", inner)
    cleaned = unicodedata.normalize("NFKC", cleaned)
    cleaned = cleaned.replace("\\", "").strip().upper()
    compact = re.sub(r"\s+", "", cleaned)
    canonical = _canonical_of(cleaned)
    if known and canonical not in known:
        alternative = _canonical_of(compact)
        if alternative in known:
            return alternative, compact
    return canonical, compact


def _bracketed_kind(open_: str, inner: str, close: str, canonical: str, *, html: bool) -> str:
    fragment = open_ + inner + close
    angle = open_ in _ANGLE_OPEN and close in _ANGLE_CLOSE
    features = set()
    if not html and ("&lt;" in (open_, close) or "&gt;" in (open_, close)):
        features.add("entity")
    if "\\" in fragment:
        features.add("escaped")
    if _FULLWIDTH_RE.search(fragment):
        features.add("fullwidth")
    if _ZERO_WIDTH_RE.search(inner):
        features.add("zero_width")
    if any(char in inner for char in _INNER_SPACE):
        features.add("spacing")
    folded = unicodedata.normalize("NFKC", _ZERO_WIDTH_RE.sub("", inner))
    if any(char.islower() for char in folded):
        features.add("case")
    plain = re.sub(r"\s+", "", folded.replace("\\", "")).upper()
    if f"<{plain}>" != canonical:
        features.add("separator")
    if not angle:
        features.add("bracket")
    return next((kind for kind in KIND_ORDER if kind in features), KIND_EXACT)


def locate_placeholders(text: str, known: set[str] | None, *, html: bool = False) -> LocateResult:
    """Scan ``text`` left to right for non-overlapping placeholder fragments.

    ``known`` is the mapping's placeholder set; ``None`` (candidate statistics)
    accepts every fragment that normalises to a well-formed placeholder except
    bare tokens, which are only ever recognised against a known mapping (a
    bare ``ISO_9001`` in prose must not count as a placeholder).
    """
    known_labels = {m.group(1) for m in (_LABEL_RE.fullmatch(p) for p in (known or ())) if m}
    matches: list[PlaceholderMatch] = []
    unknown_matches: list[PlaceholderMatch] = []
    altered: set[str] = set()
    masked: list[tuple[int, int]] = []
    position = 0
    while True:
        found = _SCAN_RE.search(text, position)
        if found is None:
            break
        start, end = found.start(), found.end()
        if found.group("bare") is not None:
            token = found.group("bare")
            canonical = f"<{token.replace(chr(92), '')}>"
            if known is not None and canonical in known:
                kind = "escaped" if "\\" in token else "bare"
                matches.append(PlaceholderMatch(start, end, canonical, kind, angle=False))
                masked.append((start, end))
                position = end
            elif "\\" in token:
                # ``ORG\_001`` outside the mapping: same口径 as an unescaped bare
                # token (altered), which find_altered_placeholders cannot see.
                altered.add(token)
                masked.append((start, end))
                position = end
            else:
                # Left in place: find_altered_placeholders reports it (or not)
                # exactly as before.
                position = start + 1
            continue
        open_, inner, close = found.group("open"), found.group("inner"), found.group("close")
        angle = open_ in _ANGLE_OPEN and close in _ANGLE_CLOSE
        canonical, cleaned = _canonical(inner, known)
        if canonical is None:
            if html and open_ == "<" and close == ">" and _HTML_HEADING_RE.fullmatch(inner):
                # <h1> … <h6> in HTML source are markup, not damaged placeholders.
                masked.append((start, end))
                position = end
            elif angle and (find_altered_placeholders(f"<{cleaned}>") or _canonical_of(cleaned)):
                # Includes ``<O RG_001>``-like spellings that only normalise
                # with the whitespace deleted but match nothing known.
                altered.add(found.group(0))
                masked.append((start, end))
                position = end
            else:
                position = start + 1
            continue
        kind = _bracketed_kind(open_, inner, close, canonical, html=html)
        if known is None or canonical in known:
            matches.append(PlaceholderMatch(start, end, canonical, kind, angle=angle))
        else:
            label = _LABEL_RE.fullmatch(canonical).group(1)
            if not angle and label not in known_labels:
                # 【GB_50010】/ [ISO_9001]: a non-angle bracket with a label this
                # mapping never produced is ordinary prose, not a placeholder.
                position = start + 1
                continue
            unknown_matches.append(PlaceholderMatch(start, end, canonical, kind, angle=angle))
        masked.append((start, end))
        position = end

    if masked:
        pieces: list[str] = []
        cursor = 0
        for start, end in masked:
            pieces.append(text[cursor:start])
            pieces.append(" " * (end - start))
            cursor = end
        pieces.append(text[cursor:])
        rest = "".join(pieces)
    else:
        rest = text
    altered.update(find_altered_placeholders(rest))
    altered.update(found.group(0) for found in _HALF_RE.finditer(rest))
    return LocateResult(
        matches=matches,
        unknown=sorted({match.placeholder for match in unknown_matches}),
        altered=sorted(altered),
        unknown_matches=unknown_matches,
    )


def residual_count(text: str, *, html: bool = False, known: set[str] | None = None) -> int:
    """Placeholder-looking fragments still present (0 after a clean refill).

    Pass the mapping as ``known`` so the scan follows the same rules as the
    refill: non-angle brackets whose label the mapping never produced
    (《GB50300-2013》, [ISO9001]) are prose, not residue. Without ``known``
    only angle-form placeholders and altered fragments count.
    """
    located = locate_placeholders(text, known, html=html)
    if known is None:
        return sum(1 for match in located.matches if match.angle) + len(located.altered)
    return len(located.matches) + len(located.unknown_matches) + len(located.altered)


def may_contain_placeholder(text: str, *, html: bool = False) -> bool:
    """Cheap pre-filter for candidate statistics: anything placeholder-shaped,
    including bare tokens that only a mapping can confirm."""
    located = locate_placeholders(text, None, html=html)
    return bool(located.matches or located.altered) or _BARE_SCAN_RE.search(text) is not None


def decide(
    located: LocateResult,
    *,
    confirm_normalized: bool,
    confirm_empty: bool,
) -> tuple[str, list[str], list[str]]:
    """Shared policy: returns ``(status, reasons, error_types)``."""
    error_types = (["unknown_placeholder"] if located.unknown else []) + (
        ["altered_placeholder"] if located.altered else []
    )
    if error_types:
        return STATUS_BLOCKED, [], error_types
    variants = sum(1 for match in located.matches if match.kind != KIND_EXACT)
    exact = len(located.matches) - variants
    reasons: list[str] = []
    if variants and not confirm_normalized:
        reasons.append(REASON_NORMALIZED)
    if exact + (variants if confirm_normalized else 0) == 0 and not confirm_empty:
        reasons.append(REASON_EMPTY)
    if reasons:
        return STATUS_NEEDS_CONFIRMATION, reasons, []
    return STATUS_OK, [], []


def substitute_matches(
    text: str,
    matches: list[PlaceholderMatch],
    values: dict[str, str],
    *,
    html: bool = False,
) -> str:
    """Replace located fragments right to left in one pass (values never rescanned)."""
    result = text
    for match in sorted(matches, key=lambda item: item.start, reverse=True):
        value = values[match.placeholder]
        if html:
            # quote=True: a placeholder may sit inside an attribute value
            # (<a title="<ORG_001>">); an original value with a quote must not
            # break out of it. Harmless in text content.
            value = _html.escape(value, quote=True)
        result = result[: match.start] + value + result[match.end :]
    return result


def refill_text_derived(
    text: str,
    entries: list[MappingEntry],
    *,
    html: bool = False,
    confirm_normalized: bool = False,
    confirm_empty: bool = False,
) -> DerivedTextResult:
    """Restore a derived text file (Markdown / CSV / HTML ...).

    Subset use and repeats are normal. Unknown or altered fragments block;
    variant spellings and an empty restore need explicit confirmation. On any
    status but ``ok`` the text is None — no partial result ever escapes.
    """
    values = {entry.placeholder: entry.original_value for entry in entries}
    located = locate_placeholders(text, set(values), html=html)
    normalized = located.normalized
    status, reasons, error_types = decide(
        located, confirm_normalized=confirm_normalized, confirm_empty=confirm_empty
    )
    if status == STATUS_BLOCKED:
        return DerivedTextResult(
            status=status,
            text=None,
            normalized=normalized,
            error_types=error_types,
            diff={"unknown": located.unknown, "altered": located.altered},
        )
    if status == STATUS_NEEDS_CONFIRMATION:
        return DerivedTextResult(status=status, text=None, normalized=normalized, reasons=reasons)
    restored = substitute_matches(text, located.matches, values, html=html)
    return DerivedTextResult(
        status=STATUS_OK,
        text=restored,
        restored_count=len(located.matches),
        normalized=normalized,
        residual=residual_count(restored, html=html, known=set(values)),
    )


def normalized_summary(normalized: dict) -> str:
    """Chinese summary such as「全角括号 2 处、转义符 1 处」."""
    parts = []
    for kind in KIND_ORDER:
        count = int((normalized or {}).get(kind) or 0)
        if count:
            parts.append(f"{KIND_TEXT[kind]} {count} 处")
    return "、".join(parts)


def residual_warning(residual: int) -> dict[str, object] | None:
    if residual <= 0:
        return None
    return {
        "code": "residual_placeholder",
        "message": f"还原后仍有 {residual} 处像占位符的文字，请检查",
    }
