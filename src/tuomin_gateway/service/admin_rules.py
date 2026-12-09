"""规则助手一期的管理端路由（挂在 ``/admin/rules/*``）。

普通员工在「应用与档位 → 规则助手」里套用“只断开单位关联”模板，或把规则说明
复制给本机 AI 工具、再把 AI 写的草案贴回来；这里负责预览差异、本机试跑、确认
生效、记录历史与回滚。

安全约束：

- 只经管理端（admin token + Host 白名单，由 ``app.py`` 的中间件把关）；
- AI 产出的草案一律当不可信输入（``rule_dimensions.parse_draft``）；
- 编译出的档位 fail-closed（``rule_dimensions.compile_profile_spec``）；
- 放宽项必须逐项确认，规则在预览后变化（base_version / draft_hash）一律拒绝；
- 审计只记 app_id、目标、放宽/收紧的标签名、计数与哈希，不记草案原文、
  AI 说明、试跑文本、词典值；
- 演示模式下所有规则写入返回 403；
- 试跑只在内存里跑，不落盘、不创建映射、不进调用台账。
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import Body, FastAPI, HTTPException

from tuomin_gateway import rule_dimensions as rd
from tuomin_gateway.detectors.dictionary import DictionaryDetector
from tuomin_gateway.detectors.rules import PublicContextRuleDetector, RuleDetector
from tuomin_gateway.detectors.table_context import TableHeaderRuleDetector, markdown_table_cells
from tuomin_gateway.placeholders import reserved_placeholder_conflict
from tuomin_gateway.profiles import Profile
from tuomin_gateway.redactor import redact_text
from tuomin_gateway.service.registry import (
    POLICY_KEYS,
    AppRegistry,
    RegistryConfigurationError,
    _profile_from_spec,
    profile_for_entry,
)
from tuomin_gateway.service.v1 import _profile_version
from tuomin_gateway.session import RequiredDetectorUnavailable, build_detectors, run_detection

FILES_TARGET = "files"
AGENT_TARGET = "agent"
APP_TARGET_PREFIX = "app:"
FILES_APPS = ("workbench", "clipboard")
AGENT_APPS = ("agent",)
FILES_LABEL = "文件工作台与剪贴板"
AGENT_LABEL = "AI 工具（MCP 智能体）"
# 提示词里只放通用名，不放应用显示名。
_PROMPT_LABELS = {FILES_TARGET: FILES_LABEL, AGENT_TARGET: "AI 工具"}
_PROMPT_OTHER_LABEL = "其他应用"

TEMPLATE_KEY = "entity_link"
TEMPLATE_NAME = "只断开单位关联"
HISTORY_FILE = "rule-history.jsonl"
MAX_TRY_CHARS = 20000
HISTORY_LIMIT_MAX = 100
APPLY_NOTE = "已打开的代理会话仍用旧规则，新建会话后生效"


def _fail(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


# --- targets ------------------------------------------------------------------


def targets(registry: AppRegistry) -> list[dict[str, Any]]:
    """规则助手可调整的目标；没有已注册应用的目标不返回。

    ``label`` 只给界面用（可能含应用显示名）；``prompt_label`` 是提示词里用的通用名。
    """
    known = registry.known_apps()
    out: list[dict[str, Any]] = []
    files_apps = [app_id for app_id in FILES_APPS if app_id in known]
    if files_apps:
        out.append({"key": FILES_TARGET, "label": FILES_LABEL,
                    "prompt_label": _PROMPT_LABELS[FILES_TARGET], "apps": files_apps})
    agent_apps = [app_id for app_id in AGENT_APPS if app_id in known]
    if agent_apps:
        out.append({"key": AGENT_TARGET, "label": AGENT_LABEL,
                    "prompt_label": _PROMPT_LABELS[AGENT_TARGET], "apps": agent_apps})
    grouped = set(FILES_APPS) | set(AGENT_APPS)
    for app_id in known:
        if app_id in grouped:
            continue
        key = app_target_key(app_id)
        name = (registry.get_app(app_id) or {}).get("name")
        display = name.strip() if isinstance(name, str) and name.strip() else app_id
        out.append({"key": key, "label": f"应用：{display}",
                    "prompt_label": _PROMPT_OTHER_LABEL, "apps": [app_id]})
    return out


def app_target_key(app_id: str) -> str:
    """单个应用的目标 key：``app:`` + sha256(app_id) 前 12 位。

    提示词要贴给云端 AI，而 app_id 由用户自由命名，常带项目或客户缩写；
    key 不透明，提示词与草案里就不会出现 app_id。
    """
    digest = hashlib.sha256(app_id.encode("utf-8")).hexdigest()[:12]
    return f"{APP_TARGET_PREFIX}{digest}"


def _find_target(registry: AppRegistry, key: object) -> dict[str, Any]:
    if not isinstance(key, str) or not key:
        raise _fail(400, "target_required", "请选择要调整的目标")
    for target in targets(registry):
        if target["key"] == key:
            return target
    raise _fail(404, "unknown_target", "目标不存在或没有已注册的应用")


def _profiles(registry: AppRegistry, apps: list[str]) -> dict[str, Profile]:
    try:
        return {app_id: profile_for_entry(registry.get_app(app_id)) for app_id in apps}
    except RegistryConfigurationError as exc:
        raise _fail(503, exc.code, "目标里有应用的规则配置无效，请先修复后再用规则助手") from exc


def base_version(profiles: dict[str, Profile]) -> str:
    """目标内各应用当前档位 ``profile_version``（同 /api/v1 回执）拼接后 sha256 前 12 位。"""
    joined = "\n".join(f"{app_id}={_profile_version(profile)}"
                       for app_id, profile in profiles.items())
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]


def draft_hash(target: str, source: str, actions: dict[str, str]) -> str:
    canonical = json.dumps(
        {"target": target, "source": source, "actions": dict(sorted(actions.items()))},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _policy_keys(entry: dict[str, Any] | None) -> dict[str, Any]:
    entry = entry or {}
    return {key: entry[key] for key in POLICY_KEYS if key in entry}


def _with_policy(entry: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    out = {key: value for key, value in entry.items() if key not in POLICY_KEYS}
    out.update(policy)
    return out


# --- 草案 / 模板 --------------------------------------------------------------


def _rule_source(body: dict[str, Any], target_key: str) -> dict[str, Any]:
    """从请求体取出 draft 或 template（二选一），返回 source、actions、note。"""
    has_draft = body.get("draft") is not None
    has_template = body.get("template") is not None
    if has_draft == has_template:
        raise _fail(400, "source_required", "请提供 AI 草案或模板，二者选一")
    if has_draft:
        try:
            draft = rd.parse_draft(body["draft"])
        except rd.RuleDraftError as exc:
            raise _fail(400, exc.code, exc.message) from None
        if draft.target != target_key:
            raise _fail(400, "target_mismatch", "草案的 target 与当前选择的目标不一致，请重新复制提示词")
        return {"source": "draft", "actions": dict(draft.actions), "note": draft.note,
                "draft_base_version": draft.base_version, "template_keep": None}
    template = body["template"]
    if not isinstance(template, dict) or set(template) - {"keep"}:
        raise _fail(400, "invalid_template", "template 只接受 keep 字段")
    keep = template.get("keep")
    try:
        actions = rd.template_actions(keep)
    except ValueError as exc:
        raise _fail(400, "invalid_template", str(exc)) from None
    return {"source": "template", "actions": actions, "note": "", "draft_base_version": None,
            "template_keep": None if keep is None else list(keep)}


def _plan(profiles: dict[str, Profile], source: dict[str, Any], *, ner_available: bool = True) -> dict[str, Any]:
    apps: list[dict[str, Any]] = []
    specs: dict[str, dict[str, Any]] = {}
    relaxed: list[str] = []
    tightened: list[str] = []
    for app_id, current in profiles.items():
        actions = source["actions"]
        if source["source"] == "template":
            # 模板按各应用当前规则展开：当前是禁止外发的标签保持禁止外发。
            actions = rd.template_actions(source["template_keep"], current=current)
        try:
            spec = rd.compile_profile_spec(current, actions, ner_available=ner_available)
            candidate = _profile_from_spec(spec)
        except (KeyError, TypeError, ValueError) as exc:
            raise _fail(400, "compile_failed", f"规则无法生效：{exc}") from None
        if rd.locked_labels_exposed(candidate):  # 兜底：编译本应已把锁定类收紧
            raise _fail(400, "compile_failed", "规则无法生效：锁定类只能替换或禁止外发")
        diff = rd.diff_profiles(current, candidate)
        specs[app_id] = spec
        apps.append({"app_id": app_id, "diff": diff, "candidate": candidate})
        for item in diff["relaxed"]:
            if item not in relaxed:
                relaxed.append(item)
        for item in diff["tightened"]:
            if item not in tightened:
                tightened.append(item)
    return {"apps": apps, "specs": specs, "relaxed": relaxed, "tightened": tightened}


def _diff_between(profiles: dict[str, Profile], restored: dict[str, Profile]) -> dict[str, Any]:
    apps: list[dict[str, Any]] = []
    relaxed: list[str] = []
    tightened: list[str] = []
    for app_id, current in profiles.items():
        diff = rd.diff_profiles(current, restored[app_id])
        apps.append({"app_id": app_id, "diff": diff})
        relaxed += [item for item in diff["relaxed"] if item not in relaxed]
        tightened += [item for item in diff["tightened"] if item not in tightened]
    return {"apps": apps, "relaxed": relaxed, "tightened": tightened}


def _require_confirmed(relaxed: list[str], confirm: object) -> None:
    if confirm is None:
        confirm = []
    if not isinstance(confirm, list) or any(not isinstance(item, str) for item in confirm):
        raise _fail(400, "invalid_confirm", "confirm_relaxed 必须是放宽项列表")
    missing = [item for item in relaxed if item not in set(confirm)]
    if missing:
        raise _fail(400, "relax_not_confirmed", "有放宽项没有逐项确认", missing=missing)


# --- 历史 ---------------------------------------------------------------------


def _history_path(registry: AppRegistry) -> Path:
    config_path = registry.config_path
    if config_path is None:
        raise _fail(503, "config_unavailable", "没有配置文件，无法保存规则")
    return config_path.parent / HISTORY_FILE


def _read_history(registry: AppRegistry) -> list[dict[str, Any]]:
    config_path = registry.config_path
    if config_path is None:
        return []
    path = config_path.parent / HISTORY_FILE
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # 容忍写到一半的尾行
        if isinstance(record, dict) and isinstance(record.get("history_id"), str):
            records.append(record)
    return records


def _append_history(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(fd, (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _new_history_id() -> str:
    return f"rh_{uuid.uuid4().hex[:12]}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _commit(
    registry: AppRegistry,
    *,
    changes: dict[str, dict[str, Any]],
    previous: dict[str, dict[str, Any]],
    record: dict[str, Any],
) -> None:
    """一次写入全部应用，再追加历史；历史写不进去就把配置恢复原样（fail-closed：
    不留下没有历史、无法回滚的规则变更）。调用方须持有 ``registry.config_lock``。"""
    history_path = _history_path(registry)
    try:
        registry.update_apps(changes)
    except (OSError, RuntimeError) as exc:
        raise _fail(500, "config_write_failed", "规则保存失败，配置未改变") from exc
    try:
        _append_history(history_path, record)
    except OSError as exc:
        try:
            registry.update_apps(previous)
        except (OSError, RuntimeError):
            pass
        raise _fail(500, "history_write_failed", "变更记录写入失败，规则未生效") from exc


# --- 试跑 ---------------------------------------------------------------------


def _try_run(text: str, profile: Profile, entries: list[dict] | None, version: str | None) -> dict[str, Any]:
    detectors = build_detectors(entries, dictionary_version=version)
    table_cells = markdown_table_cells(text)
    if table_cells:
        detectors.append(TableHeaderRuleDetector(table_cells))
    run = run_detection(text, detectors, profile)
    result = redact_text(text, run.kept)  # 只在内存里：映射随响应结束丢弃
    counts = Counter(span.label for span in run.kept)
    return {
        "redacted_text": result.redacted_text,
        "label_counts": dict(sorted(counts.items())),
        "blocked_labels": sorted(set(run.blocked_labels)),
    }


# --- 路由 ---------------------------------------------------------------------


def register_rule_admin(
    app: FastAPI,
    registry: AppRegistry,
    audit: Callable[..., None],
) -> None:
    def _no_demo() -> None:
        if getattr(app.state, "demo", False):
            raise _fail(403, "demo_read_only", "演示模式下不能修改规则")

    def _body(payload: object) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise _fail(400, "invalid_body", "请求体必须是对象")
        return payload

    def _dictionary_state(app_id: str):
        try:
            return registry.resolve_dictionary_state(app_id)
        except RegistryConfigurationError as exc:
            raise _fail(503, exc.code, "目标应用的词典不可用") from exc

    @app.get("/admin/rules/catalog")
    def rules_catalog() -> dict:
        target_rows: list[dict[str, Any]] = []
        for target in targets(registry):
            row = {key: target[key] for key in ("key", "label", "apps")}
            try:
                profiles = _profiles(registry, target["apps"])
            except HTTPException as exc:
                row["error"] = exc.detail["code"]
                target_rows.append(row)
                continue
            first = profiles[target["apps"][0]]
            details = rd.current_action_details(first)
            row["base_version"] = base_version(profiles)
            row["current"] = {label: item["verb"] for label, item in details.items()}
            row["generalized"] = [label for label, item in details.items() if item.get("generalized")]
            verbs = [rd.current_actions(profile) for profile in profiles.values()]
            row["mixed"] = [label for label in rd.CATALOG_LABELS
                            if len({v[label] for v in verbs}) > 1]
            target_rows.append(row)
        return {
            "catalog": rd.catalog(),
            "dimensions": [dict(item) for item in rd.DIMENSIONS],
            "templates": [{
                "key": TEMPLATE_KEY,
                "name": TEMPLATE_NAME,
                "keep_options": list(rd.TEMPLATE_KEEP_OPTIONS),
                "default_keep": [label for label in rd.TEMPLATE_KEEP_OPTIONS
                                 if label in rd.TEMPLATE_DEFAULT_KEEP],
            }],
            "targets": target_rows,
        }

    @app.get("/admin/rules/prompt")
    def rules_prompt(target: str = "") -> dict:
        found = _find_target(registry, target)
        profiles = _profiles(registry, found["apps"])
        version = base_version(profiles)
        # 词典只取条数；同一份词典（工作台与剪贴板常共用）只算一次。
        counts: Counter[str] = Counter()
        detectors: list[Any] = [RuleDetector(), PublicContextRuleDetector()]
        seen: set[str] = set()
        for app_id in found["apps"]:
            state = _dictionary_state(app_id)
            if not state.configured or state.entries is None or state.version in seen:
                continue
            seen.add(state.version or "")
            for entry in state.entries:
                label = entry.get("label") if isinstance(entry, dict) else None
                if isinstance(label, str) and rd.LABEL_PATTERN.fullmatch(label):
                    counts[label] += 1
            detectors.append(DictionaryDetector.from_entries(state.entries))
        prompt = rd.build_prompt(
            found["key"], found["prompt_label"], profiles[found["apps"][0]],
            dict(counts), version,
        )
        checked, hits = rd.prompt_self_check(prompt, detectors)
        audit("admin_rules_prompt", target=found["key"], hits=hits)
        return {"prompt": checked, "base_version": version, "self_check": {"hits": hits}}

    def _preview(found: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
        profiles = _profiles(registry, found["apps"])
        version = base_version(profiles)
        plan = _plan(profiles, source, ner_available=not getattr(app.state, "public_lite", False))
        warnings: list[dict[str, str]] = []
        if source["draft_base_version"] is not None and source["draft_base_version"] != version:
            warnings.append({"code": "stale_base",
                             "message": "AI 拿到的是旧规则，规则在复制提示词后已变化；请重新复制提示词再让 AI 生成"})
        custom = sorted(label for label in source["actions"] if label not in rd.CATALOG_LABELS)
        if custom:
            warnings.append({"code": "custom_labels",
                             "message": f"草案里有目录外的自定义标签：{'、'.join(custom)}"})
        if len(found["apps"]) > 1:
            mixed = [label for label in rd.CATALOG_LABELS
                     if len({rd.label_verb(p, label) for p in profiles.values()}) > 1]
            if mixed:
                warnings.append({"code": "apps_differ",
                                 "message": "目标内几个应用的现有规则不完全一致，请逐个查看差异"})
        return {
            "profiles": profiles,
            "plan": plan,
            "response": {
                "target": found["key"],
                "draft_hash": draft_hash(found["key"], source["source"], source["actions"]),
                "base_version": version,
                "source": source["source"],
                "apps": [{"app_id": item["app_id"], "diff": item["diff"]} for item in plan["apps"]],
                "relaxed": plan["relaxed"],
                "tightened": plan["tightened"],
                "warnings": warnings,
                "note": source["note"],
            },
        }

    @app.post("/admin/rules/preview")
    def rules_preview(payload: dict = Body(default={})) -> dict:
        body = _body(payload)
        found = _find_target(registry, body.get("target"))
        source = _rule_source(body, found["key"])
        return _preview(found, source)["response"]

    @app.post("/admin/rules/try")
    def rules_try(payload: dict = Body(default={})) -> dict:
        body = _body(payload)
        found = _find_target(registry, body.get("target"))
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise _fail(400, "text_required", "请输入要试跑的文字")
        if len(text) > MAX_TRY_CHARS:
            raise _fail(413, "text_too_large", f"试跑文字不能超过 {MAX_TRY_CHARS} 字")
        if reserved_placeholder_conflict(text):
            raise _fail(409, "reserved_placeholder_conflict", "文字里含有占位符格式的内容，无法试跑")
        source = _rule_source(body, found["key"])
        preview = _preview(found, source)
        first = found["apps"][0]
        state = _dictionary_state(first)
        candidate = next(item["candidate"] for item in preview["plan"]["apps"]
                         if item["app_id"] == first)
        try:
            current_run = _try_run(text, preview["profiles"][first], state.entries, state.version)
            candidate_run = _try_run(text, candidate, state.entries, state.version)
        except RequiredDetectorUnavailable as exc:
            raise _fail(503, "required_detector_unavailable", "必需的识别组件不可用，无法试跑",
                        detectors=exc.readiness.to_safe_dict()) from None
        except ValueError:
            raise _fail(400, "invalid_text", "文字格式无法识别（例如私钥块不完整）") from None
        # 试跑文字与结果不进审计、不落盘、不建映射。
        return {"app_id": first, "current": current_run, "candidate": candidate_run}

    @app.post("/admin/rules/apply")
    def rules_apply(payload: dict = Body(default={})) -> dict:
        _no_demo()
        body = _body(payload)
        with registry.config_lock:
            found = _find_target(registry, body.get("target"))
            source = _rule_source(body, found["key"])
            preview = _preview(found, source)
            response = preview["response"]
            current_version = response["base_version"]
            if (source["draft_base_version"] is not None
                    and source["draft_base_version"] != current_version):
                # 草案自带的基线过期：重新预览没用，要让 AI 按新规则重写。
                raise _fail(409, "draft_base_stale",
                            "草案基于旧规则，请重新点「复制提示词」让 AI 按现在的规则重写")
            if body.get("base_version") != current_version:
                raise _fail(409, "stale_base", "规则在预览后已变化，请重新预览")
            if body.get("draft_hash") != response["draft_hash"]:
                raise _fail(409, "draft_changed", "草案或模板选择在预览后有改动，请重新预览")
            relaxed = response["relaxed"]
            _require_confirmed(relaxed, body.get("confirm_relaxed"))
            _history_path(registry)  # 没有配置文件时在写入前就拒绝

            changes: dict[str, dict[str, Any]] = {}
            previous: dict[str, dict[str, Any]] = {}
            before: dict[str, dict[str, Any]] = {}
            after: dict[str, dict[str, Any]] = {}
            for app_id in found["apps"]:
                entry = registry.get_app(app_id) or {}
                previous[app_id] = entry
                before[app_id] = _policy_keys(entry)
                spec = preview["plan"]["specs"][app_id]
                after[app_id] = {"profile": spec}
                changes[app_id] = _with_policy(entry, {"profile": spec})
            history_id = _new_history_id()
            record = {
                "history_id": history_id,
                "ts": _now(),
                "target": found["key"],
                "apps": list(found["apps"]),
                "source": source["source"],
                "before": before,
                "after": after,
                "relaxed": relaxed,
                "tightened": response["tightened"],
            }
            _commit(registry, changes=changes, previous=previous, record=record)
            new_version = base_version(_profiles(registry, found["apps"]))
        audit(
            "admin_rules_apply",
            target=found["key"],
            apps=list(found["apps"]),
            source=source["source"],
            relaxed=relaxed,
            tightened=response["tightened"],
            changed=sum(item["diff"]["changed_count"] for item in response["apps"]),
            draft_hash=response["draft_hash"],
            history_id=history_id,
        )
        return {"status": "ok", "history_id": history_id, "base_version": new_version,
                "note": APPLY_NOTE}

    @app.get("/admin/rules/history")
    def rules_history(target: str = "", limit: int = 20) -> list:
        limit = max(1, min(limit, HISTORY_LIMIT_MAX))
        rows: list[dict[str, Any]] = []
        for record in reversed(_read_history(registry)):
            if target and record.get("target") != target:
                continue
            row = {key: record.get(key) for key in
                   ("history_id", "ts", "target", "apps", "source", "relaxed", "tightened")}
            if record.get("rolled_back_from"):
                row["rolled_back_from"] = record["rolled_back_from"]
            rows.append(row)
            if len(rows) >= limit:
                break
        return rows

    @app.post("/admin/rules/rollback")
    def rules_rollback(payload: dict = Body(default={})) -> dict:
        body = _body(payload)
        dry_run = body.get("dry_run", True) is not False
        if not dry_run:
            _no_demo()
        history_id = body.get("history_id")
        if not isinstance(history_id, str) or not history_id:
            raise _fail(400, "history_id_required", "请指定要回滚的变更")
        with registry.config_lock:
            record = next((r for r in _read_history(registry) if r.get("history_id") == history_id), None)
            if record is None:
                raise _fail(404, "unknown_history", "变更记录不存在")
            apps = record.get("apps")
            before = record.get("before")
            if not isinstance(apps, list) or not isinstance(before, dict) or not apps:
                raise _fail(409, "rollback_unavailable", "这条变更记录不完整，无法回滚")
            missing = [app_id for app_id in apps if registry.get_app(app_id) is None]
            if missing:
                raise _fail(409, "rollback_unavailable", "变更涉及的应用已被删除，无法回滚",
                            apps=missing)
            profiles = _profiles(registry, apps)
            restored_entries: dict[str, dict[str, Any]] = {}
            restored_profiles: dict[str, Profile] = {}
            for app_id in apps:
                policy = before.get(app_id)
                if not isinstance(policy, dict) or set(policy) - set(POLICY_KEYS):
                    raise _fail(409, "rollback_unavailable", "这条变更记录不完整，无法回滚")
                entry = _with_policy(registry.get_app(app_id) or {}, policy)
                try:
                    restored_profiles[app_id] = profile_for_entry(entry)
                except RegistryConfigurationError:
                    raise _fail(409, "rollback_unavailable", "变更前的规则已无法使用，不能回滚") from None
                # 锁定类（密钥、内部系统地址）只能替换或禁止外发：回滚不能把它们恢复成明文。
                if rd.locked_labels_exposed(restored_profiles[app_id]):
                    raise _fail(409, "rollback_unavailable",
                                "变更前的规则让锁定类（密钥与口令、内部系统地址）保留明文，不能回滚")
                restored_entries[app_id] = entry
            diff = _diff_between(profiles, restored_profiles)
            warnings: list[dict[str, str]] = []
            after = record.get("after") if isinstance(record.get("after"), dict) else {}
            if any(_policy_keys(registry.get_app(app_id)) != after.get(app_id) for app_id in apps):
                warnings.append({"code": "changed_since",
                                 "message": "这次变更之后规则又被改过，回滚会一并撤销之后的改动"})
            result = {
                "history_id": history_id,
                "target": record.get("target"),
                "dry_run": dry_run,
                "apps": diff["apps"],
                "relaxed": diff["relaxed"],
                "tightened": diff["tightened"],
                "warnings": warnings,
            }
            if dry_run:
                return result
            _require_confirmed(diff["relaxed"], body.get("confirm_relaxed"))
            _history_path(registry)
            previous = {app_id: registry.get_app(app_id) or {} for app_id in apps}
            new_id = _new_history_id()
            new_record = {
                "history_id": new_id,
                "ts": _now(),
                "target": record.get("target"),
                "apps": list(apps),
                "source": "rollback",
                "before": {app_id: _policy_keys(previous[app_id]) for app_id in apps},
                "after": {app_id: _policy_keys(restored_entries[app_id]) for app_id in apps},
                "relaxed": diff["relaxed"],
                "tightened": diff["tightened"],
                "rolled_back_from": history_id,
            }
            _commit(registry, changes=restored_entries, previous=previous, record=new_record)
        audit(
            "admin_rules_rollback",
            target=record.get("target"),
            apps=list(apps),
            relaxed=diff["relaxed"],
            tightened=diff["tightened"],
            history_id=new_id,
            rolled_back_from=history_id,
        )
        result.update({"status": "ok", "new_history_id": new_id, "note": APPLY_NOTE})
        return result
