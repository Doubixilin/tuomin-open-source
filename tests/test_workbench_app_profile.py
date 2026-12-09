"""规则助手一期 §3：文件工作台与剪贴板跟随应用规则。

绑定应用的 parse / redact-docx / redact-office 用该应用的档位；不可逆档位回退
file_workbench 并给出 profile_fallback；剪贴板 configure 保留已有可逆 profile。
所有文本、单位名均为合成数据。
"""
from __future__ import annotations

import base64
import io
import json

import pytest

from test_documents_api import (  # noqa: F401
    _docx_text,
    _package,
    _setup,
    _setup_with_apps,
    _simple_docx,
    stub_ner,
)
from tuomin_gateway.document.office_patch import extract_office_texts

ORG = "示例建设单位A"
AMOUNT = "人民币500000元"
TEXT = f"发包方：{ORG}\n合同金额：{AMOUNT}\n"

# 规则助手编译出的档位形状：从 file_workbench 出发，只把金额放行。
KEEP_AMOUNT = {
    "base": "file_workbench",
    "name": "rule_assistant",
    "use_ner": False,
    "action": {"AMOUNT": "pass"},
}
# 含不可逆泛化：文件工作台必须回退。
GENERALIZING = {
    "base": "file_workbench",
    "use_ner": False,
    "action": {"AMOUNT": "pass"},
    "generalize": {"AMOUNT": "amount_bucket"},
}


def _client(tmp_path, profile, *, dictionary=True):
    entry = {"profile": profile}
    if dictionary:
        path = tmp_path / "dict.json"
        path.write_text(json.dumps(
            [{"canonical_value": ORG, "aliases": [], "label": "ORG", "status": "active"}],
            ensure_ascii=False,
        ), encoding="utf-8")
        entry["dictionary"] = str(path)
    return _setup_with_apps(tmp_path, {"wb_rules": entry})


def _parse(client, text=TEXT, app_id="wb_rules"):
    params = {"filename": "a.txt"}
    if app_id is not None:
        params["app_id"] = app_id
    return client.post("/api/v1/documents/parse", params=params, content=text.encode("utf-8"))


def _job(client, task_id):
    jobs = client.get("/api/v1/documents/jobs").json()["jobs"]
    return next(job for job in jobs if job["task_id"] == task_id)


def _xlsx(org: str, amount: str) -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = "发包方"
    sheet["B1"] = org
    sheet["A2"] = "合同金额"
    sheet["B2"] = amount
    stream = io.BytesIO()
    workbook.save(stream)
    return stream.getvalue()


# --- parse ---------------------------------------------------------------------

def test_parse_bound_app_uses_app_profile(tmp_path):
    client = _client(tmp_path, KEEP_AMOUNT)
    response = _parse(client)
    assert response.status_code == 200, response.text
    parsed = response.json()
    markdown = parsed["redacted_markdown"]
    assert AMOUNT in markdown  # 应用规则放行金额
    assert ORG not in markdown and "<ORG_" in markdown  # 单位名仍替换
    assert parsed["manifest"]["profile"] == "rule_assistant"
    assert _job(client, parsed["task_id"])["profile"] == "rule_assistant"
    assert not any(w["code"] == "profile_fallback" for w in parsed["warnings"])
    assert parsed["egress"]["egress_allowed"] is True, parsed["egress"]["reasons"]


def test_parse_unbound_keeps_file_workbench(tmp_path, stub_ner):
    client = _setup(tmp_path)
    response = _parse(client, app_id=None)
    assert response.status_code == 200, response.text
    parsed = response.json()
    assert AMOUNT not in parsed["redacted_markdown"]  # 默认档位替换金额
    assert parsed["manifest"]["profile"] == "file_workbench"
    assert _job(client, parsed["task_id"])["profile"] == "file_workbench"


def test_parse_irreversible_profile_falls_back_with_warning(tmp_path, stub_ner):
    client = _client(tmp_path, GENERALIZING)
    response = _parse(client)
    assert response.status_code == 200, response.text
    parsed = response.json()
    assert AMOUNT not in parsed["redacted_markdown"]  # 回退后按 file_workbench 替换
    assert ORG not in parsed["redacted_markdown"]
    fallback = [w for w in parsed["warnings"] if w["code"] == "profile_fallback"]
    assert fallback and "不可逆" in fallback[0]["message"]
    assert parsed["manifest"]["profile"] == "file_workbench"
    assert _job(client, parsed["task_id"])["profile"] == "file_workbench"


def test_parse_broken_app_profile_fails_closed(tmp_path):
    client = _client(tmp_path, {"base": "file_workbench", "no_such_field": True})
    response = _parse(client)
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "profile_unavailable"
    assert body["egress_allowed"] is False


def test_parse_ner_required_profile_without_ner_fails_closed(tmp_path, monkeypatch):
    def unavailable():
        raise RuntimeError("synthetic: model missing")

    monkeypatch.setattr("tuomin_gateway.detectors.ner.get_ner_detector", unavailable)
    monkeypatch.setattr("tuomin_gateway.ner_cache.detect", lambda text, ner: [], raising=False)
    client = _client(tmp_path, {"base": "file_workbench", "use_ner": True, "ner_required": True})
    response = _parse(client)
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "required_detector_unavailable"
    assert body["egress_allowed"] is False
    assert ORG not in response.text and AMOUNT not in response.text


def test_residual_scan_not_weakened_by_app_guard_settings(tmp_path):
    # 应用关掉输出密钥扫描、把告警门槛调到 critical，文件出站闸门仍按默认档位扫描。
    fake_value = "Kj8mQ2vX9zL4pR"
    client = _client(tmp_path, {
        **KEEP_AMOUNT, "scan_output_secrets": False, "alert_min_severity": "critical",
    })
    response = _parse(client, text=f"pwd={fake_value} 妥善保管\n")
    assert response.status_code == 200, response.text
    egress = response.json()["egress"]
    assert egress["egress_allowed"] is False
    assert egress["residual_scan"]["status"] in {"alert", "block"}


def test_parse_with_app_profile_task_refill_round_trip(tmp_path):
    client = _client(tmp_path, KEEP_AMOUNT)
    parsed = _parse(client).json()
    refill = client.post(
        f"/api/v1/documents/{parsed['task_id']}/refill",
        json={"redacted_markdown": parsed["redacted_markdown"]},
    )
    assert refill.status_code == 200, refill.text
    assert refill.json()["status"] == "ok"
    assert ORG in refill.json()["restored_markdown"]
    package = _package(client, parsed["task_id"])
    assert package  # 导出恢复包沿用 job 里的实际档位名
    restored = client.post("/api/v1/documents/refill", json={
        "redacted_markdown": parsed["redacted_markdown"],
        "package": package, "passphrase": "correct horse",
    })
    assert restored.status_code == 200, restored.text
    assert ORG in restored.json()["restored_markdown"]


# --- redact-docx / redact-office -------------------------------------------------

def test_redact_docx_bound_app_uses_app_profile(tmp_path):
    client = _client(tmp_path, KEEP_AMOUNT)
    source = _simple_docx(f"发包方：{ORG}，合同金额：{AMOUNT}。")
    response = client.post(
        "/api/v1/documents/redact-docx",
        params={"filename": "contract.docx", "app_id": "wb_rules"},
        content=source,
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    redacted_text = _docx_text(base64.b64decode(parsed["redacted_docx_b64"]))
    assert AMOUNT in redacted_text
    assert ORG not in redacted_text and "<ORG_001>" in redacted_text
    assert _job(client, parsed["task_id"])["profile"] == "rule_assistant"

    refill = client.post(
        f"/api/v1/documents/{parsed['task_id']}/refill-office",
        json={"redacted_docx_b64": parsed["redacted_docx_b64"]},
    )
    assert refill.status_code == 200, refill.text
    restored = _docx_text(base64.b64decode(refill.json()["restored_docx_b64"]))
    assert restored == f"发包方：{ORG}，合同金额：{AMOUNT}。"


def test_redact_docx_irreversible_profile_falls_back(tmp_path, stub_ner):
    client = _client(tmp_path, GENERALIZING)
    response = client.post(
        "/api/v1/documents/redact-docx",
        params={"filename": "contract.docx", "app_id": "wb_rules"},
        content=_simple_docx(f"发包方：{ORG}，合同金额：{AMOUNT}。"),
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    redacted_text = _docx_text(base64.b64decode(parsed["redacted_docx_b64"]))
    assert AMOUNT not in redacted_text and ORG not in redacted_text
    assert any(w["code"] == "profile_fallback" for w in parsed["warnings"])
    assert _job(client, parsed["task_id"])["profile"] == "file_workbench"


def test_redact_office_xlsx_bound_app_uses_app_profile(tmp_path):
    pytest.importorskip("openpyxl")
    client = _client(tmp_path, KEEP_AMOUNT)
    response = client.post(
        "/api/v1/documents/redact-office",
        params={"filename": "synthetic.xlsx", "app_id": "wb_rules"},
        content=_xlsx(ORG, AMOUNT),
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    texts = "\n".join(
        unit.text for unit in extract_office_texts(base64.b64decode(parsed["redacted_office_b64"]), "xlsx")
    )
    assert AMOUNT in texts
    assert ORG not in texts
    assert _job(client, parsed["task_id"])["profile"] == "rule_assistant"

    refill = client.post(
        f"/api/v1/documents/{parsed['task_id']}/refill-office",
        json={"file_format": "xlsx", "redacted_office_b64": parsed["redacted_office_b64"]},
    )
    assert refill.status_code == 200, refill.text
    restored = "\n".join(
        unit.text for unit in extract_office_texts(base64.b64decode(refill.json()["restored_office_b64"]), "xlsx")
    )
    assert ORG in restored


def test_redact_office_irreversible_profile_falls_back(tmp_path, stub_ner):
    pytest.importorskip("openpyxl")
    client = _client(tmp_path, GENERALIZING)
    response = client.post(
        "/api/v1/documents/redact-office",
        params={"filename": "synthetic.xlsx", "app_id": "wb_rules"},
        content=_xlsx(ORG, AMOUNT),
    )
    assert response.status_code == 200, response.text
    parsed = response.json()
    texts = "\n".join(
        unit.text for unit in extract_office_texts(base64.b64decode(parsed["redacted_office_b64"]), "xlsx")
    )
    assert AMOUNT not in texts and ORG not in texts
    assert any(w["code"] == "profile_fallback" for w in parsed["warnings"])
    assert _job(client, parsed["task_id"])["profile"] == "file_workbench"


def test_redact_office_broken_app_profile_fails_closed(tmp_path):
    client = _client(tmp_path, "no_such_profile")
    response = client.post(
        "/api/v1/documents/redact-docx",
        params={"filename": "contract.docx", "app_id": "wb_rules"},
        content=_simple_docx(f"发包方：{ORG}。"),
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "profile_unavailable"


# --- 剪贴板注册 -------------------------------------------------------------------

class _Admin:
    """Fake admin client: GET /admin/apps/clipboard 返回预设条目，记录 PUT。"""

    def __init__(self, existing=None, status=200):
        self.existing, self.status, self.calls = existing, status, []

    def request(self, method, path, payload=None, **kwargs):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/admin/apps/clipboard":
            if self.existing is None:
                return 404, {"detail": "app 不存在: clipboard"}
            return self.status, {"app_id": "clipboard", "entry": self.existing}
        if method == "GET" and path.startswith("/admin/apps/"):
            return 200, {"entry": {"dictionary": "synthetic.json"}}
        return 200, {}

    def put_entry(self):
        return next(payload for method, _, payload in self.calls if method == "PUT")


def _registration(tmp_path, client):
    pytest.importorskip("objc")
    import secrets

    from tuomin_gateway.shell.registration import ClipboardRegistration

    return ClipboardRegistration(client, secrets.token_urlsafe(32), tmp_path)


def test_configure_keeps_existing_reversible_profile(tmp_path):
    client = _Admin({"profile": KEEP_AMOUNT, "name": "剪贴板"})
    _registration(tmp_path, client).configure()
    assert client.put_entry()["profile"] == KEEP_AMOUNT


def test_configure_keeps_existing_named_profile(tmp_path):
    client = _Admin({"profile": "kb"})
    _registration(tmp_path, client).configure("wb_docs")
    entry = client.put_entry()
    assert entry["profile"] == "kb"
    assert entry["dictionary"] == "synthetic.json"


@pytest.mark.parametrize("existing", [
    None,                                   # 尚未注册
    {"name": "剪贴板"},                      # 没有 profile 键
    {"profile": GENERALIZING},              # 不可逆
    {"profile": "no_such_profile"},         # 无法构造
    {"profile": {"base": "file_workbench", "bogus": 1}},
    {"profile": 42},
])
def test_configure_falls_back_to_file_workbench(tmp_path, existing):
    client = _Admin(existing)
    _registration(tmp_path, client).configure()
    assert client.put_entry()["profile"] == "file_workbench"


def test_configure_falls_back_when_lookup_fails(tmp_path):
    client = _Admin({"profile": KEEP_AMOUNT}, status=503)
    _registration(tmp_path, client).configure()
    assert client.put_entry()["profile"] == "file_workbench"


# --- 原生壳：词典来源与规则来源分开（profile_app）----------------------------------


def _split_client(tmp_path):
    path = tmp_path / "dict.json"
    path.write_text(json.dumps(
        [{"canonical_value": ORG, "aliases": [], "label": "ORG", "status": "active"}],
        ensure_ascii=False,
    ), encoding="utf-8")
    return _setup_with_apps(tmp_path, {
        # 「词典来源」选的应用：规则是默认的（金额替换）。
        "dict_src": {"profile": {"base": "file_workbench", "use_ner": False}, "dictionary": str(path)},
        # 规则助手「文件工作台与剪贴板」改的是 workbench：金额放行。
        "workbench": {"profile": KEEP_AMOUNT},
    })


def test_parse_profile_app_separates_rules_from_dictionary(tmp_path):
    client = _split_client(tmp_path)
    params = {"filename": "a.txt", "app_id": "dict_src", "profile_app": "workbench"}
    response = client.post("/api/v1/documents/parse", params=params, content=TEXT.encode("utf-8"))
    assert response.status_code == 200, response.text
    parsed = response.json()
    assert AMOUNT in parsed["redacted_markdown"]  # 规则跟随 workbench
    assert ORG not in parsed["redacted_markdown"]  # 词典来自 dict_src
    job = _job(client, parsed["task_id"])
    assert job["profile"] == "rule_assistant" and job["app_id"] == "dict_src"

    # 不带 profile_app 时仍按绑定应用自己的规则。
    plain = _parse(client, app_id="dict_src").json()
    assert AMOUNT not in plain["redacted_markdown"]


def test_redact_office_profile_app_separates_rules(tmp_path):
    pytest.importorskip("openpyxl")
    client = _split_client(tmp_path)
    response = client.post(
        "/api/v1/documents/redact-office",
        params={"filename": "a.xlsx", "app_id": "dict_src", "profile_app": "workbench"},
        content=_xlsx(ORG, AMOUNT),
    )
    assert response.status_code == 200, response.text
    texts = " ".join(unit.text for unit in extract_office_texts(
        base64.b64decode(response.json()["redacted_office_b64"]), "xlsx"))
    assert AMOUNT in texts and ORG not in texts


def test_profile_app_is_validated(tmp_path):
    client = _split_client(tmp_path)
    body = TEXT.encode("utf-8")
    unknown = client.post("/api/v1/documents/parse",
                          params={"filename": "a.txt", "app_id": "dict_src", "profile_app": "nope"}, content=body)
    assert unknown.status_code == 404
    unbound = client.post("/api/v1/documents/parse",
                          params={"filename": "a.txt", "profile_app": "workbench"}, content=body)
    assert unbound.status_code == 400
    empty = client.post("/api/v1/documents/redact-docx",
                        params={"filename": "a.docx", "app_id": "dict_src", "profile_app": " "},
                        content=_simple_docx(TEXT))
    assert empty.status_code == 400


def test_shell_file_redactor_sends_profile_app(tmp_path):
    from tuomin_gateway.file_redact import redact_file
    from tuomin_gateway.shell.files import FileRedactor

    source = tmp_path / "a.xlsx"
    source.write_bytes(b"PK")
    routes = []

    def post(route, body):
        routes.append(route)
        return 200, {"task_id": "t", "file_format": "xlsx",
                     "redacted_office_b64": base64.b64encode(b"X").decode(),
                     "egress": {"egress_allowed": True}}

    redactor = FileRedactor("http://127.0.0.1:1", "t", app_id=lambda: "dict_src",
                            profile_app=lambda: "workbench", notify=lambda *a: None, post=post)
    redactor.run([str(source)])
    assert "app_id=dict_src" in routes[-1] and "profile_app=workbench" in routes[-1]
    # 词典来源就是 workbench 时不重复带参数；未绑定应用时也不带。
    redact_file(source, post=post, app_id="workbench", profile_app="workbench")
    assert "profile_app" not in routes[-1]
    redact_file(source, post=post, app_id=None, profile_app="workbench")
    assert "profile_app" not in routes[-1] and "app_id" not in routes[-1]
