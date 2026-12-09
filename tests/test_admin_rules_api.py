"""规则助手一期：注册表原子写、管理端 PUT/PATCH 校验与 /admin/rules/* 路由。"""
from __future__ import annotations

import json
import os
import stat
import threading

import pytest
from fastapi.testclient import TestClient

from tuomin_gateway.service.admin_rules import app_target_key
from tuomin_gateway.service.app import create_app
from tuomin_gateway.service.registry import AppRegistry
from tuomin_gateway.store import MappingStore

ORG_VALUE = "示建集团"
PROJECT_VALUE = "绿洲项目"
PROJECT_ALIAS = "绿洲"
APP_DISPLAY_NAME = "机密显示名称"
NOTE_TEXT = "这是AI的说明文字甲乙丙"
DEMO_KEY = app_target_key("demoapp")
TRY_TEXT = f"{ORG_VALUE}与对方签约，合同金额 120 万元，签订日期 2026年3月1日。"


class _StubNer:
    name = "ner"
    version = "stub"

    def detect(self, text):
        return []


@pytest.fixture(autouse=True)
def _stub_ner(monkeypatch):
    monkeypatch.setattr("tuomin_gateway.detectors.ner.get_ner_detector", lambda: _StubNer())


def _setup(tmp_path):
    dict_path = tmp_path / "dict.json"
    dict_path.write_text(json.dumps([
        {"entry_id": "e1", "canonical_value": ORG_VALUE, "label": "ORG", "aliases": [],
         "risk_level": "high", "status": "active", "version": "t"},
        {"entry_id": "e2", "canonical_value": PROJECT_VALUE, "label": "PROJECT",
         "aliases": [PROJECT_ALIAS], "risk_level": "high", "status": "active", "version": "t"},
    ], ensure_ascii=False), encoding="utf-8")
    cfg = tmp_path / "apps.json"
    cfg.write_text(json.dumps({"_comment": "synthetic", "apps": {
        "workbench": {"name": "文件工作台", "profile": "file_workbench", "dictionary": str(dict_path)},
        "clipboard": {"name": "剪贴板", "sensitivity": "strict", "dictionary": str(dict_path)},
        "agent": {"name": "AI 工具", "profile": "agent",
                  "capabilities": ["redact"],
                  "capability_tokens": {"redact": "sha256:" + "a" * 64}},
        "demoapp": {"name": APP_DISPLAY_NAME, "scenario": "contract", "dictionary": str(dict_path)},
    }}, ensure_ascii=False), encoding="utf-8")
    registry = AppRegistry.load(cfg)
    app = create_app(registry=registry, store=MappingStore(tmp_path / "maps"),
                     session_ttl=3600, admin_token="test-token")
    client = TestClient(app, base_url="http://localhost")
    client.headers.update({"x-tuomin-admin-token": "test-token"})
    return client, app, registry, cfg, tmp_path / "maps" / "audit" / "admin.jsonl"


def _target(client, key):
    targets = client.get("/admin/rules/catalog").json()["targets"]
    return next(t for t in targets if t["key"] == key)


def _draft(target, base_version, actions, note=NOTE_TEXT):
    body = json.dumps({"format": "tuomin-rule-draft-v1", "target": target,
                       "base_version": base_version, "actions": actions, "note": note},
                      ensure_ascii=False, indent=2)
    return f"好的，下面是规则草案：\n\n```json\n{body}\n```\n"


def _audit_events(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _snapshot(directory):
    return {
        str(p.relative_to(directory)): p.read_bytes()
        for p in sorted(directory.rglob("*")) if p.is_file() and "audit" not in p.parts
    }


# --- catalog / targets ---------------------------------------------------------


def test_catalog_lists_targets_templates_and_current_rules(tmp_path):
    client, *_ = _setup(tmp_path)
    data = client.get("/admin/rules/catalog").json()
    labels = {item["label"] for item in data["catalog"]}
    assert {"ORG", "SUPPLIER", "AMOUNT", "CREDENTIAL", "PUBLIC_REGION"} <= labels
    template = data["templates"][0]
    assert template["key"] == "entity_link" and template["name"] == "只断开单位关联"
    assert "AMOUNT" in template["default_keep"] and "ORG" not in template["keep_options"]

    by_key = {t["key"]: t for t in data["targets"]}
    assert set(by_key) == {"files", "agent", DEMO_KEY}
    assert by_key["files"]["apps"] == ["workbench", "clipboard"]
    assert by_key["files"]["label"] == "文件工作台与剪贴板"
    assert by_key["agent"]["apps"] == ["agent"]
    assert by_key[DEMO_KEY]["label"] == f"应用：{APP_DISPLAY_NAME}"
    for target in data["targets"]:
        assert len(target["base_version"]) == 12
        int(target["base_version"], 16)
        assert set(target["current"]) == labels
    assert by_key["files"]["current"]["AMOUNT"] == "replace"
    # contract 场景对地址做泛化：界面要能标出“粗化”。
    assert "ADDRESS" in by_key[DEMO_KEY]["generalized"]


def test_targets_without_apps_are_omitted(tmp_path):
    cfg = tmp_path / "apps.json"
    cfg.write_text(json.dumps({"apps": {"only": {"profile": "kb"}}}), encoding="utf-8")
    app = create_app(registry=AppRegistry.load(cfg), store=MappingStore(tmp_path / "maps"),
                     session_ttl=3600, admin_token="t")
    client = TestClient(app, base_url="http://localhost", headers={"x-tuomin-admin-token": "t"})
    keys = [t["key"] for t in client.get("/admin/rules/catalog").json()["targets"]]
    assert keys == [app_target_key("only")]


def test_rules_routes_require_admin_token(tmp_path):
    client, *_ = _setup(tmp_path)
    assert client.get("/admin/rules/catalog", headers={"x-tuomin-admin-token": ""}).status_code == 401
    assert client.post("/admin/rules/apply", json={}, headers={"x-tuomin-admin-token": "x"}).status_code == 401


# --- prompt ------------------------------------------------------------------------


def test_prompt_has_no_dictionary_values_display_names_or_paths(tmp_path):
    client, _app, _registry, _cfg, audit_path = _setup(tmp_path)
    for key in ("files", DEMO_KEY):
        response = client.get("/admin/rules/prompt", params={"target": key})
        assert response.status_code == 200
        data = response.json()
        prompt = data["prompt"]
        for forbidden in (ORG_VALUE, PROJECT_VALUE, PROJECT_ALIAS, APP_DISPLAY_NAME,
                          str(tmp_path), "dict.json", "apps.json", "test-token"):
            assert forbidden not in prompt
        assert data["self_check"]["hits"] == 0
        assert data["base_version"] == _target(client, key)["base_version"]
        assert data["base_version"] in prompt
        assert key in prompt
    # 词典只给条数
    prompt = client.get("/admin/rules/prompt", params={"target": "files"}).json()["prompt"]
    assert "| ORG | 单位名称 |" in prompt
    events = [e for e in _audit_events(audit_path) if e["event"] == "admin_rules_prompt"]
    assert [e["target"] for e in events] == ["files", DEMO_KEY, "files"]
    assert all(e["hits"] == 0 for e in events)
    assert set(events[-1]) == {"timestamp", "event", "target", "hits"}


def test_prompt_unknown_target_is_404(tmp_path):
    client, *_ = _setup(tmp_path)
    assert client.get("/admin/rules/prompt", params={"target": "app:nope"}).status_code == 404
    assert client.get("/admin/rules/prompt").status_code == 400


# --- preview -------------------------------------------------------------------------


def test_preview_template_reports_relaxed_and_hash(tmp_path):
    client, *_ = _setup(tmp_path)
    base = _target(client, "files")["base_version"]
    response = client.post("/admin/rules/preview", json={"target": "files", "template": {"keep": ["AMOUNT"]}})
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "template" and data["base_version"] == base
    assert len(data["draft_hash"]) == 16
    assert data["relaxed"] == ["AMOUNT"]
    assert [a["app_id"] for a in data["apps"]] == ["workbench", "clipboard"]
    rows = {row["label"]: row for row in data["apps"][0]["diff"]["labels"]}
    assert rows["AMOUNT"]["before"] == "replace" and rows["AMOUNT"]["after"] == "keep"
    assert rows["SUPPLIER"]["after"] == "replace"
    # 同一输入，哈希稳定；换一种保留集合，哈希改变
    again = client.post("/admin/rules/preview", json={"target": "files", "template": {"keep": ["AMOUNT"]}}).json()
    other = client.post("/admin/rules/preview", json={"target": "files", "template": {}}).json()
    assert again["draft_hash"] == data["draft_hash"] != other["draft_hash"]
    assert {"AMOUNT", "DATE", "COURT"} <= set(other["relaxed"])


def test_preview_template_rejects_entity_keep(tmp_path):
    client, *_ = _setup(tmp_path)
    response = client.post("/admin/rules/preview", json={"target": "files", "template": {"keep": ["ORG"]}})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_template"


def test_preview_draft_returns_note_and_warnings(tmp_path):
    client, *_ = _setup(tmp_path)
    base = _target(client, "files")["base_version"]
    draft = _draft("files", base, {"AMOUNT": "keep", "DEPARTMENT_X": "keep", "ORG": "block"})
    data = client.post("/admin/rules/preview", json={"target": "files", "draft": draft}).json()
    assert data["source"] == "draft" and data["note"] == NOTE_TEXT
    assert "AMOUNT" in data["relaxed"] and "DEPARTMENT_X" in data["relaxed"]
    assert any(w["code"] == "custom_labels" for w in data["warnings"])
    rows = {row["label"]: row for row in data["apps"][0]["diff"]["labels"]}
    assert rows["DEPARTMENT_X"]["custom"] is True
    assert rows["ORG"]["after"] == "block"


def test_preview_rejects_bad_drafts_without_echo(tmp_path):
    client, *_ = _setup(tmp_path)
    base = _target(client, "files")["base_version"]
    cases = [
        (_draft("agent", base, {"AMOUNT": "keep"}), "target_mismatch"),
        (_draft("files", base, {"CREDENTIAL": "keep"}), "locked_label"),
        (_draft("files", base, {"AMOUNT": "redakt"}), "bad_verb"),
        (_draft("files", base, {"AMOUNT": "keep"}) * 2, "multiple_drafts"),
        ("请帮我改规则 " + ORG_VALUE, "no_draft"),
    ]
    for draft, code in cases:
        response = client.post("/admin/rules/preview", json={"target": "files", "draft": draft})
        assert response.status_code == 400, code
        assert response.json()["detail"]["code"] == code
        assert ORG_VALUE not in response.text and NOTE_TEXT not in response.text
    both = client.post("/admin/rules/preview", json={"target": "files", "draft": "x", "template": {}})
    assert both.status_code == 400 and both.json()["detail"]["code"] == "source_required"


def test_preview_flags_stale_draft_base(tmp_path):
    client, *_ = _setup(tmp_path)
    draft = _draft("files", "0" * 12, {"AMOUNT": "keep"})
    data = client.post("/admin/rules/preview", json={"target": "files", "draft": draft}).json()
    assert any(w["code"] == "stale_base" for w in data["warnings"])


# --- try ------------------------------------------------------------------------------


def test_try_runs_in_memory_without_writing_anything(tmp_path):
    client, _app, _registry, _cfg, audit_path = _setup(tmp_path)
    before = _snapshot(tmp_path)
    audit_before = audit_path.read_text(encoding="utf-8") if audit_path.exists() else ""
    response = client.post("/admin/rules/try", json={
        "target": "files", "template": {"keep": ["AMOUNT"]}, "text": TRY_TEXT,
    })
    assert response.status_code == 200
    data = response.json()
    assert ORG_VALUE not in data["current"]["redacted_text"]
    assert ORG_VALUE not in data["candidate"]["redacted_text"]
    assert "120 万元" not in data["current"]["redacted_text"]
    assert "120 万元" in data["candidate"]["redacted_text"]
    assert data["current"]["label_counts"].get("AMOUNT", 0) >= 1
    assert "AMOUNT" not in data["candidate"]["label_counts"]
    assert _snapshot(tmp_path) == before
    audit_after = audit_path.read_text(encoding="utf-8") if audit_path.exists() else ""
    assert audit_after == audit_before


def test_try_validates_text(tmp_path):
    client, *_ = _setup(tmp_path)
    empty = client.post("/admin/rules/try", json={"target": "files", "template": {}, "text": " "})
    assert empty.status_code == 400
    big = client.post("/admin/rules/try", json={"target": "files", "template": {}, "text": "甲" * 20001})
    assert big.status_code == 413


# --- apply ------------------------------------------------------------------------------


def _preview_template(client, keep=("AMOUNT",), target="files"):
    return client.post("/admin/rules/preview", json={"target": target, "template": {"keep": list(keep)}}).json()


def test_apply_rejects_stale_changed_unconfirmed_and_demo(tmp_path):
    client, app, registry, cfg, _audit = _setup(tmp_path)
    original = cfg.read_bytes()
    preview = _preview_template(client)
    body = {"target": "files", "template": {"keep": ["AMOUNT"]},
            "draft_hash": preview["draft_hash"], "base_version": preview["base_version"],
            "confirm_relaxed": preview["relaxed"]}

    stale = client.post("/admin/rules/apply", json={**body, "base_version": "0" * 12})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_base"

    changed = client.post("/admin/rules/apply", json={**body, "template": {"keep": ["AMOUNT", "DATE"]}})
    assert changed.status_code == 409 and changed.json()["detail"]["code"] == "draft_changed"

    unconfirmed = client.post("/admin/rules/apply", json={**body, "confirm_relaxed": []})
    assert unconfirmed.status_code == 400
    assert unconfirmed.json()["detail"]["code"] == "relax_not_confirmed"
    assert unconfirmed.json()["detail"]["missing"] == ["AMOUNT"]

    app.state.demo = True
    demo = client.post("/admin/rules/apply", json=body)
    assert demo.status_code == 403
    app.state.demo = False

    assert cfg.read_bytes() == original
    assert not (tmp_path / "rule-history.jsonl").exists()


def test_apply_rejects_stale_draft_base_even_with_fresh_body_base(tmp_path):
    client, *_ = _setup(tmp_path)
    draft = _draft("files", "0" * 12, {"AMOUNT": "keep"})
    preview = client.post("/admin/rules/preview", json={"target": "files", "draft": draft}).json()
    response = client.post("/admin/rules/apply", json={
        "target": "files", "draft": draft, "draft_hash": preview["draft_hash"],
        "base_version": preview["base_version"], "confirm_relaxed": preview["relaxed"],
    })
    # 草案自带的基线过期另给错误码：重新预览没用，要重新复制提示词。
    assert response.status_code == 409 and response.json()["detail"]["code"] == "draft_base_stale"


def test_apply_base_version_goes_stale_after_profile_change(tmp_path):
    client, *_ = _setup(tmp_path)
    preview = _preview_template(client)
    assert client.patch("/admin/apps/clipboard", json={"sensitivity": "ultra"}).status_code == 200
    response = client.post("/admin/rules/apply", json={
        "target": "files", "template": {"keep": ["AMOUNT"]}, "draft_hash": preview["draft_hash"],
        "base_version": preview["base_version"], "confirm_relaxed": preview["relaxed"],
    })
    assert response.status_code == 409 and response.json()["detail"]["code"] == "stale_base"


def test_apply_draft_writes_all_target_apps_history_and_audit(tmp_path):
    client, _app, registry, cfg, audit_path = _setup(tmp_path)
    base = _target(client, "files")["base_version"]
    draft = _draft("files", base, {"AMOUNT": "keep", "DATE": "keep"})
    preview = client.post("/admin/rules/preview", json={"target": "files", "draft": draft}).json()
    response = client.post("/admin/rules/apply", json={
        "target": "files", "draft": draft, "draft_hash": preview["draft_hash"],
        "base_version": preview["base_version"], "confirm_relaxed": preview["relaxed"],
    })
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "ok" and data["history_id"].startswith("rh_")
    assert data["base_version"] != base
    assert "新建会话后生效" in data["note"]

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["_comment"] == "synthetic"  # 顶层其他键保留
    for app_id in ("workbench", "clipboard"):
        entry = saved["apps"][app_id]
        assert "sensitivity" not in entry and "scenario" not in entry
        assert entry["profile"]["name"] == "rule_assistant"
        assert entry["dictionary"].endswith("dict.json")  # 其他键保留
        profile = registry.resolve_profile(app_id)
        assert profile.name == "rule_assistant"
        assert profile.labels is None and profile.min_risk == "low"
        assert profile.action["AMOUNT"] == "pass" and profile.action["SUPPLIER"] == "redact"
        assert profile.action["CREDENTIAL"] in {"redact", "block"}
    # 目标之外的应用不受影响
    assert saved["apps"]["demoapp"]["scenario"] == "contract"

    # 生效后试跑：金额明文、单位名仍替换
    tried = client.post("/admin/rules/try", json={"target": "files", "template": {"keep": ["AMOUNT"]},
                                                  "text": TRY_TEXT}).json()
    assert "120 万元" in tried["current"]["redacted_text"]
    assert ORG_VALUE not in tried["current"]["redacted_text"]

    history_path = tmp_path / "rule-history.jsonl"
    if os.name != "nt":  # Windows has no POSIX mode bits; the store uses per-user ACLs there.
        assert stat.S_IMODE(history_path.stat().st_mode) == 0o600
    record = json.loads(history_path.read_text(encoding="utf-8").splitlines()[-1])
    assert record["history_id"] == data["history_id"]
    assert record["before"]["workbench"] == {"profile": "file_workbench"}
    assert record["before"]["clipboard"] == {"sensitivity": "strict"}
    assert record["after"]["clipboard"]["profile"]["action"]["AMOUNT"] == "pass"
    assert record["relaxed"] == ["AMOUNT", "DATE"]
    history_text = history_path.read_text(encoding="utf-8")
    for forbidden in (ORG_VALUE, PROJECT_VALUE, NOTE_TEXT, str(tmp_path)):
        assert forbidden not in history_text

    events = [e for e in _audit_events(audit_path) if e["event"] == "admin_rules_apply"]
    assert len(events) == 1
    event = events[0]
    assert event["target"] == "files" and event["apps"] == ["workbench", "clipboard"]
    assert event["relaxed"] == ["AMOUNT", "DATE"] and event["history_id"] == data["history_id"]
    audit_text = audit_path.read_text(encoding="utf-8")
    for forbidden in (ORG_VALUE, PROJECT_VALUE, PROJECT_ALIAS, NOTE_TEXT, "tuomin-rule-draft-v1"):
        assert forbidden not in audit_text


def test_apply_without_relaxation_needs_no_confirmation(tmp_path):
    client, _app, registry, *_ = _setup(tmp_path)
    base = _target(client, "agent")["base_version"]
    draft = _draft("agent", base, {"ORG": "block"})
    preview = client.post("/admin/rules/preview", json={"target": "agent", "draft": draft}).json()
    assert preview["relaxed"] == []
    response = client.post("/admin/rules/apply", json={
        "target": "agent", "draft": draft, "draft_hash": preview["draft_hash"],
        "base_version": preview["base_version"],
    })
    assert response.status_code == 200
    entry = registry.get_app("agent")
    assert entry["capability_tokens"] == {"redact": "sha256:" + "a" * 64}
    assert registry.resolve_profile("agent").action["ORG"] == "block"


def test_apply_restores_config_when_history_write_fails(tmp_path, monkeypatch):
    client, _app, registry, cfg, _audit = _setup(tmp_path)
    from tuomin_gateway.service import admin_rules

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(admin_rules, "_append_history", broken)
    preview = _preview_template(client)
    response = client.post("/admin/rules/apply", json={
        "target": "files", "template": {"keep": ["AMOUNT"]}, "draft_hash": preview["draft_hash"],
        "base_version": preview["base_version"], "confirm_relaxed": preview["relaxed"],
    })
    assert response.status_code == 500
    assert registry.get_app("workbench")["profile"] == "file_workbench"
    assert json.loads(cfg.read_text(encoding="utf-8"))["apps"]["clipboard"] == registry.get_app("clipboard")


# --- history / rollback --------------------------------------------------------------------


def _apply_template(client, keep=("AMOUNT",)):
    preview = _preview_template(client, keep)
    response = client.post("/admin/rules/apply", json={
        "target": "files", "template": {"keep": list(keep)}, "draft_hash": preview["draft_hash"],
        "base_version": preview["base_version"], "confirm_relaxed": preview["relaxed"],
    })
    assert response.status_code == 200, response.text
    return response.json()["history_id"]


def test_history_and_rollback(tmp_path):
    client, app, registry, cfg, audit_path = _setup(tmp_path)
    first = _apply_template(client, ("AMOUNT",))
    second = _apply_template(client, ("AMOUNT", "DATE"))

    history = client.get("/admin/rules/history", params={"target": "files"}).json()
    assert [row["history_id"] for row in history] == [second, first]
    assert history[0]["source"] == "template" and history[0]["relaxed"] == ["DATE"]
    assert "before" not in history[0] and "after" not in history[0]
    assert client.get("/admin/rules/history", params={"target": "agent"}).json() == []
    assert len(client.get("/admin/rules/history", params={"limit": 1}).json()) == 1

    # 回滚第一次变更：恢复到变更前（file_workbench / strict），这是收紧，不需要确认
    dry = client.post("/admin/rules/rollback", json={"history_id": first, "dry_run": True})
    assert dry.status_code == 200
    dry_data = dry.json()
    assert dry_data["dry_run"] is True and dry_data["relaxed"] == []
    assert {"AMOUNT", "DATE"} <= set(dry_data["tightened"])
    assert any(w["code"] == "changed_since" for w in dry_data["warnings"])
    assert registry.get_app("workbench")["profile"]["name"] == "rule_assistant"  # dry_run 不写

    app.state.demo = True
    assert client.post("/admin/rules/rollback", json={"history_id": first, "dry_run": False}).status_code == 403
    app.state.demo = False

    done = client.post("/admin/rules/rollback", json={"history_id": first, "dry_run": False})
    assert done.status_code == 200, done.text
    rolled = done.json()
    assert rolled["status"] == "ok"
    assert registry.get_app("workbench")["profile"] == "file_workbench"
    clipboard = registry.get_app("clipboard")
    assert clipboard["sensitivity"] == "strict" and "profile" not in clipboard
    assert registry.resolve_profile("workbench").name == "file_workbench"

    latest = client.get("/admin/rules/history").json()[0]
    assert latest["history_id"] == rolled["new_history_id"]
    assert latest["source"] == "rollback" and latest["rolled_back_from"] == first

    # 再回滚“回滚”本身：恢复到 AMOUNT+DATE 保留，属于放宽，必须确认
    redo = client.post("/admin/rules/rollback", json={"history_id": latest["history_id"], "dry_run": False})
    assert redo.status_code == 400 and redo.json()["detail"]["code"] == "relax_not_confirmed"
    preview = client.post("/admin/rules/rollback", json={"history_id": latest["history_id"]}).json()
    assert preview["dry_run"] is True and {"AMOUNT", "DATE"} <= set(preview["relaxed"])
    ok = client.post("/admin/rules/rollback", json={
        "history_id": latest["history_id"], "dry_run": False, "confirm_relaxed": preview["relaxed"],
    })
    assert ok.status_code == 200
    assert registry.resolve_profile("clipboard").action["DATE"] == "pass"

    events = [e for e in _audit_events(audit_path) if e["event"] == "admin_rules_rollback"]
    assert len(events) == 2 and events[0]["rolled_back_from"] == first
    assert client.post("/admin/rules/rollback", json={"history_id": "rh_missing"}).status_code == 404


def test_rollback_refuses_to_restore_locked_labels_in_plaintext(tmp_path):
    client, _app, registry, _cfg, _audit = _setup(tmp_path)
    # action 里显式放行锁定标签：PATCH 直接 400。
    for action in ({"CREDENTIAL": "pass"}, {"SYSTEM_URL": "warn"}):
        bad = client.patch("/admin/apps/workbench", json={"profile": {"base": "strict", "action": action}})
        assert bad.status_code == 400, bad.text
    # labels 白名单不含锁定标签时它们也会放行；PUT/PATCH 为兼容旧配置仍接受，
    # 但规则助手的回滚不能把这种状态恢复回来。
    patched = client.patch("/admin/apps/workbench",
                           json={"profile": {"base": "strict", "labels": ["ORG", "AMOUNT"]}})
    assert patched.status_code == 200, patched.text
    assert _target(client, "files")["current"]["CREDENTIAL"] == "keep"
    history_id = _apply_template(client)
    assert registry.resolve_profile("workbench").action["CREDENTIAL"] in {"redact", "block"}
    for dry_run in (True, False):
        response = client.post("/admin/rules/rollback", json={
            "history_id": history_id, "dry_run": dry_run, "confirm_relaxed": ["CREDENTIAL", "SYSTEM_URL"],
        })
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "rollback_unavailable"
    assert registry.resolve_profile("workbench").action["CREDENTIAL"] in {"redact", "block"}


def test_app_target_key_hides_app_id_from_prompt(tmp_path):
    client, *_ = _setup(tmp_path)
    put = client.put("/admin/apps/lvzhou_project", json={"sensitivity": "strict"})
    assert put.status_code == 200, put.text
    key = app_target_key("lvzhou_project")
    target = _target(client, key)
    assert target["apps"] == ["lvzhou_project"]
    assert "lvzhou" not in key
    prompt = client.get("/admin/rules/prompt", params={"target": key}).json()["prompt"]
    assert "lvzhou" not in prompt and key in prompt
    # 旧式的 app:<id> 不再是合法目标。
    assert client.get("/admin/rules/prompt", params={"target": "app:lvzhou_project"}).status_code == 404


def test_preview_rejects_label_with_trailing_newline(tmp_path):
    client, *_ = _setup(tmp_path)
    base = _target(client, "files")["base_version"]
    draft = _draft("files", base, {"CREDENTIAL\n": "keep"})
    response = client.post("/admin/rules/preview", json={"target": "files", "draft": draft})
    assert response.status_code == 400 and response.json()["detail"]["code"] == "bad_label"


def test_template_does_not_lift_existing_block_and_draft_unblock_needs_confirm(tmp_path):
    client, _app, registry, _cfg, _audit = _setup(tmp_path)
    data = _preview_template(client, target=DEMO_KEY)
    rows = {row["label"]: row for row in data["apps"][0]["diff"]["labels"]}
    for label in ("LEGAL_STRATEGY", "NEGOTIATION_POSITION"):
        assert rows[label]["before"] == "block" and rows[label]["after"] == "block"
        assert label not in data["relaxed"]

    base = _target(client, DEMO_KEY)["base_version"]
    draft = _draft(DEMO_KEY, base, {"LEGAL_STRATEGY": "replace"})
    preview = client.post("/admin/rules/preview", json={"target": DEMO_KEY, "draft": draft}).json()
    assert "LEGAL_STRATEGY" in preview["relaxed"]
    body = {"target": DEMO_KEY, "draft": draft, "draft_hash": preview["draft_hash"],
            "base_version": preview["base_version"], "confirm_relaxed": []}
    response = client.post("/admin/rules/apply", json=body)
    assert response.status_code == 400 and response.json()["detail"]["code"] == "relax_not_confirmed"
    assert "LEGAL_STRATEGY" in response.json()["detail"]["missing"]
    body["confirm_relaxed"] = preview["relaxed"]
    assert client.post("/admin/rules/apply", json=body).status_code == 200
    assert registry.resolve_profile("demoapp").action["LEGAL_STRATEGY"] == "redact"


# --- PUT / PATCH ----------------------------------------------------------------------------


def test_put_rejects_typo_actions_and_unknown_presets(tmp_path):
    client, _app, _registry, cfg, _audit = _setup(tmp_path)
    original = cfg.read_bytes()
    bad = [
        {"profile": {"base": "strict", "action": {"AMOUNT": "redakt"}}},
        {"profile": "strickt"},
        {"profile": {"use_ner": "yes"}},
        {"sensitivity": "stricter"},
        {"scenario": "contracts"},
        {"allow_auto_refill": "true"},
        {"upstream_model": ""},
        {"proxy_upstreams": {"openai": "ftp://example.invalid"}},
        {"proxy_upstreams": {"other": "https://example.invalid"}},
        {"extra_dictionaries": "seed.json"},
        {"extra_dictionaries": ["../outside.json"]},
        {"_comment": 3},
    ]
    for entry in bad:
        response = client.put("/admin/apps/badapp", json=entry)
        assert response.status_code == 400, entry
    assert cfg.read_bytes() == original
    ok = client.put("/admin/apps/okapp", json={"profile": {"base": "strict", "action": {"AMOUNT": "warn"}}})
    assert ok.status_code == 200


def test_put_accepts_keys_present_in_real_configs(tmp_path, monkeypatch):
    client, _app, registry, *_ = _setup(tmp_path)
    monkeypatch.setenv("TUOMIN_DATA_DIR", str(tmp_path))
    seed = tmp_path / "seed.json"
    seed.write_text("[]", encoding="utf-8")
    entry = {
        "_comment": "说明",
        "profile": {"base": "strict", "name": "wb", "refill_strict": False},
        "proxy_upstreams": {"openai": "https://api.example.invalid/v1/chat/completions"},
        "allow_auto_refill": True,
        "upstream_model": "synthetic-model",
        "extra_dictionaries": [str(seed)],
    }
    response = client.put("/admin/apps/wb", json=entry)
    assert response.status_code == 200, response.text
    assert registry.auto_refill_allowed("wb") is True
    assert registry.pinned_upstream_model("wb") == "synthetic-model"
    # 数据目录之外、也没有被任何应用加载过的种子词典不允许
    outside = client.put("/admin/apps/wb2", json={"profile": "kb", "extra_dictionaries": ["/etc/hosts"]})
    assert outside.status_code == 400


def test_patch_merges_and_null_deletes(tmp_path):
    client, _app, registry, cfg, audit_path = _setup(tmp_path)
    response = client.patch("/admin/apps/agent", json={"name": "新名字", "sensitivity": "ultra", "profile": None})
    assert response.status_code == 200, response.text
    entry = registry.get_app("agent")
    assert entry["name"] == "新名字" and entry["sensitivity"] == "ultra" and "profile" not in entry
    # 没提交的键（含能力令牌哈希）原样保留，响应不回显哈希
    assert entry["capability_tokens"] == {"redact": "sha256:" + "a" * 64}
    assert "capability_tokens" not in response.json()["entry"]
    assert json.loads(cfg.read_text(encoding="utf-8"))["apps"]["agent"] == entry

    # 未改的词典路径不重新受数据目录约束
    assert client.patch("/admin/apps/workbench", json={"name": "工作台"}).status_code == 200

    bad = client.patch("/admin/apps/agent", json={"profile": {"action": {"ORG": "redakt"}}})
    assert bad.status_code == 400
    assert registry.get_app("agent") == entry
    assert client.patch("/admin/apps/nope", json={"name": "x"}).status_code == 404

    events = [e for e in _audit_events(audit_path) if e["event"] == "admin_app_patch"]
    assert events[0]["keys"] == ["name", "profile", "sensitivity"]
    assert "新名字" not in audit_path.read_text(encoding="utf-8")


def test_patch_changed_dictionary_is_confined(tmp_path, monkeypatch):
    client, *_ = _setup(tmp_path)
    monkeypatch.setenv("TUOMIN_DATA_DIR", str(tmp_path / "data-root"))
    assert client.patch("/admin/apps/workbench", json={"name": "x"}).status_code == 200
    outside = client.patch("/admin/apps/agent", json={"dictionary": str(tmp_path / "elsewhere.json")})
    assert outside.status_code == 400


# --- save_config ----------------------------------------------------------------------------


def test_save_config_is_atomic_with_rotating_private_backups(tmp_path, monkeypatch):
    cfg = tmp_path / "apps.json"
    cfg.write_text(json.dumps({"keep": 1, "apps": {}}), encoding="utf-8")
    registry = AppRegistry.load(cfg)
    assert registry.config_path == cfg
    for index in range(13):
        registry.upsert_app(f"app{index}", {"profile": "kb"})
    backups = sorted(p for p in tmp_path.iterdir() if p.name.startswith("apps.json.bak-"))
    assert len(backups) == 10
    for path in [*backups, cfg]:
        if os.name != "nt":  # no POSIX mode bits on Windows
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["keep"] == 1 and len(saved["apps"]) == 13
    # 最新一份备份是最后一次写入之前的内容
    assert len(json.loads(backups[-1].read_text(encoding="utf-8"))["apps"]) == 12

    # 写入中途失败：原文件不变、内存回滚、不留临时文件
    before = cfg.read_bytes()

    def failing_replace(*_args, **_kwargs):
        raise OSError("simulated")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError):
        registry.update_apps({"app0": {"profile": "strict"}, "fresh": {"profile": "kb"}})
    assert cfg.read_bytes() == before
    assert registry.get_app("app0") == {"profile": "kb"}
    assert registry.get_app("fresh") is None
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_update_apps_saves_once(tmp_path, monkeypatch):
    cfg = tmp_path / "apps.json"
    cfg.write_text(json.dumps({"apps": {}}), encoding="utf-8")
    registry = AppRegistry.load(cfg)
    calls = []
    original = registry.save_config
    monkeypatch.setattr(registry, "save_config", lambda: (calls.append(1), original())[1])
    registry.update_apps({"a": {"profile": "kb"}, "b": {"profile": "strict"}})
    assert calls == [1]
    assert set(json.loads(cfg.read_text(encoding="utf-8"))["apps"]) == {"a", "b"}


def test_concurrent_put_and_apply_keep_config_consistent(tmp_path):
    client, _app, registry, cfg, _audit = _setup(tmp_path)
    errors = []

    def put_loop():
        for index in range(15):
            r = client.put(f"/admin/apps/extra{index}", json={"profile": "kb"})
            if r.status_code != 200:
                errors.append(r.status_code)

    def apply_loop():
        for keep in (("AMOUNT",), ("AMOUNT", "DATE"), ("DATE",)):
            preview = _preview_template(client, keep)
            r = client.post("/admin/rules/apply", json={
                "target": "files", "template": {"keep": list(keep)},
                "draft_hash": preview["draft_hash"], "base_version": preview["base_version"],
                "confirm_relaxed": preview["relaxed"],
            })
            if r.status_code not in {200, 409}:
                errors.append(r.status_code)

    threads = [threading.Thread(target=put_loop), threading.Thread(target=apply_loop)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    on_disk = json.loads(cfg.read_text(encoding="utf-8"))["apps"]
    assert on_disk == {app_id: registry.get_app(app_id) for app_id in registry.known_apps()}


def test_lite_build_rule_change_keeps_the_workbench_without_ner(tmp_path):
    # The Lite build ships no NER model; its workbench and clipboard use the
    # rules-only preset. A rule change must not switch NER on, or every file
    # job would be blocked as "detector not ready".
    _client, _app, _registry, cfg, _audit = _setup(tmp_path)
    data = json.loads(cfg.read_text(encoding="utf-8"))
    for app_id in ("workbench", "clipboard"):
        data["apps"][app_id].pop("sensitivity", None)
        data["apps"][app_id]["profile"] = "file_workbench_rules"
    cfg.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    registry = AppRegistry.load(cfg)
    app = create_app(registry=registry, store=MappingStore(tmp_path / "maps-lite"),
                     session_ttl=3600, admin_token="test-token")
    app.state.public_lite = True
    client = TestClient(app, base_url="http://localhost")
    client.headers.update({"x-tuomin-admin-token": "test-token"})
    assert client.get("/api/v1/runtime-mode").json()["rules_workbench"] is True

    preview = _preview_template(client)
    response = client.post("/admin/rules/apply", json={
        "target": "files", "template": {"keep": ["AMOUNT"]}, "draft_hash": preview["draft_hash"],
        "base_version": preview["base_version"], "confirm_relaxed": preview["relaxed"],
    })
    assert response.status_code == 200, response.text
    for app_id in ("workbench", "clipboard"):
        assert registry.resolve_profile(app_id).use_ner is False
    assert client.get("/api/v1/runtime-mode").json()["rules_workbench"] is True
