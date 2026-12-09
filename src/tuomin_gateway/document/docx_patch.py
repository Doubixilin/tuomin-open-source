"""Pure-standard-library DOCX OOXML text patching and safe refill."""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from tuomin_gateway.document.derived_refill import (
    STATUS_BLOCKED,
    STATUS_NEEDS_CONFIRMATION,
    LocateResult,
    PlaceholderMatch,
    decide,
    locate_placeholders,
    normalized_counts,
    residual_count,
    residual_warning,
)
from tuomin_gateway.placeholders import PLACEHOLDER_RE, find_altered_placeholders

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _qn(name: str) -> str:
    return f"{{{_W}}}{name}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


@dataclass(frozen=True)
class TextNodeRef:
    part: str
    paragraph: int
    node: int
    start: int
    text: str


@dataclass(frozen=True)
class ParagraphText:
    part: str
    index: int
    text: str
    nodes: tuple[TextNodeRef, ...]
    # Table cell paragraphs only: header text of the column (first row), used
    # as a rule clue for bare values such as an account number.
    context: tuple[str, ...] = ()


_DOCX_ERROR_MESSAGES = {
    "not_a_package": "不是有效的 Word 文档",
    "encrypted_package": "文件设置了打开密码，请先去掉密码",
    "digital_signature": "文件带数字签名，改写会使签名失效，请先移除签名",
    "smartart_present": "文件含 SmartArt，暂不支持原格式脱敏，请先转为文本或图片",
    "ole_object_present": "文件含 OLE 嵌入对象（如 WPS 公式），可选择「移除嵌入对象后继续」",
    "tracked_changes": "文件含修订记录",
    "comments_present": "文件含批注",
    "notes_present": "文件含脚注或尾注",
}


class DocxUnsupportedError(ValueError):
    code: str

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        text = message or _DOCX_ERROR_MESSAGES.get(code)
        super().__init__(f"{code}: {text}" if text else code)


_TEXT_TAGS = ("t", "delText")  # deleted text of tracked changes is still text in the file
_AUTHOR_ATTRIBUTES = ("author", "initials")
_W15 = "http://schemas.microsoft.com/office/word/2012/wordml"


def _open(data: bytes) -> zipfile.ZipFile:
    try:
        package = zipfile.ZipFile(io.BytesIO(data))
        package.infolist()
        return package
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise DocxUnsupportedError("not_a_package", "Not a valid DOCX package") from exc


def _patchable_parts(names: list[str]) -> list[str]:
    # Body, headers/footers, plus comments, footnotes and endnotes: all are
    # ordinary w:p paragraphs and all can carry sensitive text.
    pattern = re.compile(r"word/(?:header|footer)\d*\.xml$|word/(?:comments|footnotes|endnotes)\.xml$")
    return [name for name in names if name == "word/document.xml" or pattern.fullmatch(name)]


def _parse(raw: bytes, part: str) -> ET.Element:
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid XML part: {part}") from exc


def _text_tags() -> tuple[str, ...]:
    return tuple(_qn(tag) for tag in _TEXT_TAGS)


def _has_nonempty_text(root: ET.Element) -> bool:
    tags = _text_tags()
    return any((node.text or "").strip() for node in root.iter() if node.tag in tags)


def _anonymize_authors(root: ET.Element) -> int:
    """Replace comment / revision author names irreversibly; returns the count."""
    count = 0
    for node in root.iter():
        for attribute in _AUTHOR_ATTRIBUTES:
            for namespace in (_W, _W15):
                key = f"{{{namespace}}}{attribute}"
                if node.get(key):
                    node.set(key, "匿名" if attribute == "author" else "")
                    count += 1
    return count


def _own_text_nodes(paragraph: ET.Element) -> list[ET.Element]:
    """A paragraph's own ``w:t`` nodes, excluding nested textbox content.

    VML/DrawingML text boxes nest full ``w:p`` structures inside the host
    paragraph (``w:p > w:r > w:pict/w:drawing > … > w:txbxContent > w:p``).
    A plain ``iter(w:t)`` would count the nested paragraph's text in BOTH the
    host and the nested paragraph — double-covering it in detection and
    corrupting coordinates when both get patched (observed on a real contract
    cover page: patching the host shrank the nested paragraph's nodes, then
    the nested replacement failed its range check). Nested textbox paragraphs
    are enumerated as their own paragraphs and patched there.
    """
    return [node for node, _ in _own_text_nodes_keyed(paragraph)]


_REVISION_TAGS = frozenset(_qn(tag) for tag in ("ins", "del", "moveFrom", "moveTo"))


def _own_text_nodes_keyed(paragraph: ET.Element) -> list[tuple[ET.Element, tuple[str, int]]]:
    """``_own_text_nodes`` plus each node's revision key.

    The key is the node's tag (``t`` / ``delText``) and the identity of its
    nearest tracked-change wrapper (``w:ins`` / ``w:del`` / ``w:moveFrom`` /
    ``w:moveTo``; 0 when none). A placeholder whose text spans nodes with
    different keys was assembled across a revision boundary (e.g. a reviewer
    deleted ``1>`` and inserted ``2>``): neither the accepted nor the rejected
    view necessarily shows it, so it must never be refilled.
    """
    nodes: list[tuple[ET.Element, tuple[str, int]]] = []
    tags = _text_tags()

    def walk(element: ET.Element, revision: int) -> None:
        for child in list(element):
            if child.tag == _qn("txbxContent"):
                continue
            if child.tag in tags:
                nodes.append((child, (child.tag, revision)))
                continue
            walk(child, id(child) if child.tag in _REVISION_TAGS else revision)

    walk(paragraph, 0)
    return nodes


def _crosses_revision(keys: list[tuple[str, int]], texts: list[str], start: int, end: int) -> bool:
    """True when the paragraph span ``[start, end)`` covers text nodes of
    different revision keys (see ``_own_text_nodes_keyed``)."""
    offset = 0
    seen: set[tuple[str, int]] = set()
    for key, text in zip(keys, texts):
        if offset < end and offset + len(text) > start:
            seen.add(key)
        offset += len(text)
    return len(seen) > 1


def _notes_have_text(root: ET.Element) -> bool:
    for note in list(root):
        if _local(note.tag) not in {"footnote", "endnote"}:
            continue
        if note.get(_qn("type"), "") in {"separator", "continuationSeparator"}:
            continue
        if any((node.text or "").strip() for node in note.iter(_qn("t"))):
            return True
    return False


def _contains_smartart(root: ET.Element) -> bool:
    for frame in root.iter():
        if _local(frame.tag) != "graphicFrame":
            continue
        if any("diagram" in node.tag.lower() or "dgm" in node.tag.lower() for node in frame.iter()):
            return True
    return False


def probe_docx(data: bytes, allow_ole_strip: bool = False) -> list[dict[str, str]]:
    with _open(data) as package:
        names = package.namelist()
        name_set = set(names)
        if "word/document.xml" not in name_set:
            raise DocxUnsupportedError("not_a_package", "DOCX package lacks word/document.xml")
        if "EncryptionInfo" in name_set or any(name.endswith("/EncryptionInfo") for name in names):
            raise DocxUnsupportedError("encrypted_package")
        if any(name.lower().startswith("_xmlsignatures/") for name in names):
            raise DocxUnsupportedError("digital_signature")

        roots: list[tuple[str, ET.Element]] = []
        for part in _patchable_parts(names):
            roots.append((part, _parse(package.read(part), part)))
        document = next(root for part, root in roots if part == "word/document.xml")
        all_roots = list(roots)
        warnings: list[dict[str, str]] = []
        if any(root.find(f".//{_qn(kind)}") is not None for _, root in roots for kind in ("ins", "del", "moveFrom", "moveTo")):
            warnings.append({"code": "tracked_changes_patched", "message": "修订记录里插入和删除的文字已一并脱敏与回填；接受或拒绝修订后内容保持一致"})
        if "word/comments.xml" in name_set and any(_has_nonempty_text(root) for part, root in roots if part == "word/comments.xml"):
            warnings.append({"code": "comments_patched", "message": "批注正文已纳入脱敏与回填范围"})
        if any(part in {"word/footnotes.xml", "word/endnotes.xml"} and _notes_have_text(root) for part, root in roots):
            warnings.append({"code": "notes_patched", "message": "脚注和尾注已纳入脱敏与回填范围"})
        if any(node.get(_qn("author")) or node.get(f"{{{_W15}}}author") for _, root in roots for node in root.iter()) or "word/people.xml" in name_set:
            warnings.append({"code": "authors_anonymized", "message": "批注与修订的作者名会改为「匿名」，回填不会恢复作者名"})
        # Text boxes: their paragraphs are ordinary nested w:p and ARE covered
        # by extraction/patching (engine test proves it), so text-bearing boxes
        # are patched with a warning instead of being blocked. Empty shape-only
        # boxes carry no text and need no warning.
        has_textbox = any(
            root.find(f".//{_qn('txbxContent')}") is not None for _, root in all_roots
        )
        if has_textbox:
            textbox_has_text = any(
                _has_nonempty_text(box)
                for _, root in all_roots
                for box in root.iter(_qn("txbxContent"))
            )
            if textbox_has_text:
                warnings.append({"code": "textbox_patched", "message": "文本框文本已纳入脱敏与回填范围"})
        if any(_contains_smartart(root) for _, root in roots):
            raise DocxUnsupportedError("smartart_present")
        # OLE 嵌入对象（WPS 公式、嵌入表格等）：二进制黑盒无法脱敏，默认
        # fail-closed 拒绝；allow_ole_strip 时降级为"整体移除对象"——删除是
        # 彻底的（.bin、关系、内容类型、w:object 子树全部清除），无残留泄漏面。
        ole_object_count = sum(
            1 for _, root in all_roots for node in root.iter() if _local(node.tag) == "object"
        )
        ole_ref_count = sum(
            1 for _, root in all_roots for node in root.iter() if _local(node.tag).lower() == "oleobject"
        )
        has_stray_ole = ole_ref_count > 0 and ole_object_count == 0
        if ole_object_count or has_stray_ole:
            # 游离 oleObject（不在 w:object 内）是未识别的形态，剥离也不能放行
            if has_stray_ole or not allow_ole_strip:
                raise DocxUnsupportedError("ole_object_present")
            warnings.append({
                "code": "ole_stripped",
                "message": f"已移除 {ole_object_count} 个 OLE 嵌入对象（公式/嵌入对象），正文脱敏与回填不受影响",
            })

        if any(any(_local(node.tag) in {"fldSimple", "instrText"} for node in root.iter()) for _, root in roots):
            warnings.append({"code": "field_codes", "message": "Field codes are preserved but not patched"})
        if any(name.startswith("word/media/") and not name.endswith("/") for name in names):
            warnings.append({"code": "images_present", "message": "Embedded images are preserved but not inspected"})
        return warnings


def _strip_ole_from_roots(roots: dict[str, tuple[ET.Element, bytes]]) -> int:
    """移除所有 ``w:object`` 子树（OLE 对象及其预览形状），返回移除数量。"""
    removed = 0
    for root, _ in roots.values():
        parents = {child: parent for parent in root.iter() for child in list(parent)}
        for node in [n for n in root.iter() if _local(n.tag) == "object"]:
            parent = parents.get(node)
            if parent is not None:
                parent.remove(node)
                removed += 1
    return removed


def _clean_rels_for_ole_strip(raw: bytes) -> bytes | None:
    """删除指向 embeddings 的关系条目；无改动返回 None。"""
    ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    root = ET.fromstring(raw)
    removed = False
    for rel in list(root):
        if "embeddings/" in rel.get("Target", ""):
            root.remove(rel)
            removed = True
    if not removed:
        return None
    ET.register_namespace("", ns)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _clean_content_types_for_ole_strip(raw: bytes) -> bytes | None:
    """删除 embeddings 部件的内容类型声明；无改动返回 None。"""
    ns = "http://schemas.openxmlformats.org/package/2006/content-types"
    root = ET.fromstring(raw)
    removed = False
    for element in list(root):
        if element.get("PartName", "").startswith("/word/embeddings/"):
            root.remove(element)
            removed = True
    if not removed:
        return None
    ET.register_namespace("", ns)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _table_headers(root: ET.Element) -> dict[int, tuple[str, ...]]:
    """id(paragraph) → its column's header (same column in the table's first row).

    Columns are counted with gridSpan so merged cells keep alignment; nested
    tables are visited later and override their outer table's header.
    """
    def columns(row: ET.Element):
        column = 0
        for cell in row:
            if cell.tag != _qn("tc"):
                continue
            yield column, cell
            span = cell.find(f"{_qn('tcPr')}/{_qn('gridSpan')}")
            try:
                column += max(1, int(span.get(_qn("val"), "1"))) if span is not None else 1
            except ValueError:
                column += 1

    result: dict[int, tuple[str, ...]] = {}
    for table in root.iter(_qn("tbl")):
        rows = [child for child in table if child.tag == _qn("tr")]
        if len(rows) < 2:
            continue
        headers = {column: "".join(node.text or "" for node in cell.iter(_qn("t"))).strip() for column, cell in columns(rows[0])}
        for row in rows[1:]:
            for column, cell in columns(row):
                header = headers.get(column, "")
                if not header or any(ch.isdigit() for ch in header):
                    continue
                for paragraph in cell.iter(_qn("p")):
                    result[id(paragraph)] = (header,)
    return result


def _paragraphs_from_root(part: str, root: ET.Element) -> list[ParagraphText]:
    result: list[ParagraphText] = []
    headers = _table_headers(root)
    for paragraph_index, paragraph in enumerate(root.iter(_qn("p"))):
        refs: list[TextNodeRef] = []
        pieces: list[str] = []
        offset = 0
        for node_index, node in enumerate(_own_text_nodes(paragraph)):
            text = node.text or ""
            refs.append(TextNodeRef(part, paragraph_index, node_index, offset, text))
            pieces.append(text)
            offset += len(text)
        result.append(ParagraphText(part, paragraph_index, "".join(pieces), tuple(refs), headers.get(id(paragraph), ())))
    return result


def extract_paragraph_texts(data: bytes, allow_ole_strip: bool = False) -> list[ParagraphText]:
    probe_docx(data, allow_ole_strip=allow_ole_strip)
    result: list[ParagraphText] = []
    with _open(data) as package:
        for part in _patchable_parts(package.namelist()):
            result.extend(_paragraphs_from_root(part, _parse(package.read(part), part)))
    return result


def _register_namespaces(raw: bytes) -> None:
    try:
        for _, pair in ET.iterparse(io.BytesIO(raw), events=("start-ns",)):
            prefix, uri = pair
            if prefix != "xml" and not re.fullmatch(r"ns\d+", prefix or ""):
                ET.register_namespace(prefix or "", uri)
    except (ET.ParseError, ValueError):
        pass
    ET.register_namespace("w", _W)


def _serialize(root: ET.Element, original: bytes) -> bytes:
    _register_namespaces(original)
    declaration = original.lstrip().startswith(b"<?xml")
    return ET.tostring(root, encoding="utf-8", xml_declaration=declaration)


def _rebuild(
    package: zipfile.ZipFile, changed: dict[str, bytes], drop: frozenset[str] = frozenset()
) -> tuple[bytes, dict[str, str]]:
    output = io.BytesIO()
    hashes: dict[str, str] = {}
    with zipfile.ZipFile(output, "w") as target:
        for info in package.infolist():
            if info.filename in drop:
                continue
            original = package.read(info.filename)
            payload = changed.get(info.filename, original)
            target.writestr(info, payload, compress_type=info.compress_type)
            if info.filename not in changed:
                hashes[info.filename] = hashlib.sha256(original).hexdigest()
    return output.getvalue(), hashes


def _run_properties(paragraph: ET.Element, text_node: ET.Element) -> bytes:
    parents = {child: parent for parent in paragraph.iter() for child in list(parent)}
    current = parents.get(text_node)
    while current is not None and current.tag != _qn("r"):
        current = parents.get(current)
    if current is None:
        return b""
    properties = current.find(_qn("rPr"))
    return ET.tostring(properties, encoding="utf-8") if properties is not None else b""


def redact_docx(data: bytes, replacements: list[dict], allow_ole_strip: bool = False) -> dict:
    base_warnings = probe_docx(data, allow_ole_strip=allow_ole_strip)
    ledger: list[dict] = []
    warnings: list[dict[str, str]] = list(base_warnings)
    grouped: dict[tuple[str, int], list[dict]] = {}
    for replacement in replacements:
        try:
            part = str(replacement["part"])
            paragraph = int(replacement["paragraph"])
            start = int(replacement["start"])
            end = int(replacement["end"])
            placeholder = str(replacement["placeholder"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Invalid DOCX replacement") from exc
        if start >= end or not PLACEHOLDER_RE.fullmatch(placeholder):
            raise ValueError("Replacement span or placeholder is invalid")
        grouped.setdefault((part, paragraph), []).append({"start": start, "end": end, "placeholder": placeholder})

    with _open(data) as package:
        valid_parts = set(_patchable_parts(package.namelist()))
        if any(part not in valid_parts for part, _ in grouped):
            raise ValueError("Replacement references a non-patchable DOCX part")
        changed: dict[str, bytes] = {}
        roots: dict[str, tuple[ET.Element, bytes]] = {}
        for part, _ in grouped:
            if part not in roots:
                raw = package.read(part)
                roots[part] = (_parse(raw, part), raw)

        for (part, paragraph_index), spans in grouped.items():
            root, _ = roots[part]
            paragraphs = list(root.iter(_qn("p")))
            if paragraph_index < 0 or paragraph_index >= len(paragraphs):
                raise ValueError("Replacement paragraph is out of range")
            paragraph = paragraphs[paragraph_index]
            nodes = _own_text_nodes(paragraph)
            original_texts = [node.text or "" for node in nodes]
            starts: list[int] = []
            offset = 0
            for text in original_texts:
                starts.append(offset)
                offset += len(text)
            ordered = sorted(spans, key=lambda item: (item["start"], item["end"]))
            if any(item["start"] < 0 or item["end"] > offset for item in ordered):
                raise ValueError("Replacement span is out of paragraph range")
            if any(left["end"] > right["start"] for left, right in zip(ordered, ordered[1:])):
                raise ValueError("Replacement spans overlap")

            for span in reversed(ordered):
                covered = [i for i, (start, text) in enumerate(zip(starts, original_texts)) if start < span["end"] and start + len(text) > span["start"]]
                if not covered:
                    raise ValueError("Replacement span covers no text node")
                first, last = covered[0], covered[-1]
                local_start = span["start"] - starts[first]
                local_end = span["end"] - starts[last]
                prefix = (nodes[first].text or "")[:local_start]
                if first == last:
                    suffix = (nodes[first].text or "")[local_end:]
                    nodes[first].text = prefix + span["placeholder"] + suffix
                else:
                    suffix = (nodes[last].text or "")[local_end:]
                    nodes[first].text = prefix + span["placeholder"]
                    for index in covered[1:-1]:
                        nodes[index].text = ""
                    nodes[last].text = suffix
                formats = [_run_properties(paragraph, nodes[index]) for index in covered]
                format_mixed = len(set(formats)) > 1
                record = {
                    "part": part,
                    "paragraph": paragraph_index,
                    "node_start": first,
                    "node_end": last,
                    "start": span["start"],
                    "end": span["end"],
                    "placeholder": span["placeholder"],
                    "crossed_nodes": first != last,
                    "format_mixed": format_mixed,
                }
                ledger.append(record)
                if format_mixed:
                    warnings.append({"code": "format_boundary_crossed", "message": "Replacement crossed differently formatted runs", "part": part})

        drop: frozenset[str] = frozenset()
        if allow_ole_strip:
            # OLE 也可能藏在页眉页脚等没有文本替换的部件里，剥离需覆盖全部
            # 可补丁部件；包级清理（.bin / 关系 / 内容类型）同步进行。
            for part in valid_parts:
                if part not in roots:
                    raw = package.read(part)
                    roots[part] = (_parse(raw, part), raw)
            if _strip_ole_from_roots(roots):
                names = package.namelist()
                drop = frozenset(
                    n for n in names if n.startswith("word/embeddings/") and not n.endswith("/")
                )
                for rels_part in [n for n in names if n.startswith("word/_rels/") and n.endswith(".rels")]:
                    cleaned = _clean_rels_for_ole_strip(package.read(rels_part))
                    if cleaned is not None:
                        changed[rels_part] = cleaned
                cleaned_ct = _clean_content_types_for_ole_strip(package.read("[Content_Types].xml"))
                if cleaned_ct is not None:
                    changed["[Content_Types].xml"] = cleaned_ct

        # Comment / revision authors are personal data outside any text node:
        # anonymize them in every part that carries them (irreversible, warned).
        names = package.namelist()
        for part in [*valid_parts, *(n for n in names if n == "word/people.xml")]:
            if part not in roots:
                raw = package.read(part)
                root = _parse(raw, part)
                if _anonymize_authors(root):
                    roots[part] = (root, raw)
            else:
                _anonymize_authors(roots[part][0])

        for part, (root, raw) in roots.items():
            changed[part] = _serialize(root, raw)
        rebuilt, hashes = _rebuild(package, changed, drop)
    return {"data": rebuilt, "ledger": ledger, "warnings": warnings, "untouched_hashes": hashes}


_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def _replace_paragraph_spans(nodes: list[ET.Element], spans: list[tuple[int, int, str]]) -> None:
    """Replace ``(start, end, value)`` paragraph spans across text nodes.

    The value goes into the node where the placeholder starts (so it takes
    that run's formatting); the rest of the placeholder is cut out of the
    following nodes, whose other text stays as it was. Spans are applied
    right to left on the original offsets, so earlier spans are unaffected.
    """
    original = [node.text or "" for node in nodes]
    starts: list[int] = []
    offset = 0
    for text in original:
        starts.append(offset)
        offset += len(text)
    ordered = sorted(spans, key=lambda item: (item[0], item[1]))
    if any(start < 0 or end > offset or start >= end for start, end, _ in ordered) or any(
        left[1] > right[0] for left, right in zip(ordered, ordered[1:])
    ):
        raise ValueError("Refill span is out of paragraph range")
    touched: set[int] = set()
    for start, end, value in reversed(ordered):
        covered = [
            index
            for index, (node_start, text) in enumerate(zip(starts, original))
            if node_start < end and node_start + len(text) > start
        ]
        if not covered:
            raise ValueError("Refill span covers no text node")
        first, last = covered[0], covered[-1]
        local_start = start - starts[first]
        local_end = end - starts[last]
        head = nodes[first].text or ""
        if first == last:
            nodes[first].text = head[:local_start] + value + head[local_end:]
        else:
            nodes[first].text = head[:local_start] + value
            for index in covered[1:-1]:
                nodes[index].text = ""
            nodes[last].text = (nodes[last].text or "")[local_end:]
        touched.update(covered)
    for index in touched:
        text = nodes[index].text or ""
        if text != text.strip() or "  " in text:
            nodes[index].set(_XML_SPACE, "preserve")


def _load_roots(package: zipfile.ZipFile) -> dict[str, tuple[ET.Element, bytes]]:
    roots: dict[str, tuple[ET.Element, bytes]] = {}
    for part in _patchable_parts(package.namelist()):
        raw = package.read(part)
        roots[part] = (_parse(raw, part), raw)
    return roots


def refill_docx(data: bytes, values: dict[str, str]) -> dict:
    """Strict same-format refill: exact placeholders only.

    Placeholders are located per paragraph (own text nodes joined), so one
    split across runs by formatting or spell-check is restored too. Unknown or
    altered placeholders anywhere block the whole file.
    """
    probe_docx(data)
    mapping = {str(key): str(value) for key, value in values.items()}
    error_types: set[str] = set()
    diff: dict[str, list[dict]] = {"unknown": [], "altered": [], "revision": []}

    with _open(data) as package:
        roots = _load_roots(package)
        plan: list[tuple[str, list[ET.Element], list[tuple[int, int, str]]]] = []
        for part, (root, _) in roots.items():
            for paragraph_index, paragraph in enumerate(root.iter(_qn("p"))):
                keyed = _own_text_nodes_keyed(paragraph)
                nodes = [node for node, _ in keyed]
                texts = [node.text or "" for node in nodes]
                paragraph_text = "".join(texts)
                unknown = sorted(set(PLACEHOLDER_RE.findall(paragraph_text)) - set(mapping))
                if unknown:
                    error_types.add("unknown_placeholder")
                    diff["unknown"].append({"part": part, "paragraph": paragraph_index, "values": unknown})
                altered = find_altered_placeholders(paragraph_text)
                if altered:
                    error_types.add("altered_placeholder")
                    diff["altered"].append({"part": part, "paragraph": paragraph_index, "values": altered})
                spans = [
                    (match.start(), match.end(), mapping[match.group()])
                    for match in PLACEHOLDER_RE.finditer(paragraph_text)
                    if match.group() in mapping
                ]
                crossing = sum(1 for start, end, _ in spans if _crosses_revision([key for _, key in keyed], texts, start, end))
                if crossing:
                    error_types.add("placeholder_crosses_revision")
                    diff["revision"].append({"part": part, "paragraph": paragraph_index, "count": crossing})
                if spans:
                    plan.append((part, nodes, spans))
        if error_types:
            return {"status": "blocked", "error_types": sorted(error_types), "diff": {key: value for key, value in diff.items() if value}}

        changed: dict[str, bytes] = {}
        restored_count = 0
        changed_parts: set[str] = set()
        for part, nodes, spans in plan:
            _replace_paragraph_spans(nodes, spans)
            restored_count += len(spans)
            changed_parts.add(part)
        for part in changed_parts:
            root, raw = roots[part]
            changed[part] = _serialize(root, raw)
        rebuilt, hashes = _rebuild(package, changed)
    return {"status": "ok", "data": rebuilt, "restored_count": restored_count, "untouched_hashes": hashes}


def refill_docx_derived(
    data: bytes,
    values: dict[str, str],
    *,
    confirm_normalized: bool = False,
    confirm_empty: bool = False,
) -> dict:
    """Restore a Word file the AI produced from redacted material (跨格式还原).

    Placeholders are located per paragraph with ``derived_refill`` (variant
    spellings included). Unknown / altered fragments block; variants and an
    empty restore return ``needs_confirmation`` until confirmed. The diff only
    carries positions and counts, never document text.
    """
    probe_docx(data)
    mapping = {str(key): str(value) for key, value in values.items()}
    known = set(mapping)
    diff: dict[str, list[dict]] = {"unknown": [], "altered": [], "revision": []}
    all_matches: list[PlaceholderMatch] = []
    unknown: set[str] = set()
    altered: set[str] = set()
    crosses_revision = False

    with _open(data) as package:
        roots = _load_roots(package)
        plan: list[tuple[str, list[ET.Element], list[PlaceholderMatch]]] = []
        for part, (root, _) in roots.items():
            for paragraph_index, paragraph in enumerate(root.iter(_qn("p"))):
                keyed = _own_text_nodes_keyed(paragraph)
                nodes = [node for node, _ in keyed]
                texts = [node.text or "" for node in nodes]
                paragraph_text = "".join(texts)
                located = locate_placeholders(paragraph_text, known)
                crossing = sum(
                    1
                    for match in [*located.matches, *located.unknown_matches]
                    if _crosses_revision([key for _, key in keyed], texts, match.start, match.end)
                )
                if crossing:
                    crosses_revision = True
                    diff["revision"].append({"part": part, "paragraph": paragraph_index, "count": crossing})
                if located.unknown:
                    unknown.update(located.unknown)
                    diff["unknown"].append({"part": part, "paragraph": paragraph_index, "count": len(located.unknown_matches)})
                if located.altered:
                    altered.update(located.altered)
                    diff["altered"].append({"part": part, "paragraph": paragraph_index, "count": len(located.altered)})
                if located.matches:
                    all_matches.extend(located.matches)
                    plan.append((part, nodes, located.matches))
        normalized = normalized_counts(all_matches)
        status, reasons, error_types = decide(
            LocateResult(matches=all_matches, unknown=sorted(unknown), altered=sorted(altered)),
            confirm_normalized=confirm_normalized,
            confirm_empty=confirm_empty,
        )
        if crosses_revision:
            status = STATUS_BLOCKED
            error_types = sorted({*error_types, "placeholder_crosses_revision"})
        base = {"restored_count": 0, "normalized": normalized, "warnings": [], "residual": 0}
        if status == STATUS_BLOCKED:
            return {**base, "status": status, "error_types": sorted(error_types), "diff": {key: value for key, value in diff.items() if value}}
        if status == STATUS_NEEDS_CONFIRMATION:
            return {**base, "status": status, "reasons": reasons}

        changed: dict[str, bytes] = {}
        changed_parts: set[str] = set()
        for part, nodes, matches in plan:
            _replace_paragraph_spans(nodes, [(match.start, match.end, mapping[match.placeholder]) for match in matches])
            changed_parts.add(part)
        for part in changed_parts:
            root, raw = roots[part]
            changed[part] = _serialize(root, raw)
        # Charts (and their data workbooks) are not restored by this engine;
        # placeholders left there must surface as residue, never as a clean ok.
        outside = _placeholders_outside_paragraphs(data, known)
        rebuilt, _ = _rebuild(package, changed)

    residual = sum(residual_count(item.text, known=known) for item in extract_paragraph_texts(rebuilt))
    warnings: list[dict] = []
    if outside:
        residual += outside
        warnings.append({
            "code": "chart_placeholder_not_restored",
            "message": f"Word 图表（含图表数据）里有 {outside} 处占位符没有还原，请在 Word 里右键图表「编辑数据」手工修改",
        })
    warning = residual_warning(residual)
    if warning:
        warnings.append(warning)
    return {
        **base,
        "status": "ok",
        "data": rebuilt,
        "restored_count": len(all_matches),
        "warnings": warnings,
        "residual": residual,
    }


_DRAWING_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_CHART_PART_RE = re.compile(r"word/charts/[^/]+\.xml$")
_EMBEDDED_WORKBOOK_RE = re.compile(r"word/embeddings/[^/]+\.xlsx$", re.IGNORECASE)


def _chart_texts(root: ET.Element) -> list[str]:
    """Text units of a chart part: each ``a:p`` (title / label rich text,
    runs joined) and each other leaf text (``c:v`` caches, ``c:f`` …)."""
    texts: list[str] = []

    def walk(element: ET.Element) -> None:
        for child in list(element):
            if child.tag == f"{{{_DRAWING_NS}}}p":
                texts.append("".join(node.text or "" for node in child.iter(f"{{{_DRAWING_NS}}}t")))
                continue
            if len(child) == 0 and (child.text or "").strip():
                texts.append(child.text or "")
                continue
            walk(child)

    walk(root)
    return texts


def _placeholders_outside_paragraphs(data: bytes, known: set[str]) -> int:
    """Placeholder-like fragments in Word charts and chart data workbooks,
    which ``refill_docx_derived`` leaves untouched (counted like residue)."""
    with _open(data) as package:
        return _count_outside_paragraphs(package, known)


def _count_outside_paragraphs(package: zipfile.ZipFile, known: set[str]) -> int:
    count = 0
    for name in package.namelist():
        texts: list[str] = []
        if _CHART_PART_RE.fullmatch(name):
            try:
                texts = _chart_texts(_parse(package.read(name), name))
            except ValueError:
                continue
        elif _EMBEDDED_WORKBOOK_RE.fullmatch(name):
            from tuomin_gateway.document.office_patch import OfficeUnsupportedError, extract_office_texts

            try:
                texts = [item.text for item in extract_office_texts(package.read(name), "xlsx")]
            except (OfficeUnsupportedError, ValueError, zipfile.BadZipFile, OSError):
                continue
        count += sum(residual_count(text, known=known) for text in texts)
    return count
