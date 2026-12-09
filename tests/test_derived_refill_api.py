"""跨格式还原 API: refill-candidates and the three refill-derived routes.

A redacted XLSX is produced through the real ``/redact-office`` endpoint; the
"AI-made" Word / PPT / Markdown files that quote its placeholders are built
by hand with ``zipfile`` (no python-docx / python-pptx).
"""
from __future__ import annotations

import base64
import io
import json
import time
import zipfile
from xml.sax.saxutils import escape

from test_documents_api import _bound_client, _docx, _docx_text, stub_ner  # noqa: F401
from tuomin_gateway.agent_setup import AGENT_APP_ID
from tuomin_gateway.detectors.base import hash_text
from tuomin_gateway.document.office_patch import extract_office_texts
from tuomin_gateway.schemas import MappingEntry

ORG_A = "示例建设单位A"
ORG_B = "示例建设单位B"
PHONE_A = "13800138000"
PHONE_B = "13900139000"
_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_TYPES = '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
_RELS = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
_NO_TOKEN = {"x-tuomin-admin-token": ""}


def _zip(parts: dict[str, str]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return output.getvalue()


def _xlsx(cells: list[str]) -> bytes:
    shared = "".join(f"<si><t>{escape(cell)}</t></si>" for cell in cells)
    rows = "".join(
        f'<row r="{i + 1}"><c r="A{i + 1}" t="s"><v>{i}</v></c></row>' for i in range(len(cells))
    )
    return _zip({
        "[Content_Types].xml": _TYPES,
        "_rels/.rels": _RELS,
        "xl/workbook.xml": f'<workbook xmlns="{_S}"/>',
        "xl/sharedStrings.xml": f'<sst xmlns="{_S}">{shared}</sst>',
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{_S}"><sheetData>{rows}</sheetData></worksheet>',
    })


def _pptx(*paragraphs: list[str]) -> bytes:
    """One slide; each paragraph is a list of run texts (bold runs)."""
    body = "".join(
        "<a:p>" + "".join(f'<a:r><a:rPr b="1"/><a:t>{escape(text)}</a:t></a:r>' for text in runs) + "</a:p>"
        for runs in paragraphs
    )
    return _zip({
        "[Content_Types].xml": _TYPES,
        "_rels/.rels": _RELS,
        "ppt/presentation.xml": f'<p:presentation xmlns:p="{_P}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>',
        "ppt/_rels/presentation.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/></Relationships>',
        "ppt/slides/slide1.xml": f'<p:sld xmlns:p="{_P}" xmlns:a="{_A}"><p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/><a:lstStyle/>{body}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>',
    })


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _client(tmp_path, *orgs: str):
    return _bound_client(
        tmp_path,
        [{"canonical_value": org, "aliases": [], "label": "ORG", "status": "active"} for org in (orgs or (ORG_A,))],
    )


def _xlsx_task(client, cells: list[str], name: str = "台账.xlsx") -> tuple[str, dict[str, str]]:
    """Redact a synthetic XLSX; returns (task_id, {original_value: placeholder})."""
    response = client.post(
        "/api/v1/documents/redact-office",
        params={"filename": name, "app_id": "wb_docs"},
        content=_xlsx(cells),
    )
    assert response.status_code == 200, response.text
    task = response.json()["task_id"]
    mapping = client.post(f"/api/v1/documents/{task}/mapping", json={}).json()
    return task, {entry["original_value"]: entry["placeholder"] for entry in mapping["entries"]}


def _derived(client, task: str, file_name: str, data: bytes, **flags):
    route = (
        f"/api/v1/documents/agent-sessions/{task[6:]}/refill-derived"
        if task.startswith("agent:")
        else f"/api/v1/documents/{task}/refill-derived"
    )
    return client.post(route, json={"file_name": file_name, "content_b64": _b64(data), **flags})


def _candidates(client, file_name: str, data: bytes):
    response = client.post(
        "/api/v1/documents/refill-candidates", json={"file_name": file_name, "content_b64": _b64(data)}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _agent_session(client, entries: list[tuple[str, str, str]]) -> str:
    """A stored agent namespace plus its counts-only ledger row."""
    vault = client.app.state.namespace_vault
    state = vault.create(app_id=AGENT_APP_ID)
    vault.save(type(state)(
        namespace_id=state.namespace_id,
        app_id=state.app_id,
        status=state.status,
        entries=[MappingEntry(p, label, value, hash_text(value)) for p, label, value in entries],
        created_at=state.created_at,
        updated_at=state.updated_at,
    ))
    client.app.state.job_store.record_call(
        entry="agent", app_id=AGENT_APP_ID, task_id=state.namespace_id, duration_ms=1,
        char_count=10, label_counts={}, blocked=False, policy_version="test",
    )
    return state.namespace_id


# --- cross-format restore from an XLSX task ----------------------------------------

def test_xlsx_task_restores_pptx_docx_markdown_and_html(tmp_path, stub_ner):
    client = _client(tmp_path)
    task, ph = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_A}"])
    org, phone = ph[ORG_A], ph[PHONE_A]

    # PPT: the placeholder is split over two formatted runs.
    pptx = _pptx([f"甲方 {org[:4]}", f"{org[4:]}，电话 {phone}"])
    response = _derived(client, task, "汇报.pptx", pptx)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["file_name"] == "汇报（还原）.pptx"
    assert body["mime"] == "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    assert body["restored_count"] == 2 and body["normalized"] == {} and body["residual"] == 0
    texts = "\n".join(unit.text for unit in extract_office_texts(base64.b64decode(body["content_b64"]), "pptx"))
    assert f"甲方 {ORG_A}，电话 {PHONE_A}" in texts

    # Word: split across a bold run, plus a second paragraph.
    docx = _docx(
        f"<w:p><w:r><w:t>甲方 {escape(org[:5])}</w:t></w:r><w:r><w:rPr><w:b/></w:rPr><w:t>{escape(org[5:])}</w:t></w:r></w:p>"
        f"<w:p><w:r><w:t>电话 {escape(phone)}</w:t></w:r></w:p>"
    )
    response = _derived(client, task, "报告.docx", docx)
    assert response.status_code == 200, response.text
    assert response.json()["file_name"] == "报告（还原）.docx"
    assert response.json()["mime"].endswith("wordprocessingml.document")
    assert _docx_text(base64.b64decode(response.json()["content_b64"])) == f"甲方 {ORG_A}电话 {PHONE_A}"

    # Markdown: UTF-8 BOM and CRLF are kept byte for byte.
    markdown = f"﻿# 总结\r\n\r\n甲方 {org}，电话 {phone}，再次提到 {org}。\r\n".encode("utf-8")
    response = _derived(client, task, "总结.md", markdown)
    assert response.status_code == 200, response.text
    restored = base64.b64decode(response.json()["content_b64"])
    assert restored == f"﻿# 总结\r\n\r\n甲方 {ORG_A}，电话 {PHONE_A}，再次提到 {ORG_A}。\r\n".encode("utf-8")
    assert response.json()["file_name"] == "总结（还原）.md"
    assert response.json()["mime"].startswith("text/markdown")
    assert response.json()["restored_count"] == 3

    # HTML source: &lt;…&gt; is the literal placeholder text.
    page = f"<h1>报告</h1><p>&lt;{org[1:-1]}&gt; / {phone}</p>".encode("utf-8")
    response = _derived(client, task, "page.HTML", page)
    assert response.status_code == 200, response.text
    assert response.json()["normalized"] == {}
    assert base64.b64decode(response.json()["content_b64"]).decode("utf-8") == f"<h1>报告</h1><p>{ORG_A} / {PHONE_A}</p>"

    # Audit and ledger: contract per extension, counts only.
    events = [
        event for event in client.get("/admin/audit/trusted-refill").json()["events"]
        if str(event.get("contract", "")).startswith("workbench:derived:")
    ]
    assert {event["contract"] for event in events} == {
        "workbench:derived:pptx", "workbench:derived:docx", "workbench:derived:md", "workbench:derived:html",
    }
    assert all(event["raw_values_included"] is False and event["task_id"] == task for event in events)
    blob = json.dumps(events, ensure_ascii=False)
    assert ORG_A not in blob and PHONE_A not in blob
    calls = client.get("/api/v1/documents/calls", params={"entry": "workbench"}).json()["calls"]
    assert sum(1 for call in calls if call.get("task_id") == task) >= 5  # redaction + 4 restores


def test_variant_placeholders_need_confirmation_round_trip(tmp_path, stub_ner):
    client = _client(tmp_path)
    task, ph = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_A}"])
    label, number = ph[ORG_A][1:-1].rsplit("_", 1)
    text = f"甲方 \\<{label}\\_{number}\\>，电话 ＜{ph[PHONE_A][1:-1]}＞".encode("utf-8")

    pending = _derived(client, task, "回答.md", text)
    assert pending.status_code == 200, pending.text
    data = pending.json()
    assert data["status"] == "needs_confirmation"
    assert data["reasons"] == ["normalized"]
    assert data["normalized"] == {"escaped": 1, "fullwidth": 1}
    assert "转义符 1 处" in data["message"] and "全角括号 1 处" in data["message"]
    assert "content_b64" not in data and ORG_A not in pending.text

    confirmed = _derived(client, task, "回答.md", text, confirm_normalized=True)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "ok"
    assert confirmed.json()["normalized"] == {"escaped": 1, "fullwidth": 1}
    assert base64.b64decode(confirmed.json()["content_b64"]).decode("utf-8") == f"甲方 {ORG_A}，电话 {PHONE_A}"
    audit = [e for e in client.get("/admin/audit/trusted-refill").json()["events"] if e.get("contract") == "workbench:derived:md"]
    assert audit[-1]["normalized"] == {"escaped": 1, "fullwidth": 1}

    # A PPT with a full-width variant also asks first.
    pptx = _pptx([f"甲方 ＜{ph[ORG_A][1:-1]}＞"])
    assert _derived(client, task, "a.pptx", pptx).json()["reasons"] == ["normalized"]
    assert _derived(client, task, "a.pptx", pptx, confirm_normalized=True).json()["status"] == "ok"

    # No placeholder at all: confirm before writing an unchanged file.
    empty = "这份文件没有引用任何占位符。".encode("utf-8")
    pending = _derived(client, task, "空.txt", empty)
    assert pending.json()["status"] == "needs_confirmation" and pending.json()["reasons"] == ["empty"]
    done = _derived(client, task, "空.txt", empty, confirm_empty=True)
    assert done.json()["status"] == "ok" and base64.b64decode(done.json()["content_b64"]) == empty

    assert _derived(client, task, "a.md", text, confirm_normalized="yes").status_code == 400


def test_unknown_or_altered_placeholders_block_without_values(tmp_path, stub_ner):
    client = _client(tmp_path)
    task, ph = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_A}"])

    blocked = _derived(client, task, "a.md", f"{ph[ORG_A]} 与 <ORG_999>".encode("utf-8"), confirm_normalized=True, confirm_empty=True)
    assert blocked.status_code == 422
    assert blocked.json() == {"status": "blocked", "error_types": ["unknown_placeholder"], "diff": {"unknown": ["<ORG_999>"], "altered": []}}

    docx = _docx(f"<w:p><w:r><w:t>{escape(ph[ORG_A])} 与 &lt;ORG_999&gt;</w:t></w:r></w:p>")
    blocked = _derived(client, task, "a.docx", docx)
    assert blocked.status_code == 422
    assert blocked.json()["error_types"] == ["unknown_placeholder"]
    assert blocked.json()["diff"]["unknown"] == [{"part": "word/document.xml", "paragraph": 0, "count": 1}]
    assert ORG_A not in blocked.text

    altered = _derived(client, task, "a.md", "见 <ORG_0O1> 的说明".encode("utf-8"))
    assert altered.status_code == 422 and "altered_placeholder" in altered.json()["error_types"]

    # Nothing is audited as restored when blocked.
    assert not [e for e in client.get("/admin/audit/trusted-refill").json()["events"] if e.get("contract", "").startswith("workbench:derived")]


def test_unsupported_formats_and_encodings_return_415(tmp_path, stub_ner):
    client = _client(tmp_path)
    task, ph = _xlsx_task(client, [f"发包方：{ORG_A}"])
    for name in ("报告.pdf", "截图.PNG", "photo.jpeg", "scan.tiff", "img.heic", "a.webp"):
        response = _derived(client, task, name, b"%PDF-1.4")
        assert response.status_code == 415, name
        assert response.json()["error"]["code"] == "unsupported_derived_format"
        assert "PDF 和图片" in response.json()["error"]["message"]
    for name in ("old.doc", "old.xls", "old.PPT"):
        response = _derived(client, task, name, b"\xd0\xcf\x11\xe0")
        assert response.status_code == 415 and response.json()["error"]["code"] == "legacy_format"
        assert "docx / xlsx / pptx" in response.json()["error"]["message"]
    for name in ("archive.zip", "noext", "a.exe"):
        assert _derived(client, task, name, b"x").status_code == 415

    gbk = f"甲方 {ph[ORG_A]}".encode("gbk")
    response = _derived(client, task, "a.md", gbk)
    assert response.status_code == 415 and response.json()["error"]["code"] == "unsupported_encoding"
    assert response.json()["error"]["message"] == "请把文件另存为 UTF-8 编码后再试"

    # A .pptx that is not a ZIP package (e.g. a renamed legacy file).
    response = _derived(client, task, "fake.pptx", b"\xd0\xcf\x11\xe0" + b"\x00" * 32)
    assert response.status_code == 415 and response.json()["error"]["code"] == "not_a_package"

    # The candidate lookup applies the same rules.
    assert client.post("/api/v1/documents/refill-candidates", json={"file_name": "a.pdf", "content_b64": _b64(b"x")}).status_code == 415
    assert client.post("/api/v1/documents/refill-candidates", json={"file_name": "a.csv", "content_b64": _b64(gbk)}).status_code == 415

    assert _derived(client, "job-missing", "a.md", b"x").status_code == 404


# --- candidate lookup ----------------------------------------------------------------

def test_candidates_rank_recommend_and_flag_ambiguity(tmp_path, stub_ner):
    client = _client(tmp_path, ORG_A, ORG_B)
    first, ph = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_A}"], "第一次.xlsx")
    org, phone = ph[ORG_A], ph[PHONE_A]
    partial, _ = _xlsx_task(client, [f"发包方：{ORG_A}"], "只有单位.xlsx")
    time.sleep(1.05)  # created_at has second resolution
    second, ph2 = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_A}"], "第二次.xlsx")
    assert ph2 == ph  # same values → same placeholders

    nothing = _candidates(client, "空.md", "没有占位符".encode("utf-8"))
    assert nothing == {"status": "ok", "placeholders": 0, "candidates": [], "recommended": None, "ambiguous": False}

    # Two complete candidates with the same values: still recommended (newest).
    markdown = f"甲方 {org}，电话 ＜{phone[1:-1]}＞".encode("utf-8")
    found = _candidates(client, "总结.md", markdown)
    assert found["placeholders"] == 2 and found["ambiguous"] is False
    assert found["recommended"] == second
    order = [c["task"] for c in found["candidates"]]
    assert order == [second, first, partial]  # complete first, newest first; partial last
    top = found["candidates"][0]
    assert top == {
        "task": second, "kind": "job", "label": "第二次.xlsx", "file_format": "xlsx",
        "created_at": top["created_at"], "matched": 2, "unknown": 0, "mapping_size": 2,
    }
    assert found["candidates"][-1]["matched"] == 1 and found["candidates"][-1]["unknown"] == 1

    # Same placeholders, different original values → ambiguous, no recommendation.
    other, ph3 = _xlsx_task(client, [f"发包方：{ORG_B}", f"联系电话{PHONE_B}"], "另一份.xlsx")
    assert ph3[ORG_B] == org and ph3[PHONE_B] == phone
    found = _candidates(client, "总结.md", markdown)
    assert found["ambiguous"] is True and found["recommended"] is None
    assert {c["task"] for c in found["candidates"] if c["unknown"] == 0} == {first, second, other}

    # Office files and plain text bodies are supported; nothing leaks values.
    pptx_found = _candidates(client, "汇报.pptx", _pptx([f"甲方 {org}"]))
    assert pptx_found["placeholders"] == 1 and pptx_found["ambiguous"] is True
    text_found = client.post("/api/v1/documents/refill-candidates", json={"text": f"只提到 {phone}"}).json()
    assert text_found["placeholders"] == 1
    blob = json.dumps([found, pptx_found, text_found], ensure_ascii=False)
    for value in (ORG_A, ORG_B, PHONE_A, PHONE_B):
        assert value not in blob
    audit = [e for e in client.get("/admin/audit/workbench").json()["events"] if e.get("event") == "refill_candidates"]
    assert audit and audit[-1]["placeholder_count"] == 1
    assert any(e["ambiguous"] is True and e["candidate_count"] == 4 and e["placeholder_count"] == 2 for e in audit)
    audit_blob = json.dumps(audit, ensure_ascii=False)
    for value in (ORG_A, ORG_B, PHONE_A, PHONE_B, "甲方"):
        assert value not in audit_blob

    # Deleted tasks (mapping gone) drop out of the candidates.
    client.delete(f"/api/v1/documents/jobs/{other}")
    found = _candidates(client, "总结.md", markdown)
    assert found["ambiguous"] is False and found["recommended"] == second


# --- agent sessions and recovery packages ---------------------------------------------

def test_agent_session_candidate_and_restore_with_text_grew_warning(tmp_path, stub_ner):
    client = _client(tmp_path)
    long_value = "示例长名称建设管理有限责任公司第三分公司华东区域项目部（筹建处）"
    namespace = _agent_session(client, [("<ORG_001>", "ORG", long_value), ("<PERSON_001>", "PERSON", "张三")])

    found = _candidates(client, "汇报.pptx", _pptx(["<ORG_001>"], ["联系人 <PERSON_001>"]))
    agent = [c for c in found["candidates"] if c["kind"] == "agent"]
    assert agent == [{
        "task": "agent:" + namespace, "kind": "agent", "label": "智能体会话", "file_format": None,
        "created_at": agent[0]["created_at"], "matched": 2, "unknown": 0, "mapping_size": 2,
    }]
    assert found["recommended"] == "agent:" + namespace

    response = _derived(client, "agent:" + namespace, "汇报.pptx", _pptx(["<ORG_001>"], ["联系人 <PERSON_001>"]))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["restored_count"] == 2
    assert {"code": "text_grew", "message": "第 1 页文字变长较多，可能超出文本框，请打开检查", "slide": 1} in body["warnings"]
    texts = [unit.text for unit in extract_office_texts(base64.b64decode(body["content_b64"]), "pptx")]
    assert long_value in texts and "联系人 张三" in texts
    events = [e for e in client.get("/admin/audit/trusted-refill").json()["events"] if e.get("contract") == "workbench:derived:pptx"]
    assert events[-1]["app_id"] == "agent" and events[-1]["task_id"] == namespace
    assert long_value not in json.dumps(events, ensure_ascii=False)

    missing = client.post(
        "/api/v1/documents/agent-sessions/ns_missing/refill-derived",
        json={"file_name": "a.md", "content_b64": _b64(b"<ORG_001>")},
    )
    assert missing.status_code == 404


def test_recovery_package_restores_other_formats_without_ledger(tmp_path, stub_ner):
    client = _client(tmp_path)
    task, ph = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_A}"])
    package = client.post(f"/api/v1/documents/{task}/package", json={"passphrase": "correct horse"}).json()["package"]
    docx = _docx(f"<w:p><w:r><w:t>甲方 {escape(ph[ORG_A])}，电话 {escape(ph[PHONE_A])}</w:t></w:r></w:p>")

    def post(passphrase="correct horse", **extra):
        return client.post("/api/v1/documents/refill-derived", json={
            "file_name": "报告.docx", "content_b64": _b64(docx),
            "package": package, "passphrase": passphrase, **extra,
        })

    # The package's ledger is for XLSX; a Word file is still accepted.
    response = post()
    assert response.status_code == 200, response.text
    assert _docx_text(base64.b64decode(response.json()["content_b64"])) == f"甲方 {ORG_A}，电话 {PHONE_A}"
    assert response.json()["file_name"] == "报告（还原）.docx"

    assert post(passphrase="wrong").status_code == 403
    tampered = json.loads(json.dumps(package))
    tampered["binding"]["app_id"] = "someone_else"
    assert client.post("/api/v1/documents/refill-derived", json={
        "file_name": "报告.docx", "content_b64": _b64(docx), "package": tampered, "passphrase": "correct horse",
    }).status_code == 403
    assert client.post("/api/v1/documents/refill-derived", json={
        "file_name": "报告.docx", "content_b64": _b64(docx), "passphrase": "correct horse",
    }).status_code == 400

    # No same-format ledger and no file-hash comparison: a Markdown file works too.
    response = client.post("/api/v1/documents/refill-derived", json={
        "file_name": "notes.markdown", "content_b64": _b64(f"- {ph[ORG_A]}".encode("utf-8")),
        "package": package, "passphrase": "correct horse",
    })
    assert response.status_code == 200, response.text
    assert base64.b64decode(response.json()["content_b64"]).decode("utf-8") == f"- {ORG_A}"
    events = [e for e in client.get("/admin/audit/trusted-refill").json()["events"] if e.get("contract", "").startswith("workbench:derived:")]
    assert [e["contract"] for e in events] == ["workbench:derived:docx", "workbench:derived:markdown"]
    assert all(e["task_id"] == task and e["app_id"] == "wb_docs" for e in events)


# --- answer refill accepts confirm_normalized ------------------------------------------

def test_answer_routes_accept_confirm_normalized(tmp_path, stub_ner):
    client = _client(tmp_path)
    task, ph = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_A}"])
    label, number = ph[ORG_A][1:-1].rsplit("_", 1)
    answer = f"结论：\\<{label}\\_{number}\\> 应按期付款。"

    pending = client.post(f"/api/v1/documents/{task}/refill-answer", json={"answer_markdown": answer})
    assert pending.status_code == 200, pending.text
    data = pending.json()
    assert data["status"] == "needs_confirmation"
    assert data["reasons"] == ["normalized"] and data["normalized"] == {"escaped": 1}
    assert "转义符 1 处" in data["message"]
    assert "restored_markdown" not in data and ORG_A not in pending.text

    done = client.post(f"/api/v1/documents/{task}/refill-answer", json={"answer_markdown": answer, "confirm_normalized": True})
    assert done.status_code == 200, done.text
    assert done.json()["restored_markdown"] == f"结论：{ORG_A} 应按期付款。"
    assert done.json()["summary"]["restored_count"] == 1
    assert done.json()["normalized"] == {"escaped": 1}
    assert client.post(f"/api/v1/documents/{task}/refill-answer", json={"answer_markdown": answer, "confirm_normalized": 1}).status_code == 400

    package = client.post(f"/api/v1/documents/{task}/package", json={"passphrase": "pw"}).json()["package"]
    by_package = client.post("/api/v1/documents/refill-answer", json={
        "answer_markdown": answer, "package": package, "passphrase": "pw", "confirm_normalized": True,
    })
    assert by_package.status_code == 200 and by_package.json()["restored_markdown"] == f"结论：{ORG_A} 应按期付款。"

    namespace = _agent_session(client, [("<ORG_001>", "ORG", ORG_A)])
    route = f"/api/v1/documents/agent-sessions/{namespace}/refill-answer"
    assert client.post(route, json={"answer_markdown": "见 ＜ORG_001＞"}).json()["reasons"] == ["normalized"]
    agent_done = client.post(route, json={"answer_markdown": "见 ＜ORG_001＞", "confirm_normalized": True})
    assert agent_done.json()["status"] == "ok" and agent_done.json()["restored_markdown"] == f"见 {ORG_A}"


# --- admin guard ----------------------------------------------------------------------

def test_new_routes_require_admin_token(tmp_path, stub_ner):
    client = _client(tmp_path)
    task, ph = _xlsx_task(client, [f"发包方：{ORG_A}"])
    body = {"file_name": "a.md", "content_b64": _b64(ph[ORG_A].encode("utf-8"))}
    for route, payload in (
        ("/api/v1/documents/refill-candidates", body),
        (f"/api/v1/documents/{task}/refill-derived", body),
        ("/api/v1/documents/agent-sessions/ns_x/refill-derived", body),
        ("/api/v1/documents/refill-derived", {**body, "package": {}, "passphrase": "x"}),
    ):
        response = client.post(route, json=payload, headers=_NO_TOKEN)
        assert response.status_code == 401, route
        assert ORG_A not in response.text
    # The same request with the token goes through.
    assert _derived(client, task, "a.md", ph[ORG_A].encode("utf-8")).status_code == 200


# --- 修复回归：候选统计与还原同口径、XML、坏映射 -------------------------------------

def test_candidates_bare_placeholder_differences_make_it_ambiguous(tmp_path, stub_ner):
    """A placeholder written without brackets is restored after confirmation,
    so it must take part in the recommendation signature (else the newest task
    is recommended and the wrong phone number is written)."""
    client = _client(tmp_path)
    first, ph = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_A}"], "第一次.xlsx")
    time.sleep(1.05)
    second, ph2 = _xlsx_task(client, [f"发包方：{ORG_A}", f"联系电话{PHONE_B}"], "第二次.xlsx")
    org, phone = ph[ORG_A], ph[PHONE_A]
    assert ph2[ORG_A] == org and ph2[PHONE_B] == phone

    mixed = _candidates(client, "总结.md", f"甲方 {org}，电话 {phone[1:-1]}".encode("utf-8"))
    assert mixed["ambiguous"] is True and mixed["recommended"] is None
    assert mixed["placeholders"] == 2
    assert {c["task"]: (c["matched"], c["unknown"]) for c in mixed["candidates"]} == {first: (2, 0), second: (2, 0)}

    # A file whose placeholders all lost their brackets is not "empty".
    bare_only = _candidates(client, "表.md", f"电话：{phone[1:-1]}".encode("utf-8"))
    assert bare_only["placeholders"] == 1
    assert {c["task"] for c in bare_only["candidates"]} == {first, second}
    assert bare_only["ambiguous"] is True
    for value in (ORG_A, PHONE_A, PHONE_B):
        assert value not in json.dumps([mixed, bare_only], ensure_ascii=False)


def test_candidates_ignore_bracketed_prose_like_standard_numbers(tmp_path, stub_ner):
    client = _client(tmp_path)
    task, ph = _xlsx_task(client, [f"发包方：{ORG_A}"])
    org = ph[ORG_A]
    text = f"甲方 {org} 按《GB50300-2013》验收，参照 [ISO9001]、[ISO 9001] 和【GB 50300】。"
    found = _candidates(client, "验收.md", text.encode("utf-8"))
    assert found["placeholders"] == 1
    assert found["recommended"] == task and found["ambiguous"] is False
    assert [(c["matched"], c["unknown"]) for c in found["candidates"]] == [(1, 0)]

    response = _derived(client, task, "验收.md", text.encode("utf-8"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok" and body["residual"] == 0 and body["warnings"] == []
    assert base64.b64decode(body["content_b64"]).decode("utf-8") == text.replace(org, ORG_A)

    prose_only = _candidates(client, "规范.md", "依据《GB50300-2013》验收。".encode("utf-8"))
    assert prose_only["placeholders"] == 0 and prose_only["candidates"] == []


def test_xml_entity_placeholders_are_exact_and_values_escaped(tmp_path, stub_ner):
    client = _client(tmp_path)
    namespace = _agent_session(client, [("<ORG_001>", "ORG", 'P&G "华东" <分公司>')])
    source = '<?xml version="1.0"?><root><org>&lt;ORG_001&gt;</org><note attr="&lt;ORG_001&gt;"/></root>'
    response = _derived(client, "agent:" + namespace, "合同.xml", source.encode("utf-8"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok" and body["normalized"] == {}  # no "HTML 实体" confirmation
    assert body["mime"].startswith("application/xml")
    restored = base64.b64decode(body["content_b64"]).decode("utf-8")
    from xml.etree import ElementTree as ET

    root = ET.fromstring(restored)  # still well-formed
    assert root.find("org").text == 'P&G "华东" <分公司>'
    assert root.find("note").get("attr") == 'P&G "华东" <分公司>'


def test_candidates_skip_a_mapping_that_cannot_be_decrypted(tmp_path, stub_ner, monkeypatch):
    from tuomin_gateway.store import StoreEncryptionError
    from tuomin_gateway.vault import MappingVault

    client = _client(tmp_path)
    broken, ph = _xlsx_task(client, [f"发包方：{ORG_A}"], "坏.xlsx")
    time.sleep(1.05)
    good, _ = _xlsx_task(client, [f"发包方：{ORG_A}"], "好.xlsx")
    broken_ref = client.app.state.job_store.get_job(broken)["mapping_ref"]
    original_load = MappingVault.load

    def load(self, mapping_ref, *args, **kwargs):
        if mapping_ref == broken_ref:
            raise StoreEncryptionError("invalid macOS encrypted mapping payload")
        return original_load(self, mapping_ref, *args, **kwargs)

    monkeypatch.setattr(MappingVault, "load", load)
    found = _candidates(client, "总结.md", f"甲方 {ph[ORG_A]}".encode("utf-8"))
    assert [c["task"] for c in found["candidates"]] == [good]
    assert found["recommended"] == good
