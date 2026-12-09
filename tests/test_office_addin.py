"""Word / WPS add-in: replace ops, host registration and the trusted API.

Synthetic text only. The installer is always pointed at a temporary home, so
these tests never touch a real WPS or Word configuration.
"""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from tuomin_gateway.office_addin import (
    WORD_MANIFEST_ID,
    WPS_PLUGIN_NAME,
    AddinInstallError,
    AddinInstaller,
    AddinToken,
    addin_url,
    build_replace_ops,
    merge_wps_publish,
    occurrence_starts,
    placeholder_segments,
    remove_wps_publish,
    render_word_manifest,
    wps_registered_url,
)
from tuomin_gateway.service.app import create_app
from tuomin_gateway.service.registry import AppRegistry
from tuomin_gateway.store import MappingStore

_ORG = "示例重工集团有限公司"
_TEXT = (
    "甲方：示例重工集团有限公司\n"
    "联系电话 13800138000，邮箱 zhang@example-corp.test。\n"
    "示例重工集团有限公司负责验收。"
)


# --------------------------------------------------------------------------- #
# pure helpers
# --------------------------------------------------------------------------- #
def _span(text: str, value: str, replacement: str, *, nth: int = 0, label: str = "ORG") -> dict:
    start = occurrence_starts(text, value)[nth]
    return {
        "start": start, "end": start + len(value), "original": value,
        "replacement": replacement, "label": label, "source": "rule", "action": "redact",
    }


def test_ops_replace_every_occurrence_when_all_were_detected():
    text = "甲公司与乙公司，甲公司付款。"
    ops = build_replace_ops(text, [_span(text, "甲公司", "<ORG_001>", nth=0), _span(text, "甲公司", "<ORG_001>", nth=1)])
    assert ops == [{
        "original": "甲公司", "replacement": "<ORG_001>", "label": "ORG", "source": "rule",
        "action": "redact", "nth": None, "total": 2, "count": 2, "excluded": False,
    }]


def test_ops_keep_occurrence_indexes_for_context_dependent_hits():
    # Only the number after the cue word is an account; the same digits later
    # in the text were not detected and must stay.
    text = "账号：62220212345678，流水号 62220212345678。"
    ops = build_replace_ops(text, [_span(text, "62220212345678", "<BANK_ACCOUNT_001>", nth=0, label="BANK_ACCOUNT")])
    assert ops[0]["nth"] == [0]
    assert ops[0]["total"] == 2
    assert ops[0]["count"] == 1


def test_ops_short_value_inside_longer_one_is_not_selected():
    text = "北京示例公司与示例公司签约。"
    spans = [_span(text, "北京示例公司", "<ORG_001>"), _span(text, "示例公司", "<ORG_002>", nth=1)]
    ops = build_replace_ops(text, spans)
    assert [op["original"] for op in ops] == ["北京示例公司", "示例公司"]  # longest first
    short = ops[1]
    assert short["total"] == 2 and short["nth"] == [1]


def test_ops_fall_back_to_all_when_a_span_is_off_the_search_grid():
    text = "aaa"
    span = {"start": 1, "end": 3, "original": "aa", "replacement": "<X_001>", "label": "X"}
    ops = build_replace_ops(text, [span])
    assert ops[0]["nth"] is None and ops[0]["total"] == 1


def test_ops_mark_excluded_values():
    text = "毛重 12 吨，联系人毛重。"
    ops = build_replace_ops(text, [_span(text, "毛重", "<PERSON_001>", nth=1, label="PERSON")], excluded=["毛重"])
    assert ops[0]["excluded"] is True


def test_placeholder_segments_skip_existing_placeholders():
    text = "甲方<ORG_001>，电话 13800138000<CONTACT_002>  "
    assert placeholder_segments(text) == [(0, "甲方"), (11, "，电话 13800138000")]


def test_publish_merge_keeps_other_plugins_and_replaces_ours():
    existing = (
        '<?xml version="1.0" encoding="UTF-8"?><jsplugins>'
        '<jspluginonline name="其他插件" type="wps" url="http://127.0.0.1:9000/"/>'
        f'<jspluginonline name="{WPS_PLUGIN_NAME}" type="wps" url="http://127.0.0.1:1/old/"/>'
        "</jsplugins>"
    )
    merged = merge_wps_publish(existing, "http://127.0.0.1:8765/office-addin/t/tok/wps/")
    root = ET.fromstring(merged)
    names = [item.get("name") for item in root]
    assert names.count(WPS_PLUGIN_NAME) == 1 and "其他插件" in names
    assert wps_registered_url(merged) == "http://127.0.0.1:8765/office-addin/t/tok/wps/"

    removed = remove_wps_publish(merged)
    assert [item.get("name") for item in ET.fromstring(removed)] == ["其他插件"]
    assert remove_wps_publish(removed) is None  # nothing of ours left


def test_publish_merge_refuses_unreadable_file():
    with pytest.raises(AddinInstallError) as raised:
        merge_wps_publish("<not-xml", "http://127.0.0.1:8765/x/")
    assert raised.value.code == "publish_unreadable"


def test_word_manifest_is_valid_xml_and_points_at_the_pane():
    base = addin_url(8765, "tok" * 12)
    manifest = render_word_manifest(base, "1.4.0")
    root = ET.fromstring(manifest)
    namespace = {"o": "http://schemas.microsoft.com/office/appforoffice/1.1"}
    assert root.find("o:Id", namespace).text == WORD_MANIFEST_ID
    assert root.find("o:Version", namespace).text == "1.4.0.0"
    source = root.find("o:DefaultSettings/o:SourceLocation", namespace).get("DefaultValue")
    assert source == base + "taskpane.html?host=word"
    assert root.find("o:AppDomains/o:AppDomain", namespace).text == "http://127.0.0.1:8765"


def test_token_persists_and_verifies(tmp_path):
    token = AddinToken(tmp_path)
    assert token.current() is None and token.verify("anything") is False
    secret = token.ensure()
    assert AddinToken(tmp_path).current() == secret  # survives a restart
    assert token.verify(secret) and not token.verify(secret + "x") and not token.verify(None)
    assert token.rotate() != secret and not token.verify(secret)


def test_installer_writes_into_the_user_office_folders(tmp_path):
    home = tmp_path / "home"
    installer = AddinInstaller(platform="darwin", home=home)
    with pytest.raises(AddinInstallError) as raised:
        installer.install_wps("http://127.0.0.1:8765/a/")
    assert raised.value.code == "host_missing"

    installer.wps_publish_path.parent.parent.mkdir(parents=True)  # WPS has run once
    path = installer.install_wps("http://127.0.0.1:8765/a/")
    assert path == installer.wps_publish_path and installer.wps_url() == "http://127.0.0.1:8765/a/"
    assert installer.uninstall_wps() is True and installer.wps_url() is None
    assert installer.uninstall_wps() is False

    with pytest.raises(AddinInstallError):
        installer.install_word("<x/>")  # Word never launched for this user
    (home / "Library/Containers/com.microsoft.Word/Data").mkdir(parents=True)
    manifest_path = installer.install_word("<x/>")
    assert manifest_path.name == f"{WORD_MANIFEST_ID}.manifest.xml" and installer.word_installed()
    assert installer.uninstall_word() is True and not installer.word_installed()


# --------------------------------------------------------------------------- #
# service API
# --------------------------------------------------------------------------- #
@pytest.fixture
def stub_ner(monkeypatch):
    class _StubNer:
        name = "ner"
        version = "stub"

        def detect(self, text):
            return []

    monkeypatch.setattr("tuomin_gateway.detectors.ner.get_ner_detector", lambda: _StubNer())


@pytest.fixture
def addin(tmp_path, monkeypatch, stub_ner):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("TUOMIN_DATA_DIR", str(data_dir))
    dictionary = tmp_path / "workbench.json"
    dictionary.write_text(json.dumps([{
        "entry_id": "e1", "canonical_value": _ORG, "label": "ORG", "aliases": [],
        "risk_level": "high", "status": "active", "version": "t",
    }], ensure_ascii=False), encoding="utf-8")
    config = tmp_path / "apps.json"
    config.write_text(json.dumps({"apps": {"workbench": {
        "name": "本机工作台", "profile": "file_workbench", "dictionary": str(dictionary),
    }}}, ensure_ascii=False), encoding="utf-8")
    app = create_app(
        registry=AppRegistry.load(config), store=MappingStore(tmp_path / "maps"),
        session_ttl=3600, admin_token="admin-token",
    )
    home = tmp_path / "home"
    app.state.office_addin_installer = AddinInstaller(platform="darwin", home=home)
    secret = app.state.office_addin_token.ensure()
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    client.headers.update({"x-tuomin-addin-token": secret})
    return client, app, home


def _apply(text: str, ops: list[dict]) -> str:
    """What a host does: locate on the untouched text, replace back to front."""
    edits = []
    for op in ops:
        if op["excluded"]:
            continue
        starts = occurrence_starts(text, op["original"])
        wanted = range(len(starts)) if op["nth"] is None else op["nth"]
        edits.extend((starts[i], len(op["original"]), op["replacement"]) for i in wanted)
    for start, length, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[start + length:]
    return text


def test_api_requires_the_pairing_token_and_a_loopback_host(addin):
    client, app, _home = addin
    assert client.get("/office-addin/api/status").status_code == 200
    assert client.get("/office-addin/api/status", headers={"x-tuomin-addin-token": "wrong"}).status_code == 401
    assert client.post("/office-addin/api/redact", json={"text": _TEXT}, headers={"x-tuomin-addin-token": ""}).status_code == 401
    # The admin token is a different credential and must not open add-in routes.
    assert client.get("/office-addin/api/status", headers={"x-tuomin-addin-token": "admin-token"}).status_code == 401
    assert client.get("/office-addin/api/status", headers={"host": "evil.example"}).status_code == 403


def test_static_pane_is_served_but_cannot_escape_its_folder(addin):
    client, _app, _home = addin
    page = client.get("/office-addin/t/any-token/taskpane.html")
    assert page.status_code == 200 and "Tuomin 脱敏" in page.text
    assert page.headers["cache-control"] == "no-cache"
    assert client.get("/office-addin/t/any-token/wps/").status_code == 200
    assert "customUI" in client.get("/office-addin/t/any-token/wps/ribbon.xml").text
    assert client.get("/office-addin/t/any-token/%2e%2e/office_addin.py").status_code == 404
    assert client.get("/office-addin/t/any-token/vendor/office-js/office.js").status_code == 404


def test_redact_returns_ops_that_turn_the_text_into_placeholders(addin):
    client, _app, _home = addin
    response = client.post("/office-addin/api/redact", json={"text": _TEXT})
    assert response.status_code == 200
    data = response.json()
    assert data["doc_id"].startswith("ns_")
    by_original = {op["original"]: op for op in data["ops"]}
    org = by_original[_ORG]
    assert org["label"] == "ORG" and org["label_name"] == "单位名称"
    assert org["source"] == "dictionary" and org["nth"] is None and org["total"] == 2
    assert "13800138000" in by_original and "zhang@example-corp.test" in by_original

    masked = _apply(_TEXT, data["ops"])
    assert _ORG not in masked and "13800138000" not in masked
    assert masked.count(org["replacement"]) == 2
    assert data["label_counts"]["ORG"] == 2


def test_doc_and_restore_round_trip(addin):
    client, _app, _home = addin
    data = client.post("/office-addin/api/redact", json={"text": _TEXT}).json()
    masked = _apply(_TEXT, data["ops"])
    doc_id = data["doc_id"]

    table = client.post("/office-addin/api/doc", json={"doc_id": doc_id}).json()
    assert {entry["original"] for entry in table["entries"]} >= {_ORG, "13800138000"}

    import re

    placeholders = re.findall(r"<[A-Z][A-Z0-9_]*_\d{3,}>", masked)
    restored = client.post(
        "/office-addin/api/restore", json={"doc_id": doc_id, "placeholders": placeholders + ["<ORG_999>"]}
    ).json()
    assert restored["unknown"] == ["<ORG_999>"]
    text = masked
    for pair in restored["pairs"]:
        text = text.replace(pair["placeholder"], pair["original"])
    assert text == _TEXT

    assert client.post("/office-addin/api/doc", json={"doc_id": "ns_missing"}).status_code == 404
    assert client.post("/office-addin/api/restore", json={"doc_id": doc_id, "placeholders": "x"}).status_code == 400


def test_second_run_keeps_existing_placeholders_and_numbers(addin):
    client, _app, _home = addin
    first = client.post("/office-addin/api/redact", json={"text": _TEXT}).json()
    masked = _apply(_TEXT, first["ops"])
    org_placeholder = next(op["replacement"] for op in first["ops"] if op["original"] == _ORG)

    # The user typed a new line with the same company and a new phone number.
    edited = masked + "\n补充：示例重工集团有限公司，电话 13900139000。<OTHER_007>"
    second = client.post("/office-addin/api/redact", json={"doc_id": first["doc_id"], "text": edited}).json()
    assert second["doc_id"] == first["doc_id"]
    by_original = {op["original"]: op for op in second["ops"]}
    assert by_original[_ORG]["replacement"] == org_placeholder  # same entity, same placeholder
    assert set(by_original) == {_ORG, "13900139000"}
    assert second["foreign_placeholders"] == ["<OTHER_007>"]
    again = _apply(edited, second["ops"])
    assert again.count(org_placeholder) == 3 and "<OTHER_007>" in again


def test_excluded_value_is_left_alone_on_the_next_run(addin):
    client, _app, _home = addin
    first = client.post("/office-addin/api/redact", json={"text": _TEXT}).json()
    doc_id = first["doc_id"]
    assert client.post(
        "/office-addin/api/exclude", json={"doc_id": doc_id, "original": "13800138000", "excluded": True}
    ).json()["excluded_count"] == 1

    second = client.post("/office-addin/api/redact", json={"doc_id": doc_id, "text": _TEXT}).json()
    phone = next(op for op in second["ops"] if op["original"] == "13800138000")
    assert phone["excluded"] is True
    assert "13800138000" in _apply(_TEXT, second["ops"])
    assert "13800138000" in client.post("/office-addin/api/doc", json={"doc_id": doc_id}).json()["excluded"]

    client.post("/office-addin/api/exclude", json={"doc_id": doc_id, "original": "13800138000", "excluded": False})
    third = client.post("/office-addin/api/redact", json={"doc_id": doc_id, "text": _TEXT}).json()
    assert next(op for op in third["ops"] if op["original"] == "13800138000")["excluded"] is False


def test_redact_rejects_empty_text_and_unknown_dictionary(addin):
    client, _app, _home = addin
    assert client.post("/office-addin/api/redact", json={"text": "  "}).status_code == 400
    assert client.post("/office-addin/api/redact", json={"text": _TEXT, "app_id": "nope"}).status_code == 400


def test_nothing_sensitive_is_written_to_the_audit_or_call_ledger(addin, tmp_path):
    client, _app, _home = addin
    data = client.post("/office-addin/api/redact", json={"text": _TEXT}).json()
    client.post("/office-addin/api/doc", json={"doc_id": data["doc_id"]})
    client.post("/office-addin/api/restore", json={"doc_id": data["doc_id"], "placeholders": ["<ORG_001>"]})
    written = b"".join(
        path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file() and path.suffix in {".jsonl", ".json", ".db", ".sqlite"} and "maps" in path.parts
    )
    assert written  # the ledger / audit files exist
    for secret in (_ORG, "13800138000", "zhang@example-corp.test"):
        assert secret.encode("utf-8") not in written


def test_admin_install_registers_wps_with_the_token_url(addin):
    client, app, home = addin
    admin = {"x-tuomin-admin-token": "admin-token"}
    assert client.get("/admin/office-addin").status_code == 401  # admin surface, not add-in token

    status = client.get("/admin/office-addin", headers=admin).json()
    assert status["wps"] == {
        "present": False, "installed": False, "current": False,
        "path": str(app.state.office_addin_installer.wps_publish_path),
    }
    missing = client.post("/admin/office-addin/install", json={"host": "wps"}, headers=admin)
    assert missing.status_code == 409 and missing.json()["error"]["code"] == "host_missing"

    app.state.office_addin_installer.wps_publish_path.parent.parent.mkdir(parents=True)
    installed = client.post("/admin/office-addin/install", json={"host": "wps"}, headers=admin).json()
    assert installed["wps"]["installed"] is True and installed["wps"]["current"] is True
    secret = app.state.office_addin_token.current()
    assert app.state.office_addin_installer.wps_url() == f"http://127.0.0.1:8765/office-addin/t/{secret}/wps/"

    removed = client.post("/admin/office-addin/uninstall", json={"host": "wps"}, headers=admin).json()
    assert removed["wps"]["installed"] is False
    assert client.post("/admin/office-addin/install", json={"host": "excel"}, headers=admin).status_code == 400


def test_one_run_gives_a_repeated_name_a_single_placeholder(addin):
    # The rule only fires next to the cue word; the bare repeat further down is
    # found because the value is known by then. One click must already settle
    # on the result a second click would produce.
    client, _app, _home = addin
    text = "乙方：星河精密设备有限公司\n验收由星河精密设备有限公司负责。"
    first = client.post("/office-addin/api/redact", json={"text": text}).json()
    company = [op for op in first["ops"] if op["original"] == "星河精密设备有限公司"]
    assert len(company) == 1 and company[0]["nth"] is None and company[0]["total"] == 2
    masked = _apply(text, first["ops"])
    assert "星河精密设备有限公司" not in masked

    again = client.post("/office-addin/api/redact", json={"doc_id": first["doc_id"], "text": masked}).json()
    assert again["ops"] == []  # idempotent
    table = client.post("/office-addin/api/doc", json={"doc_id": first["doc_id"]}).json()
    assert len({entry["placeholder"] for entry in table["entries"]}) == len(table["entries"])
    assert [e["placeholder"] for e in table["entries"] if e["original"] == "星河精密设备有限公司"] == [company[0]["replacement"]]


def test_rule_and_model_hits_on_the_same_name_share_one_placeholder(addin, monkeypatch):
    # "乙方：X" is a SUPPLIER by rule; the model calls the bare repeat an ORG.
    # To a reader those must be one party, and the rule outranks the model.
    from tuomin_gateway.schemas import DetectionSpan, hash_text

    name = "星河精密设备有限公司"
    text = f"乙方：{name}\n验收由{name}负责。"

    class _OrgNer:
        name = "ner"
        version = "stub"

        def detect(self, value):
            start = value.rfind(name)
            if start <= value.find(name):
                return []
            return [DetectionSpan(
                start=start, end=start + len(name), label="ORG", confidence=0.99, source="model",
                detector_version="stub", text_hash=hash_text(name), risk_level="high",
            )]

    monkeypatch.setattr("tuomin_gateway.detectors.ner.get_ner_detector", lambda: _OrgNer())
    client, _app, _home = addin
    data = client.post("/office-addin/api/redact", json={"text": text}).json()
    company = [op for op in data["ops"] if op["original"] == name]
    assert len(company) == 1
    assert company[0]["replacement"].startswith("<SUPPLIER_") and company[0]["nth"] is None
    table = client.post("/office-addin/api/doc", json={"doc_id": data["doc_id"]}).json()
    assert [entry["placeholder"] for entry in table["entries"] if entry["original"] == name] == [company[0]["replacement"]]


def test_refresh_repoints_installed_hosts_after_a_port_change(addin):
    client, app, home = addin
    admin = {"x-tuomin-admin-token": "admin-token"}
    installer = app.state.office_addin_installer
    installer.wps_publish_path.parent.parent.mkdir(parents=True)
    (home / "Library/Containers/com.microsoft.Word/Data").mkdir(parents=True)

    # Nothing installed: refresh must not install anything on its own.
    assert client.post("/admin/office-addin/refresh", headers=admin).json()["refreshed"] == []
    assert installer.wps_url() is None and not installer.word_installed()

    for host in ("wps", "word"):
        view = client.post("/admin/office-addin/install", json={"host": host}, headers=admin).json()
        assert view[host]["installed"] is True and view[host]["current"] is True

    # The gateway comes back on another port.
    moved = TestClient(app, base_url="http://127.0.0.1:8770")
    moved.headers.update(admin)
    stale = moved.get("/admin/office-addin").json()
    assert stale["wps"]["current"] is False and stale["word"]["current"] is False
    refreshed = moved.post("/admin/office-addin/refresh").json()
    assert refreshed["refreshed"] == ["wps", "word"]
    assert refreshed["wps"]["current"] is True and refreshed["word"]["current"] is True
    assert ":8770/office-addin/t/" in installer.wps_url()
    assert ":8770/office-addin/t/" in installer.word_manifest_path.read_text(encoding="utf-8")


def test_demo_mode_never_writes_office_configuration(addin):
    client, app, _home = addin
    admin = {"x-tuomin-admin-token": "admin-token"}
    installer = app.state.office_addin_installer
    installer.wps_publish_path.parent.parent.mkdir(parents=True)
    app.state.demo = True
    for path, body in (("install", {"host": "wps"}), ("uninstall", {"host": "wps"}), ("refresh", None)):
        response = client.post(f"/admin/office-addin/{path}", json=body, headers=admin)
        assert response.status_code == 403 and response.json()["error"]["code"] == "demo_mode"
    assert installer.wps_url() is None


def test_a_wrong_value_recorded_by_an_earlier_run_is_not_reapplied(addin):
    # Simulate a record written by an older, buggier rule: a clause fragment
    # stored as a company. The document was later restored to plain text.
    client, app, _home = addin
    from dataclasses import replace as dc_replace

    from tuomin_gateway.schemas import MappingEntry, hash_text

    text = "承包商应自费为其参与本工程施工的人员办理保险。联系电话 13800138000。"
    first = client.post("/office-addin/api/redact", json={"text": text}).json()
    doc_id = first["doc_id"]
    junk = "应自费为其参与本工程"
    from tuomin_gateway.namespace_vault import NamespaceVault
    from tuomin_gateway.office_addin import ADDIN_APP_ID

    vault = NamespaceVault(app.state.office_addin_store)
    state = vault.load(doc_id, app_id=ADDIN_APP_ID)
    vault.save(dc_replace(state, entries=[
        *state.entries,
        MappingEntry(placeholder="<SUPPLIER_001>", label="SUPPLIER", original_value=junk, text_hash=hash_text(junk)),
    ]))

    again = client.post("/office-addin/api/redact", json={"doc_id": doc_id, "text": text}).json()
    assert all(op["original"] != junk for op in again["ops"])
    assert any(op["original"] == "13800138000" for op in again["ops"])


def test_remembered_value_still_covers_a_new_mention_while_its_placeholder_is_in_the_document(addin):
    client, _app, _home = addin
    text = "甲方：示例重工集团有限公司。"
    first = client.post("/office-addin/api/redact", json={"text": text}).json()
    masked = _apply(text, first["ops"])
    org = next(op["replacement"] for op in first["ops"] if op["original"] == _ORG)
    edited = masked + "另由示例重工集团有限公司负责验收。"
    second = client.post("/office-addin/api/redact", json={"doc_id": first["doc_id"], "text": edited}).json()
    assert [op["replacement"] for op in second["ops"] if op["original"] == _ORG] == [org]


def test_amount_is_not_split_by_a_remembered_number(addin):
    client, _app, _home = addin
    text = "如逾期，每日罚款5万。\n合同价款为人民币5万元。"
    data = client.post("/office-addin/api/redact", json={"text": text}).json()
    originals = sorted(op["original"] for op in data["ops"] if op["label"] == "AMOUNT")
    assert "人民币" not in originals and "元" not in originals
    assert "人民币5万元" in originals


def test_declared_short_name_gets_a_placeholder_linked_to_the_full_name(addin):
    client, _app, _home = addin
    text = (
        "甲方：示例重工集团有限公司（以下简称“示例重工”），乙方：星河精密设备有限公司。\n"
        "示例重工应按期付款。乙方：星河精密设备有限公司负责安装。"
    )
    data = client.post("/office-addin/api/redact", json={"text": text}).json()
    by_original = {op["original"]: op for op in data["ops"]}
    full = by_original[_ORG]["replacement"]
    short = by_original["示例重工"]["replacement"]
    assert short.startswith(full[:-1] + "_ALIAS_")
    # The declaration and the later mention; the copy inside the full name is
    # covered by the full name's own placeholder.
    assert by_original["示例重工"]["count"] == 2 and by_original["示例重工"]["total"] == 3
    masked = _apply(text, data["ops"])
    assert "示例重工" not in masked
    # Each spelling refills to exactly what was written.
    import re

    restored = client.post("/office-addin/api/restore", json={
        "doc_id": data["doc_id"], "placeholders": re.findall(r"<[A-Z][A-Z0-9_]*_\d{3,}>", masked),
    }).json()
    text_back = masked
    for pair in sorted(restored["pairs"], key=lambda item: -len(item["placeholder"])):
        text_back = text_back.replace(pair["placeholder"], pair["original"])
    assert text_back == text


def test_alias_helpers():
    from tuomin_gateway.detectors.aliases import declared_aliases, prefix_aliases

    assert declared_aliases("中国示例建筑第八工程局有限公司（以下简称“示例八局”）") == {
        "示例八局": "中国示例建筑第八工程局有限公司"
    }
    assert declared_aliases("示例重工集团有限公司（以下简称“甲方”）") == {}  # a role, not a name
    assert prefix_aliases([("ORG", "星河"), ("ORG", "星河新能源")]) == {"星河": "星河新能源"}
    # Two different companies share the prefix: ambiguous, nothing linked.
    assert prefix_aliases([("ORG", "星河"), ("ORG", "星河新能源"), ("ORG", "星河置地")]) == {}


def test_product_brands_stay_but_a_party_declared_by_a_brand_name_is_masked(addin, monkeypatch):
    # Equipment brands in a specification are public and stay; a
    # party whose declared short name happens to be a brand is still masked.
    from tuomin_gateway.schemas import DetectionSpan, hash_text

    text = (
        "甲方：示例重工集团有限公司（以下简称“格力”）。\n"
        "电梯品牌：OTIS奥的斯电梯、通力KONE电梯或同等档次。\n格力应按期付款。"
    )
    tagged = ["OTIS奥的斯电梯", "通力KONE电梯", "格力"]

    class _BrandNer:
        name = "ner"
        version = "stub"

        def detect(self, value):
            spans = []
            for word in tagged:
                start = value.find(word)
                while start >= 0:
                    spans.append(DetectionSpan(
                        start=start, end=start + len(word), label="ORG", confidence=0.99, source="model",
                        detector_version="stub", text_hash=hash_text(word), risk_level="high",
                    ))
                    start = value.find(word, start + len(word))
            # The real detector screens its spans the same way.
            from tuomin_gateway.detectors.ner import _postprocess_model_spans

            return _postprocess_model_spans(value, spans)

    monkeypatch.setattr("tuomin_gateway.detectors.ner.get_ner_detector", lambda: _BrandNer())
    client, _app, _home = addin
    data = client.post("/office-addin/api/redact", json={"text": text}).json()
    originals = {op["original"] for op in data["ops"]}
    assert "格力" in originals
    masked = _apply(text, data["ops"])
    assert "OTIS奥的斯电梯" in masked and "通力KONE电梯" in masked
    assert "格力" not in masked
