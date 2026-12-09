"""Short names that refer to the same party as a full name.

A contract introduces its parties once in full and then uses a short form:
"示例建筑第八工程局有限公司（以下简称“示例八局”）", or simply writes "星河" after
"星河新能源". Placeholdered separately, the full and short names look like two
different parties to whoever reads the redacted text. This module finds those
pairs; the session redactor then gives the short name a placeholder derived from
the full name's (``<ORG_001>`` -> ``<ORG_001_ALIAS_001>``), so the link survives
redaction while each spelling still refills to exactly what was written.

Two sources:

- declarations in the text: "（以下简称 / 简称 / 下称 “X”）" right after a name;
- prefixes among detected organisation names: "星河" when exactly one detected
  name ("星河新能源") starts with it. Two unrelated names sharing the prefix
  make it ambiguous, and nothing is linked.
"""
from __future__ import annotations

import re

from tuomin_gateway.detectors.base import BaseDetector
from tuomin_gateway.schemas import DetectionSpan

_ORG_LABELS = frozenset({"ORG", "SUPPLIER", "CUSTOMER"})
_QUOTE_OPEN = "“\"「『‘'"
_QUOTE_CLOSE = "”\"」』’'"
_DECLARATION = re.compile(
    r"[（(]\s*(?:以下|下文)?\s*(?:简称|称|统称)\s*(?:为)?\s*[:：]?\s*"
    r"[" + re.escape(_QUOTE_OPEN) + r"]?\s*"
    r"([^\s" + re.escape(_QUOTE_OPEN + _QUOTE_CLOSE) + r"（）()，,。；;：:]{2,20}?)\s*"
    r"[" + re.escape(_QUOTE_CLOSE) + r"]?\s*[）)]"
)
# What may precede a declaration as the full name: the run of name characters
# right before the bracket, back to the previous delimiter.
_NAME_STOP = set(" \t\r\n:：，,。；;、（）()“”\"'「」『』【】[]")
_FULL_NAME_ENDINGS = (
    "有限公司", "有限责任公司", "股份有限公司", "公司", "集团", "局", "院", "所", "中心", "厂",
    "行", "社", "会", "站", "部", "银行", "支行", "分行", "事务所", "合伙企业",
)
# A "short name" that is really a role ("甲方", "发包人") is not an alias.
_ROLE_ALIASES = frozenset({
    "甲方", "乙方", "丙方", "丁方", "发包人", "承包人", "分包人", "监理人", "设计人", "业主", "发包方",
    "承包方", "分包方", "总包方", "买方", "卖方", "供方", "需方", "出租方", "承租方", "委托方", "受托方",
    "贷款人", "借款人", "担保人", "保证人", "本公司", "我方", "对方", "招标人", "投标人", "中标人",
})


def declared_aliases(text: str) -> dict[str, str]:
    """``{short name: full name}`` from "（以下简称“X”）" declarations."""
    found: dict[str, str] = {}
    for match in _DECLARATION.finditer(text):
        alias = match.group(1).strip()
        if alias in _ROLE_ALIASES or len(alias) < 2:
            continue
        end = match.start()
        start = end
        while start > 0 and end - start < 60 and text[start - 1] not in _NAME_STOP:
            start -= 1
        full = text[start:end].strip()
        if len(full) <= len(alias) or not full.endswith(_FULL_NAME_ENDINGS):
            continue
        found.setdefault(alias, full)
    return found


def prefix_aliases(names: list[tuple[str, str]]) -> dict[str, str]:
    """``{short: full}`` for detected org names that are a prefix of exactly
    one longer detected name chain. ``names`` holds ``(label, value)``."""
    values = sorted({value for label, value in names if label in _ORG_LABELS and len(value) >= 2}, key=len)
    found: dict[str, str] = {}
    for short in values:
        if short in _ROLE_ALIASES:
            continue
        longer = [value for value in values if len(value) > len(short) and value.startswith(short)]
        if not longer:
            continue
        longest = max(longer, key=len)
        # Every candidate must lie on one chain (星河 < 星河新能源 < 星河新能源有限公司);
        # 星河置地 next to 星河新能源 is two companies, so nothing is linked.
        if all(longest.startswith(value) for value in longer):
            found[short] = longest
    return found


class AliasDetector(BaseDetector):
    """Marks every occurrence of a known short name, pointing at its full name.

    Runs as a dictionary-strength detector so the link wins over a bare model
    hit on the same characters; it never fires inside a longer occurrence of
    the full name itself.
    """

    name = "dictionary"
    version = "aliases-2026.12.09"

    def __init__(self, aliases: dict[str, str], labels: dict[str, str] | None = None) -> None:
        self.aliases = {alias: full for alias, full in aliases.items() if alias and full and alias != full}
        self.labels = labels or {}
        self._pattern = (
            re.compile("|".join(re.escape(alias) for alias in sorted(self.aliases, key=len, reverse=True)))
            if self.aliases
            else None
        )

    def detect(self, text: str) -> list[DetectionSpan]:
        if self._pattern is None:
            return []
        full_spans = [
            (match.start(), match.end())
            for full in set(self.aliases.values())
            for match in re.finditer(re.escape(full), text)
        ]
        spans: list[DetectionSpan] = []
        for match in self._pattern.finditer(text):
            start, end = match.span()
            if any(left <= start and end <= right for left, right in full_spans):
                continue  # part of the full name, not a separate mention
            alias = match.group(0)
            spans.append(
                self.make_span(
                    text=text,
                    start=start,
                    end=end,
                    label=self.labels.get(alias, "ORG"),
                    confidence=0.97,
                    risk_level="high",
                    metadata={"alias_of": self.aliases[alias]},
                )
            )
        return spans
