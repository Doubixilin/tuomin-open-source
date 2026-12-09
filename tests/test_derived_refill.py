"""Cross-format refill (衍生成果还原): placeholder location, text and Office engines."""
from __future__ import annotations

import io
import zipfile
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import pytest

from tuomin_gateway.document import office_patch as office
from tuomin_gateway.document.derived_refill import (
    locate_placeholders,
    normalized_summary,
    refill_text_derived,
    residual_count,
)
from tuomin_gateway.document.docx_patch import extract_paragraph_texts, refill_docx_derived
from tuomin_gateway.document.office_patch import extract_office_texts, refill_office_derived
from tuomin_gateway.document.refill_flow import refill_answer
from tuomin_gateway.schemas import MappingEntry

SECRET_ORG = "甲方建设集团有限公司"
SECRET_PERSON = "张三"
ENTRIES = [
    MappingEntry(placeholder="<ORG_001>", label="ORG", original_value=SECRET_ORG, text_hash="sha256:a"),
    MappingEntry(placeholder="<PERSON_002>", label="PERSON", original_value=SECRET_PERSON, text_hash="sha256:b"),
]
VALUES = {entry.placeholder: entry.original_value for entry in ENTRIES}
KNOWN = set(VALUES)


# --------------------------------------------------------------------------
# locate_placeholders


@pytest.mark.parametrize(
    ("fragment", "kind"),
    [
        ("<ORG_001>", "exact"),
        ("&lt;ORG_001&gt;", "entity"),
        ("\\<ORG\\_001\\>", "escaped"),
        ("<ORG\\_001>", "escaped"),
        ("＜ORG_001＞", "fullwidth"),
        ("<ＯＲＧ＿００１>", "fullwidth"),
        ("<ORG​_001>", "zero_width"),
        ("<﻿ORG_001⁠>", "zero_width"),
        ("< ORG_001 >", "spacing"),
        ("<ORG_ 001>", "spacing"),
        ("<ORG_\t001>", "spacing"),
        ("<ORG_　001>", "spacing"),
        ("<org_001>", "case"),
        ("<Org_001>", "case"),
        ("<ORG-001>", "separator"),
        ("<ORG001>", "separator"),
        ("【ORG_001】", "bracket"),
        ("[ORG_001]", "bracket"),
        ("〈ORG_001〉", "bracket"),
        ("《ORG_001》", "bracket"),
        ("「ORG_001」", "bracket"),
        ("{ORG_001}", "bracket"),
        ("ORG_001", "bare"),
        # several features: first listed kind wins, normalisation handles all
        ("\\<org\\_ 001\\>", "escaped"),
        ("＜org-００１＞", "fullwidth"),
        ("【org-001】", "case"),
    ],
)
def test_each_kind_is_located_and_normalised(fragment, kind):
    text = f"请联系{fragment}办理。"
    located = locate_placeholders(text, KNOWN)
    assert located.unknown == [] and located.altered == []
    assert len(located.matches) == 1
    match = located.matches[0]
    assert match.placeholder == "<ORG_001>"
    assert match.kind == kind
    assert text[match.start : match.end] == fragment


def test_digits_are_kept_as_written_and_matches_never_overlap():
    located = locate_placeholders("<ORG_0001> <ORG_001><PERSON_002>[PERSON_002]", KNOWN)
    assert located.unknown == ["<ORG_0001>"]  # no zero stripping: a different placeholder
    assert [(m.placeholder, m.kind) for m in located.matches] == [
        ("<ORG_001>", "exact"),
        ("<PERSON_002>", "exact"),
        ("<PERSON_002>", "bracket"),
    ]
    spans = [(m.start, m.end) for m in located.matches]
    assert all(left[1] <= right[0] for left, right in zip(spans, spans[1:]))


def test_html_mode_treats_entities_as_exact_and_ignores_headings():
    located = locate_placeholders("<h1>&lt;ORG_001&gt;</h1>", KNOWN, html=True)
    assert [(m.placeholder, m.kind) for m in located.matches] == [("<ORG_001>", "exact")]
    assert located.altered == []
    # Outside HTML an entity is a variant, and <h1> keeps the existing altered口径.
    plain = locate_placeholders("<h1>&lt;ORG_001&gt;", KNOWN)
    assert plain.matches[0].kind == "entity"
    assert plain.altered == ["<h1>"]


def test_known_none_counts_every_normalisable_placeholder_but_not_bare():
    located = locate_placeholders("<ORG_001> ＜DEPT_007＞ [ABC_123] ORG_001 <XYZ_01>", None)
    assert sorted({m.placeholder for m in located.matches}) == ["<ABC_123>", "<DEPT_007>", "<ORG_001>"]
    assert all(m.kind != "bare" for m in located.matches)
    assert located.unknown == []
    assert "<XYZ_01>" in located.altered


def test_bare_only_matches_when_known():
    located = locate_placeholders("联系ORG_001，标准 ISO_9001", KNOWN)
    assert [(m.placeholder, m.kind) for m in located.matches] == [("<ORG_001>", "bare")]
    # Not in the mapping: same口径 as find_altered_placeholders (bare → altered).
    assert located.altered == ["ISO_9001"]
    assert locate_placeholders("ORG_0012", KNOWN).matches == []


def test_unknown_and_altered_are_reported_by_form():
    located = locate_placeholders("<ORG_999> 【PERSON_009】 <ORG_01> \\<ORG\\_01\\> [GB50010]", KNOWN)
    assert located.unknown == ["<ORG_999>", "<PERSON_009>"]
    assert [m.kind for m in located.unknown_matches] == ["exact", "bracket"]
    assert located.altered == ["<ORG_01>", "\\<ORG\\_01\\>"]
    assert located.matches == []


def test_line_break_inside_placeholder_is_altered_not_normalised():
    located = locate_placeholders("<ORG_\n001>", KNOWN)
    assert located.matches == []
    assert located.altered == ["<ORG_\n001>"]


# --------------------------------------------------------------------------
# refill_text_derived


def test_exact_refill_is_ok_with_subset_and_repeats():
    result = refill_text_derived("# 报告\n<ORG_001> 与 <ORG_001> 合作。\n", ENTRIES)
    assert result.status == "ok"
    assert result.text == f"# 报告\n{SECRET_ORG} 与 {SECRET_ORG} 合作。\n"
    assert result.restored_count == 2
    assert result.normalized == {}
    assert result.residual == 0


def test_variants_need_confirmation_then_refill_everything_at_once():
    text = "\\<ORG\\_001\\> 负责人 ＜PERSON_002＞，抄送 <ORG_001>。"
    first = refill_text_derived(text, ENTRIES)
    assert first.status == "needs_confirmation"
    assert first.reasons == ["normalized"]
    assert first.normalized == {"escaped": 1, "fullwidth": 1}
    assert first.text is None
    confirmed = refill_text_derived(text, ENTRIES, confirm_normalized=True)
    assert confirmed.status == "ok"
    assert confirmed.text == f"{SECRET_ORG} 负责人 {SECRET_PERSON}，抄送 {SECRET_ORG}。"
    assert confirmed.restored_count == 3
    assert confirmed.normalized == {"escaped": 1, "fullwidth": 1}


def test_empty_and_normalized_reasons():
    empty = refill_text_derived("没有占位符。", ENTRIES)
    assert empty.status == "needs_confirmation" and empty.reasons == ["empty"]
    assert refill_text_derived("没有占位符。", ENTRIES, confirm_empty=True).text == "没有占位符。"
    only_variant = refill_text_derived("【ORG_001】", ENTRIES)
    assert only_variant.reasons == ["normalized", "empty"]
    assert refill_text_derived("【ORG_001】", ENTRIES, confirm_normalized=True).text == SECRET_ORG


@pytest.mark.parametrize(
    ("text", "error", "diff"),
    [
        ("<ORG_999> 与 <ORG_001>", "unknown_placeholder", {"unknown": ["<ORG_999>"], "altered": []}),
        ("【ORG_009】", "unknown_placeholder", {"unknown": ["<ORG_009>"], "altered": []}),
        ("<ORG_01> 与 <ORG_001>", "altered_placeholder", {"unknown": [], "altered": ["<ORG_01>"]}),
        ("V2_2024 与 <ORG_001>", "altered_placeholder", {"unknown": [], "altered": ["V2_2024"]}),
    ],
)
def test_unknown_and_altered_block_without_original_values(text, error, diff):
    result = refill_text_derived(text, ENTRIES, confirm_normalized=True, confirm_empty=True)
    assert result.status == "blocked"
    assert error in result.error_types
    assert result.diff == diff
    assert result.text is None
    assert SECRET_ORG not in repr(result)


def test_html_values_are_escaped_and_entities_exact():
    entries = [MappingEntry(placeholder="<ORG_001>", label="ORG", original_value="A&B <公司>", text_hash="sha256:x")]
    result = refill_text_derived("<p>&lt;ORG_001&gt; 与 <ORG_001></p>", entries, html=True)
    assert result.status == "ok"
    assert result.text == "<p>A&amp;B &lt;公司&gt; 与 A&amp;B &lt;公司&gt;</p>"
    assert result.normalized == {}


def test_value_containing_placeholder_text_is_not_rescanned_but_reported_as_residual():
    entries = [
        MappingEntry(placeholder="<ORG_001>", label="ORG", original_value="见 <PERSON_002>", text_hash="sha256:x"),
        MappingEntry(placeholder="<PERSON_002>", label="PERSON", original_value=SECRET_PERSON, text_hash="sha256:y"),
    ]
    result = refill_text_derived("<ORG_001>", entries)
    assert result.status == "ok"
    assert result.text == "见 <PERSON_002>"
    assert result.residual == 1
    assert residual_count("干净的文字") == 0


def test_normalized_summary_is_chinese_and_ordered():
    assert normalized_summary({"escaped": 1, "fullwidth": 2}) == "转义符 1 处、全角括号 2 处"
    assert normalized_summary({"bare": 1, "zero_width": 3, "spacing": 0}) == "零宽字符 3 处、缺尖括号 1 处"
    assert normalized_summary({}) == ""


# --------------------------------------------------------------------------
# refill_answer (§3)


def test_answer_variant_of_known_placeholder_needs_confirmation():
    result = refill_answer("请见 <org_001> 与 PERSON_002。", ENTRIES)
    assert result.status == "needs_confirmation"
    # Unconfirmed variants do not count as hits, so the empty reason shows too.
    assert result.reasons == ["normalized", "empty"]
    assert result.normalized == {"case": 1, "bare": 1}
    assert result.text is None
    ok = refill_answer("请见 <org_001> 与 PERSON_002。", ENTRIES, confirm_normalized=True)
    assert ok.status == "ok"
    assert ok.text == f"请见 {SECRET_ORG} 与 {SECRET_PERSON}。"
    assert ok.restored_count == 2


def test_answer_keeps_blocking_unknown_and_unmappable_damage():
    exact_unknown = refill_answer("<ORG_999>", ENTRIES, confirm_normalized=True)
    assert exact_unknown.status == "blocked" and exact_unknown.error_types == ["unknown_placeholder"]
    assert exact_unknown.diff.unknown == ["<ORG_999>"]
    # A variant of a placeholder outside the mapping stays an altered (damaged) one.
    damaged = refill_answer("<org_999>", ENTRIES, confirm_normalized=True)
    assert damaged.status == "blocked" and damaged.error_types == ["altered_placeholder"]
    assert damaged.diff.altered == ["<org_999>"]
    assert refill_answer("<ORG_01>", ENTRIES).error_types == ["altered_placeholder"]


def test_answer_subset_repeat_and_empty_confirmation_unchanged():
    result = refill_answer("<ORG_001><ORG_001>", ENTRIES)
    assert result.status == "ok" and result.text == SECRET_ORG * 2
    assert result.diff.missing == ["<PERSON_002>"] and result.diff.duplicated == ["<ORG_001>"]
    empty = refill_answer("无", ENTRIES)
    assert empty.status == "needs_confirmation" and empty.reasons == ["empty"]
    assert refill_answer("无", ENTRIES, confirm_empty=True).text == "无"


# --------------------------------------------------------------------------
# Word

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def _docx(body: str, **parts: str) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        archive.writestr("word/document.xml", f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>')
        for name, value in parts.items():
            archive.writestr(name, value)
    return stream.getvalue()


def _p(*runs: str) -> str:
    return "<w:p>" + "".join(runs) + "</w:p>"


def _r(text: str, properties: str = "") -> str:
    return f"<w:r>{properties}<w:t>{escape(text)}</w:t></w:r>"


def _docx_texts(data: bytes) -> list[str]:
    return [item.text for item in extract_paragraph_texts(data)]


def test_docx_split_runs_restore_keeps_first_run_format():
    bold = "<w:rPr><w:b/></w:rPr>"
    italic = "<w:rPr><w:i/></w:rPr>"
    header = f'<?xml version="1.0"?><w:hdr xmlns:w="{W}">{_p(_r("页眉 <PERSON_002>"))}</w:hdr>'
    data = _docx(
        _p(_r("甲方：<ORG", bold), _r("_001> 签字", italic))
        + "<w:tbl><w:tr><w:tc>" + _p(_r("<PERSON_002>")) + "</w:tc></w:tr></w:tbl>",
        **{"word/header1.xml": header},
    )
    result = refill_docx_derived(data, VALUES)
    assert result["status"] == "ok"
    assert result["restored_count"] == 3
    assert result["normalized"] == {}
    assert result["warnings"] == [] and result["residual"] == 0
    assert _docx_texts(result["data"]) == [f"甲方：{SECRET_ORG} 签字", SECRET_PERSON, f"页眉 {SECRET_PERSON}"]
    with zipfile.ZipFile(io.BytesIO(result["data"])) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    runs = list(root.iter(f"{{{W}}}r"))
    assert runs[0].find(f"{{{W}}}rPr/{{{W}}}b") is not None
    assert runs[0].find(f"{{{W}}}t").text == f"甲方：{SECRET_ORG}"
    assert runs[1].find(f"{{{W}}}rPr/{{{W}}}i") is not None
    assert runs[1].find(f"{{{W}}}t").text == " 签字"
    assert runs[1].find(f"{{{W}}}t").get(XML_SPACE) == "preserve"


def test_docx_variants_need_confirmation_and_unknown_blocks_with_counts_only():
    data = _docx(_p(_r("＜ORG_001＞ 和 \\<PERSON\\_002\\> 和 <ORG_001>")))
    first = refill_docx_derived(data, VALUES)
    assert first["status"] == "needs_confirmation"
    assert first["reasons"] == ["normalized"]
    assert first["normalized"] == {"escaped": 1, "fullwidth": 1}
    assert "data" not in first
    ok = refill_docx_derived(data, VALUES, confirm_normalized=True)
    assert ok["status"] == "ok"
    assert _docx_texts(ok["data"]) == [f"{SECRET_ORG} 和 {SECRET_PERSON} 和 {SECRET_ORG}"]
    assert ok["restored_count"] == 3 and ok["normalized"] == {"escaped": 1, "fullwidth": 1}

    blocked = refill_docx_derived(_docx(_p(_r("<ORG_001>")) + _p(_r("<ORG_9"), _r("99> 与 <ORG_01>"))), VALUES, confirm_normalized=True)
    assert blocked["status"] == "blocked"
    assert blocked["error_types"] == ["altered_placeholder", "unknown_placeholder"]
    assert blocked["diff"] == {
        "unknown": [{"part": "word/document.xml", "paragraph": 1, "count": 1}],
        "altered": [{"part": "word/document.xml", "paragraph": 1, "count": 1}],
    }
    assert "ORG_9" not in str(blocked) and SECRET_ORG not in str(blocked)


def test_docx_empty_needs_confirmation_and_residual_warning():
    empty = refill_docx_derived(_docx(_p(_r("没有占位符"))), VALUES)
    assert empty["status"] == "needs_confirmation" and empty["reasons"] == ["empty"]
    assert refill_docx_derived(_docx(_p(_r("没有占位符"))), VALUES, confirm_empty=True)["status"] == "ok"
    values = {"<ORG_001>": "见 <PERSON_009>"}
    residual = refill_docx_derived(_docx(_p(_r("<ORG_001>"))), values)
    assert residual["status"] == "ok"
    assert residual["residual"] == 1
    assert residual["warnings"] == [{"code": "residual_placeholder", "message": "还原后仍有 1 处像占位符的文字，请检查"}]


# --------------------------------------------------------------------------
# PowerPoint / Excel

S, A, P, C, R = office.S, office.A, office.P, office.C, office.R
RNS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT = '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'


def _office(kind: str, **parts) -> bytes:
    entries = {
        "[Content_Types].xml": CT,
        "_rels/.rels": f'<Relationships xmlns="{R}"/>',
        "xl/workbook.xml" if kind == "xlsx" else "ppt/presentation.xml": f'<workbook xmlns="{S}"/>' if kind == "xlsx" else f'<p:presentation xmlns:p="{P}"/>',
    }
    entries.update(parts)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in entries.items():
            archive.writestr(name, value)
    return stream.getvalue()


def _slide(body: str) -> str:
    return f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:sp><p:txBody>{body}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>'


def _para(*texts: str) -> str:
    return "<a:p>" + "".join(f'<a:r><a:rPr b="{i % 2}"/><a:t>{escape(t)}</a:t></a:r>' for i, t in enumerate(texts)) + "</a:p>"


def _office_texts(data: bytes, kind: str) -> list[str]:
    return [unit.text for unit in extract_office_texts(data, kind)]


def test_pptx_textbox_split_runs_restore():
    data = _office("pptx", **{"ppt/slides/slide1.xml": _slide(_para("负责人：<PER", "SON_002>", " 审核") + _para("<ORG_001>"))})
    result = refill_office_derived(data, VALUES, "pptx")
    assert result["status"] == "ok"
    assert result["restored_count"] == 2
    assert _office_texts(result["data"], "pptx") == [f"负责人：{SECRET_PERSON} 审核", SECRET_ORG]
    with zipfile.ZipFile(io.BytesIO(result["data"])) as archive:
        xml = archive.read("ppt/slides/slide1.xml").decode()
    assert f'<a:rPr b="0"/><a:t xml:space="preserve">负责人：{SECRET_PERSON}</a:t>' in xml


def test_pptx_chart_cache_and_embedded_workbook_restore():
    from openpyxl import Workbook, load_workbook

    workbook = Workbook()
    workbook.active["A1"] = "<ORG_001>"
    workbook.active["B1"] = 850
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    embedded = "ppt/embeddings/Microsoft_Excel_Worksheet.xlsx"
    data = _office("pptx", **{
        "ppt/slides/slide1.xml": _slide(_para("<ORG_001>")),
        "ppt/charts/chart1.xml": f'<c:chartSpace xmlns:c="{C}" xmlns:r="{RNS}"><c:strCache><c:pt idx="0"><c:v>&lt;ORG_001&gt;</c:v></c:pt><c:pt idx="1"><c:v>&lt;PERSON_002&gt;</c:v></c:pt></c:strCache><c:externalData r:id="rId1"><c:autoUpdate val="0"/></c:externalData></c:chartSpace>',
        "ppt/charts/_rels/chart1.xml.rels": f'<Relationships xmlns="{R}"><Relationship Id="rId1" Type="{RNS}/package" Target="../embeddings/Microsoft_Excel_Worksheet.xlsx"/></Relationships>',
        embedded: buffer.getvalue(),
    })
    result = refill_office_derived(data, VALUES, "pptx")
    assert result["status"] == "ok"
    assert result["restored_count"] == 4
    text = "\n".join(_office_texts(result["data"], "pptx"))
    assert "<ORG_001>" not in text and "<PERSON_002>" not in text
    assert text.count(SECRET_ORG) == 3 and SECRET_PERSON in text
    with zipfile.ZipFile(io.BytesIO(result["data"])) as archive:
        book = load_workbook(io.BytesIO(archive.read(embedded)))
    assert book.active["A1"].value == SECRET_ORG and book.active["B1"].value == 850


def test_pptx_text_grew_warning_uses_presentation_order_once_per_slide():
    presentation = f'<p:presentation xmlns:p="{P}" xmlns:r="{RNS}"><p:sldIdLst><p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId1"/></p:sldIdLst></p:presentation>'
    rels = f'<Relationships xmlns="{R}"><Relationship Id="rId1" Type="{RNS}/slide" Target="slides/slide1.xml"/><Relationship Id="rId2" Type="{RNS}/slide" Target="slides/slide2.xml"/></Relationships>'
    values = {"<ORG_001>": "某某省第一建设工程集团股份有限公司华东分公司第三工程项目经理部", "<PERSON_002>": "张三"}
    data = _office("pptx", **{
        "ppt/presentation.xml": presentation,
        "ppt/_rels/presentation.xml.rels": rels,
        "ppt/slides/slide1.xml": _slide(_para("<ORG_001>") + _para("<ORG_001>")),  # page 2
        "ppt/slides/slide2.xml": _slide(_para("<PERSON_002>")),  # page 1: shrinks, no warning
    })
    result = refill_office_derived(data, values, "pptx")
    assert result["status"] == "ok"
    assert result["warnings"] == [
        {"code": "text_grew", "message": "第 2 页文字变长较多，可能超出文本框，请打开检查", "slide": 2}
    ]


def test_xlsx_shared_strings_and_variant_confirmation():
    shared = f'<sst xmlns="{S}"><si><t>【ORG_001】</t></si><si><r><t>&lt;PERSON</t></r><r><rPr><b/></rPr><t>_002&gt;</t></r></si></sst>'
    data = _office("xlsx", **{
        "xl/sharedStrings.xml": shared,
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row></sheetData></worksheet>',
    })
    first = refill_office_derived(data, VALUES, "xlsx")
    assert first["status"] == "needs_confirmation"
    assert first["reasons"] == ["normalized"] and first["normalized"] == {"bracket": 1}
    result = refill_office_derived(data, VALUES, "xlsx", confirm_normalized=True)
    assert result["status"] == "ok"
    assert result["restored_count"] == 2
    assert _office_texts(result["data"], "xlsx") == [SECRET_ORG, SECRET_PERSON]
    with zipfile.ZipFile(io.BytesIO(result["data"])) as archive:
        assert b"<rPr><b/></rPr>" in archive.read("xl/sharedStrings.xml")


def test_readonly_unit_with_placeholder_blocks():
    data = _office("xlsx", **{
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{S}"><sheetData><row r="1"><c r="A1" t="str"><f>CONCAT("&lt;ORG_001&gt;")</f><v>x</v></c><c r="B1" t="inlineStr"><is><t>&lt;ORG_001&gt;</t></is></c></row></sheetData></worksheet>',
    })
    result = refill_office_derived(data, VALUES, "xlsx", confirm_normalized=True, confirm_empty=True)
    assert result["status"] == "blocked"
    assert result["error_types"] == ["readonly_placeholder"]
    assert result["diff"]["readonly"][0]["count"] == 1
    assert "data" not in result and SECRET_ORG not in str(result)


def test_office_unknown_blocks_and_invalid_values_rejected():
    data = _office("pptx", **{"ppt/slides/slide1.xml": _slide(_para("<ORG_001> ＜ORG_777＞"))})
    result = refill_office_derived(data, VALUES, "pptx", confirm_normalized=True)
    assert result["status"] == "blocked" and result["error_types"] == ["unknown_placeholder"]
    assert result["diff"] == {"unknown": [{"part": "ppt/slides/slide1.xml", "paragraph": 0, "count": 1}]}
    with pytest.raises(office.OfficeUnsupportedError, match="invalid_refill_values"):
        refill_office_derived(data, {"ORG_001": "x"}, "pptx")


# --------------------------------------------------------------------------
# 修复回归


def _revision_paragraph() -> str:
    # A reviewer selected "1>" in <ORG_001> and typed "2>" with track changes on.
    return (
        "<w:p>" + _r("合同方<ORG_00")
        + '<w:del w:id="1" w:author="审阅"><w:r><w:delText>1&gt;</w:delText></w:r></w:del>'
        + '<w:ins w:id="2" w:author="审阅"><w:r><w:t>2&gt;</w:t></w:r></w:ins></w:p>'
    )


def test_docx_derived_blocks_placeholder_assembled_across_revisions():
    values = {**VALUES, "<ORG_002>": "乙方公司"}
    result = refill_docx_derived(_docx(_revision_paragraph()), values, confirm_normalized=True, confirm_empty=True)
    assert result["status"] == "blocked"
    assert result["error_types"] == ["placeholder_crosses_revision"]
    assert result["diff"] == {"revision": [{"part": "word/document.xml", "paragraph": 0, "count": 1}]}
    assert "data" not in result and SECRET_ORG not in str(result)


def test_docx_derived_restores_placeholder_inside_one_revision():
    body = (
        "<w:p>" + _r("合同方")
        + '<w:ins w:id="2" w:author="审阅"><w:r><w:t>&lt;ORG</w:t></w:r><w:r><w:t>_001&gt;</w:t></w:r></w:ins></w:p>'
    )
    result = refill_docx_derived(_docx(body), VALUES)
    assert result["status"] == "ok"
    assert _docx_texts(result["data"]) == [f"合同方{SECRET_ORG}"]


def test_html_value_with_quotes_cannot_break_out_of_an_attribute():
    entries = [MappingEntry(placeholder="<ORG_001>", label="ORG", original_value='x" onmouseover="alert(1)', text_hash="sha256:x")]
    result = refill_text_derived('<a title="<ORG_001>">&lt;ORG_001&gt;</a>', entries, html=True)
    assert result.status == "ok"
    assert result.text == '<a title="x&quot; onmouseover=&quot;alert(1)">x&quot; onmouseover=&quot;alert(1)</a>'


def test_bracketed_prose_is_not_counted_as_residual():
    text = "依据《GB50010-2010》和 [ISO 9001]，<ORG_001>负责。"
    result = refill_text_derived(text, ENTRIES)
    assert result.status == "ok"
    assert result.text == f"依据《GB50010-2010》和 [ISO 9001]，{SECRET_ORG}负责。"
    assert result.residual == 0
    assert residual_count("依据《GB50010-2010》") == 0
    assert residual_count("<ORG_001> 与 <ORG_01>") == 2


MULTI = [
    MappingEntry(placeholder="<ORG_001>", label="ORG", original_value=SECRET_ORG, text_hash="sha256:a"),
    MappingEntry(placeholder="<BANK_ACCOUNT_001>", label="BANK_ACCOUNT", original_value="6222020000000000", text_hash="sha256:c"),
]


@pytest.mark.parametrize(
    ("fragment", "kind"),
    [
        ("<BANK-ACCOUNT-001>", "separator"),
        ("<BANK ACCOUNT 001>", "spacing"),
        ("<BANK_ACCOUNT-001>", "separator"),
        ("<bank-account_001>", "case"),
        ("BANK\\_ACCOUNT\\_001", "escaped"),
    ],
)
def test_multi_word_labels_with_other_separators_are_located(fragment, kind):
    known = {entry.placeholder for entry in MULTI}
    located = locate_placeholders(f"账户 {fragment} 已开立", known)
    assert located.unknown == [] and located.altered == []
    assert [(m.placeholder, m.kind) for m in located.matches] == [("<BANK_ACCOUNT_001>", kind)]
    result = refill_text_derived(f"<ORG_001> 账户 {fragment}", MULTI)
    assert result.status == "needs_confirmation" and result.reasons == ["normalized"]
    ok = refill_text_derived(f"<ORG_001> 账户 {fragment}", MULTI, confirm_normalized=True)
    assert ok.text == f"{SECRET_ORG} 账户 6222020000000000" and ok.residual == 0


def test_space_inside_a_label_word_still_normalises_when_known():
    located = locate_placeholders("<OR G_001>", KNOWN)
    assert [(m.placeholder, m.kind) for m in located.matches] == [("<ORG_001>", "spacing")]


@pytest.mark.parametrize("text", ["<ORG_001> 与 <PERSON_002", "<ORG_001> 与 PERSON_002>", "<ORG_001> 与 ISO\\_9001"])
def test_half_bracketed_or_escaped_bare_fragments_never_pass_silently(text):
    result = refill_text_derived(text, ENTRIES, confirm_normalized=True)
    assert result.status == "blocked" and result.error_types == ["altered_placeholder"]
    assert result.text is None


def test_docx_chart_placeholders_are_reported_not_silently_left():
    C = "http://schemas.openxmlformats.org/drawingml/2006/chart"
    chart = (
        f'<?xml version="1.0"?><c:chartSpace xmlns:c="{C}" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<c:chart><c:plotArea><c:barChart><c:ser><c:cat><c:strRef><c:f>Sheet1!$A$2</c:f><c:strCache><c:ptCount val="1"/>'
        '<c:pt idx="0"><c:v>&lt;ORG_001&gt;</c:v></c:pt></c:strCache></c:strRef></c:cat></c:ser></c:barChart>'
        '</c:plotArea></c:chart></c:chartSpace>'
    )
    data = _docx(_p(_r("<PERSON_002>")), **{"word/charts/chart1.xml": chart})
    result = refill_docx_derived(data, VALUES)
    assert result["status"] == "ok"
    assert result["restored_count"] == 1
    assert result["residual"] == 1
    codes = [warning["code"] for warning in result["warnings"]]
    assert codes == ["chart_placeholder_not_restored", "residual_placeholder"]
    assert SECRET_ORG not in str(result["warnings"])
