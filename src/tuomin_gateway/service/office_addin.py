"""Word / WPS add-in endpoints: static task pane, trusted in-place redaction.

Trust model
-----------
The add-in page is a *trusted local surface*, like the clipboard shortcut: it
runs inside the user's own Word/WPS and already holds the document text. It may
therefore receive original values back (to write placeholders into the document
and to restore them) — something the capability API never does.

Every ``/office-addin/api/*`` call must carry the pairing token in the custom
header ``x-tuomin-addin-token`` and arrive with a loopback ``Host``. A custom
header cannot be sent cross-origin without a CORS preflight we never approve,
so other web pages cannot drive these routes (CSRF / DNS-rebinding), and the
token itself only exists in the user's own Office add-in registration.

Static files under ``/office-addin/t/<token>/`` are public code and are served
without checking the token; a page opened with a stale token loads but every
API call answers 401, which the pane turns into "请重新安装插件".
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
import json
import os
from pathlib import Path
import time
from typing import Any

from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from tuomin_gateway import __version__
from tuomin_gateway.audit import AUDIT_STREAM_REFILL, AuditLog
from tuomin_gateway.fusion import SOURCE_PRIORITY
from tuomin_gateway.detectors.aliases import AliasDetector, declared_aliases, prefix_aliases
from tuomin_gateway.namespace_vault import NamespaceMismatch, NamespaceVault
from tuomin_gateway.office_addin import (
    ADDIN_APP_ID,
    DOC_PROPERTY,
    AddinInstallError,
    AddinInstaller,
    AddinToken,
    addin_url,
    build_replace_ops,
    placeholder_segments,
    render_word_manifest,
)
from tuomin_gateway.placeholders import PLACEHOLDER_RE
from tuomin_gateway.policy import POLICY_SCHEMA_VERSION
from tuomin_gateway.rule_dimensions import LABEL_CATALOG
from tuomin_gateway.service.limits import text_over_limit
from tuomin_gateway.service.registry import AppRegistry, RegistryConfigurationError
from tuomin_gateway.session import SessionRedactor, build_detectors
from tuomin_gateway.store import MappingStore

_STATIC_DIR = Path(__file__).parent / "office_addin_static"
_DEFAULT_APP = "workbench"
_AUDIT_STREAM = "workbench"
_MAX_EXCLUSIONS = 2000
_MAX_VALUE_CHARS = 2000
_MAX_PLACEHOLDERS = 20000
_LABEL_NAMES = {item["label"]: item["name"] for item in LABEL_CATALOG}
_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}


def _error(code: str, message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"status": "error", "version": __version__, "error": {"code": code, "message": message}},
        status_code=status,
    )


def _label_name(label: str) -> str:
    return _LABEL_NAMES.get(label, label)


def _one_placeholder_per_value(spans: list[dict], known_before: set[str]) -> dict[str, str]:
    """For each original text, the single placeholder the document should use.

    The same company can be hit as SUPPLIER by a rule next to "乙方：" and as
    ORG by the model further down. An AI reading the result would take those
    for two parties, so the stronger source wins — the same order fusion uses
    for overlapping hits (ties: a placeholder from an earlier run, then the
    first occurrence).
    """
    best: dict[str, tuple[tuple[int, int, int], str]] = {}
    for span in spans:
        if span.get("action") != "redact":
            continue
        score = (
            SOURCE_PRIORITY.get(span.get("source", ""), 40),
            1 if span["replacement"] in known_before else 0,
            -span["start"],
        )
        current = best.get(span["original"])
        if current is None or score > current[0]:
            best[span["original"]] = (score, span["replacement"])
    return {original: placeholder for original, (_score, placeholder) in best.items()}


def register_office_addin(
    app: FastAPI,
    registry: AppRegistry,
    store: MappingStore,
    *,
    audit_log: AuditLog | None,
    allowed_hosts: set[str],
    installer: AddinInstaller | None = None,
) -> None:
    data_dir = Path(os.environ.get("TUOMIN_DATA_DIR", str(Path(store.directory).parent)))
    token = AddinToken(data_dir)
    # Read through ``app.state`` at request time so tests can swap in an
    # installer pointed away from the real Office dirs.
    # Document sessions outlive the 24-hour API grants: a redacted contract may
    # come back for restoring weeks later. Same horizon as workbench tasks.
    addin_store = store.child(
        "office-addin",
        ttl_seconds=int(os.environ.get("TUOMIN_DOCUMENT_TTL", str(365 * 24 * 3600))),
    )
    vault = NamespaceVault(addin_store)
    app.state.office_addin_token = token
    app.state.office_addin_store = addin_store
    app.state.office_addin_installer = installer or AddinInstaller(
        manifest_dir=data_dir / "office-addin"
    )

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _guard(request: Request) -> JSONResponse | None:
        host = request.headers.get("host", "").rsplit(":", 1)[0].lower().strip("[]")
        if host and host not in allowed_hosts:
            return _error("host_not_allowed", "host not allowed", 403)
        if not token.verify(request.headers.get("x-tuomin-addin-token")):
            return _error("addin_token_required", "请在 Tuomin 里重新安装插件", 401)
        return None

    def _audit(stream: str, event: str, **fields: object) -> None:
        if audit_log is None:
            return
        try:
            audit_log.write(stream, {"event": event, "app_id": ADDIN_APP_ID, **fields})
        except OSError:
            pass

    def _exclusion_key(doc_id: str) -> str:
        return f"exclusions:{doc_id}"

    def _load_exclusions(doc_id: str) -> list[str]:
        try:
            value = json.loads(addin_store.load_payload(_exclusion_key(doc_id)).decode("utf-8"))
        except (FileNotFoundError, ValueError, UnicodeError):
            return []
        return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []

    def _save_exclusions(doc_id: str, values: list[str]) -> None:
        addin_store.save_payload(
            _exclusion_key(doc_id), json.dumps(values, ensure_ascii=False).encode("utf-8")
        )

    def _load_state(doc_id: object):
        if not isinstance(doc_id, str) or not doc_id:
            return None
        try:
            return vault.load(doc_id, app_id=ADDIN_APP_ID)
        except (FileNotFoundError, NamespaceMismatch, ValueError, KeyError):
            return None

    def _dictionary_apps() -> list[dict[str, str]]:
        apps = []
        for app_id in registry.known_apps():
            entry = registry.get_app(app_id) or {}
            if app_id == "clipboard" or not entry.get("dictionary"):
                continue
            name = entry.get("name")
            apps.append({"app_id": app_id, "name": name if isinstance(name, str) and name else app_id})
        return apps

    def _resolve_app(requested: object) -> tuple[str | None, JSONResponse | None]:
        known = registry.known_apps()
        if requested is None or requested == "":
            return (_DEFAULT_APP if _DEFAULT_APP in known else None), None
        if not isinstance(requested, str) or requested not in known:
            return None, _error("unknown_app", "选择的词典不存在", 400)
        return requested, None

    def _base_port(request: Request) -> int:
        return request.url.port or 80

    # ------------------------------------------------------------------ #
    # static task pane
    # ------------------------------------------------------------------ #
    @app.get("/office-addin/t/{_token}/{resource:path}")
    def addin_static(_token: str, resource: str) -> Any:
        root = _STATIC_DIR.resolve()
        relative = resource or "index.html"
        if relative.endswith("/"):
            relative += "index.html"
        try:
            target = (root / relative).resolve()
            target.relative_to(root)
        except (ValueError, OSError):
            return _error("not_found", "not found", 404)
        if not target.is_file() or target.suffix not in _MEDIA_TYPES:
            return _error("not_found", "not found", 404)
        return FileResponse(
            target,
            media_type=_MEDIA_TYPES[target.suffix],
            # Office hosts cache aggressively; a stale pane after an upgrade
            # would call routes that no longer match.
            headers={"Cache-Control": "no-cache", "Referrer-Policy": "no-referrer"},
        )

    # ------------------------------------------------------------------ #
    # add-in API (pairing token)
    # ------------------------------------------------------------------ #
    @app.get("/office-addin/api/status")
    def addin_status(request: Request) -> Any:
        denied = _guard(request)
        if denied is not None:
            return denied
        addin_store.purge_expired()
        known = registry.known_apps()
        return {
            "status": "ok",
            "version": __version__,
            "apps": _dictionary_apps(),
            "default_app": _DEFAULT_APP if _DEFAULT_APP in known else "",
            "placeholder_pattern": PLACEHOLDER_RE.pattern,
            "doc_property": DOC_PROPERTY,
            "label_names": dict(_LABEL_NAMES),
        }

    @app.post("/office-addin/api/redact")
    def addin_redact(request: Request, payload: dict = Body(default={})) -> Any:
        started = time.monotonic()
        denied = _guard(request)
        if denied is not None:
            return denied
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            return _error("text_required", "文档里没有可脱敏的文字", 400)
        if (limit := text_over_limit(text)) is not None:
            return _error("text_too_large", f"文档超过 {limit} 字，请用工作台的文件脱敏", 413)
        bound_app, app_error = _resolve_app(payload.get("app_id"))
        if app_error is not None:
            return app_error

        from tuomin_gateway.service.v1_documents import _workbench_profile

        profile, warnings, profile_error = _workbench_profile(registry, bound_app)
        if profile_error is not None:
            return profile_error
        try:
            dictionary = registry.resolve_dictionary_state(bound_app)
        except RegistryConfigurationError as exc:
            return _error(exc.code, "词典读取失败，请在工作台检查", 503)
        detectors = build_detectors(dictionary.entries, dictionary_version=dictionary.version)

        state = _load_state(payload.get("doc_id"))
        if state is None or state.status != "active":
            state = vault.create(app_id=ADDIN_APP_ID, identity_contract="surface")
        doc_id = state.namespace_id

        segments = placeholder_segments(text)

        def _mask_all(redactor: SessionRedactor) -> list[dict]:
            found: list[dict] = []
            for offset, chunk in segments:
                part: list[dict] = []
                redactor.mask(chunk, spans_out=part)
                for span in part:
                    span["start"] += offset
                    span["end"] += offset
                found.extend(part)
            return found

        with vault.lock(doc_id):
            state = vault.load(doc_id, app_id=ADDIN_APP_ID)
            known_before = {entry.placeholder for entry in state.entries}
            # Two passes. A value becomes "known" to the session only after the
            # call that first detects it, so one pass can give the same company
            # two placeholders (a rule hit next to "乙方：" and a model hit
            # further down) and leave an undetected repeat untouched — which
            # the next click on "redact" would then change. The second pass
            # starts from the first pass's values, so the result is the one a
            # repeat run would settle on.
            #
            # The first pass also re-validates this document's old record. It
            # keeps the old placeholder numbers but does NOT search for old
            # values: a wrong value recorded by an earlier, buggier run (a
            # clause taken for a company) must not come back just because it
            # was once recorded. An old value is searched for again only when
            # current detectors still find it somewhere in this text, or when
            # its placeholder is still in the document (the entity is still
            # redacted here, e.g. the user typed a new mention).
            scout = SessionRedactor(detectors, profile, identity_mode="surface")
            scout.hydrate(state.entries, rematch=lambda _entry: False)
            first = _mask_all(scout)
            keep = _one_placeholder_per_value(first, known_before)
            confirmed = {span["original"] for span in first}
            present = set(PLACEHOLDER_RE.findall(text))
            scout_entries = scout.mapping_entries()

            # Short names of the same party (以下简称“X”, or 星河 next to
            # 星河新能源) get a placeholder derived from the full name's.
            aliases = {
                **prefix_aliases([(span["label"], span["original"]) for span in first]),
                **declared_aliases(text),
            }
            entry_label = {entry.placeholder: entry.label for entry in scout_entries}
            alias_labels = {
                alias: entry_label.get(keep.get(full, ""), "ORG") for alias, full in aliases.items()
            }
            final_detectors = [*detectors, AliasDetector(aliases, alias_labels)] if aliases else detectors

            def _plain_alias(entry) -> bool:
                return entry.original_value in aliases and "_ALIAS_" not in entry.placeholder

            redactor = SessionRedactor(final_detectors, profile, identity_mode="surface")
            redactor.hydrate(
                [
                    entry
                    for entry in scout_entries
                    if entry.placeholder in known_before
                    or (
                        keep.get(entry.original_value, entry.placeholder) == entry.placeholder
                        and not _plain_alias(entry)
                    )
                ],
                rematch=lambda entry: not _plain_alias(entry)
                and (
                    entry.placeholder not in known_before
                    or entry.original_value in confirmed
                    or entry.placeholder in present
                ),
            )
            spans = _mask_all(redactor)
            used = {span["replacement"] for span in spans}
            vault.save(
                replace(
                    state,
                    # Placeholders the first pass minted but the settled result
                    # no longer uses are dropped, not persisted.
                    entries=[
                        entry
                        for entry in redactor.mapping_entries()
                        if entry.placeholder in known_before or entry.placeholder in used
                    ],
                    updated_at=int(time.time()),
                )
            )

        exclusions = _load_exclusions(doc_id)
        ops = build_replace_ops(text, spans, excluded=exclusions)
        for op in ops:
            op["label_name"] = _label_name(op["label"])
            if "_ALIAS_" in op["replacement"]:
                op["source"] = "alias"
        applied = [op for op in ops if not op["excluded"]]
        label_counts = dict(sorted(Counter(op["label"] for op in applied for _ in range(op["count"])).items()))
        foreign = sorted(set(PLACEHOLDER_RE.findall(text)) - known_before)
        readiness = redactor.last_readiness.to_safe_dict() if redactor.last_readiness is not None else {}

        job_store = getattr(request.app.state, "job_store", None)
        if job_store is not None:
            from tuomin_gateway.jobs import JobFieldError

            try:
                job_store.record_call(
                    entry="office",
                    app_id=ADDIN_APP_ID,
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                    char_count=len(text),
                    label_counts=label_counts,
                    blocked=bool(redactor.blocked_labels),
                    policy_version=POLICY_SCHEMA_VERSION,
                )
            except (OSError, JobFieldError):
                pass

        return {
            "status": "ok",
            "version": __version__,
            "doc_id": doc_id,
            "ops": ops,
            "label_counts": label_counts,
            "foreign_placeholders": foreign,
            "blocked_labels": sorted(redactor.blocked_labels),
            "blocked_label_names": [_label_name(label) for label in sorted(redactor.blocked_labels)],
            "dictionary": {"app_id": bound_app or "", "version": dictionary.version},
            "detectors": readiness,
            "warnings": warnings,
        }

    @app.post("/office-addin/api/doc")
    def addin_doc(request: Request, payload: dict = Body(default={})) -> Any:
        """The document's placeholder table, for rebuilding the pane's list
        after Word/WPS was closed and reopened."""
        denied = _guard(request)
        if denied is not None:
            return denied
        state = _load_state(payload.get("doc_id"))
        if state is None:
            return _error("doc_not_found", "这份文档的脱敏记录不在本机，或已过期", 404)
        _audit(_AUDIT_STREAM, "office_addin_mapping_view", doc_id=state.namespace_id, entry_count=len(state.entries))
        return {
            "status": "ok",
            "doc_id": state.namespace_id,
            "entries": [
                {
                    "placeholder": entry.placeholder,
                    "original": entry.original_value,
                    "label": entry.label,
                    "label_name": _label_name(entry.label),
                }
                for entry in state.entries
            ],
            "excluded": _load_exclusions(state.namespace_id),
        }

    @app.post("/office-addin/api/restore")
    def addin_restore(request: Request, payload: dict = Body(default={})) -> Any:
        denied = _guard(request)
        if denied is not None:
            return denied
        placeholders = payload.get("placeholders")
        if (
            not isinstance(placeholders, list)
            or len(placeholders) > _MAX_PLACEHOLDERS
            or not all(isinstance(item, str) for item in placeholders)
        ):
            return _error("placeholders_required", "placeholders must be a list of strings", 400)
        state = _load_state(payload.get("doc_id"))
        if state is None:
            return _error("doc_not_found", "这份文档的脱敏记录不在本机，或已过期", 404)
        table = {entry.placeholder: entry for entry in state.entries}
        wanted = sorted({item for item in placeholders if PLACEHOLDER_RE.fullmatch(item)})
        pairs = [
            {
                "placeholder": name,
                "original": table[name].original_value,
                "label": table[name].label,
                "label_name": _label_name(table[name].label),
            }
            for name in wanted
            if name in table
        ]
        unknown = [name for name in wanted if name not in table]
        _audit(
            AUDIT_STREAM_REFILL,
            "office_addin_restore",
            doc_id=state.namespace_id,
            restored_count=len(pairs),
            unknown_count=len(unknown),
        )
        return {"status": "ok", "doc_id": state.namespace_id, "pairs": pairs, "unknown": unknown}

    @app.post("/office-addin/api/exclude")
    def addin_exclude(request: Request, payload: dict = Body(default={})) -> Any:
        """Remember that the user switched one value off (or back on) in this
        document, so the next "redact" run leaves it alone."""
        denied = _guard(request)
        if denied is not None:
            return denied
        original = payload.get("original")
        if not isinstance(original, str) or not original or len(original) > _MAX_VALUE_CHARS:
            return _error("original_required", "original is required", 400)
        state = _load_state(payload.get("doc_id"))
        if state is None:
            return _error("doc_not_found", "这份文档的脱敏记录不在本机，或已过期", 404)
        with vault.lock(state.namespace_id):
            values = _load_exclusions(state.namespace_id)
            if payload.get("excluded") is False:
                values = [item for item in values if item != original]
            elif original not in values:
                if len(values) >= _MAX_EXCLUSIONS:
                    return _error("too_many_exclusions", "排除项太多", 400)
                values.append(original)
            _save_exclusions(state.namespace_id, values)
        return {"status": "ok", "doc_id": state.namespace_id, "excluded_count": len(values)}

    # ------------------------------------------------------------------ #
    # admin: register with WPS / Word (admin token, via middleware)
    # ------------------------------------------------------------------ #
    def _host_view(request: Request) -> dict[str, Any]:
        installer = request.app.state.office_addin_installer
        current = token.current()
        expected = addin_url(_base_port(request), current, "wps/") if current else None
        wps_url = installer.wps_url()
        return {
            "status": "ok",
            "port": _base_port(request),
            "wps": {
                "present": installer.wps_present(),
                "installed": wps_url is not None,
                "current": bool(wps_url is not None and wps_url == expected),
                "path": str(installer.wps_publish_path),
            },
            "word": {
                "present": installer.word_present(),
                "installed": installer.word_installed(),
                "current": _word_current(installer, request, current),
                "supported": installer.word_manifest_path is not None,
                "path": str(installer.word_manifest_path or ""),
            },
        }

    def _word_current(installer: AddinInstaller, request: Request, secret: str | None) -> bool:
        path = installer.word_manifest_path
        if path is None or secret is None:
            return False
        try:
            written = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False
        return written == render_word_manifest(addin_url(_base_port(request), secret), __version__)

    def _demo_denied(request: Request) -> JSONResponse | None:
        if getattr(request.app.state, "demo", False):
            return _error("demo_mode", "演示模式不会写入 Word 或 WPS 的配置", 403)
        return None

    def _install(request: Request, host: str) -> None:
        installer = request.app.state.office_addin_installer
        secret = token.ensure()
        port = _base_port(request)
        if host == "wps":
            installer.install_wps(addin_url(port, secret, "wps/"))
        else:
            installer.install_word(render_word_manifest(addin_url(port, secret), __version__))

    @app.get("/admin/office-addin")
    def addin_admin_status(request: Request) -> Any:
        return _host_view(request)

    @app.post("/admin/office-addin/install")
    def addin_admin_install(request: Request, payload: dict = Body(default={})) -> Any:
        host = payload.get("host")
        if host not in {"wps", "word"}:
            return _error("invalid_host", "host must be wps or word", 400)
        if (denied := _demo_denied(request)) is not None:
            return denied
        port = _base_port(request)
        try:
            _install(request, host)
        except AddinInstallError as exc:
            # 409, not 500: the message says what the user can do about it.
            return _error(exc.code, str(exc), 409)
        except (OSError, ValueError):
            return _error("install_failed", "安装失败", 500)
        _audit("admin", "office_addin_install", host=host, port=port)
        return _host_view(request)

    @app.post("/admin/office-addin/uninstall")
    def addin_admin_uninstall(request: Request, payload: dict = Body(default={})) -> Any:
        host = payload.get("host")
        if host not in {"wps", "word"}:
            return _error("invalid_host", "host must be wps or word", 400)
        if (denied := _demo_denied(request)) is not None:
            return denied
        installer = request.app.state.office_addin_installer
        try:
            if host == "wps":
                installer.uninstall_wps()
            else:
                installer.uninstall_word()
        except AddinInstallError as exc:
            return _error(exc.code, str(exc), 409)
        _audit("admin", "office_addin_uninstall", host=host)
        return _host_view(request)

    @app.post("/admin/office-addin/refresh")
    def addin_admin_refresh(request: Request) -> Any:
        """Re-register hosts that are installed but point at an old port or an
        old manifest. The desktop app calls this on start: the gateway may have
        fallen back to another port, and WPS / Word only read the registration
        when they launch. Never installs into a host the user did not choose."""
        if (denied := _demo_denied(request)) is not None:
            return denied
        view = _host_view(request)
        refreshed = []
        for host in ("wps", "word"):
            if view[host]["installed"] and not view[host]["current"]:
                try:
                    _install(request, host)
                    refreshed.append(host)
                except (AddinInstallError, OSError, ValueError):
                    pass
        if refreshed:
            _audit("admin", "office_addin_refresh", hosts=refreshed, port=_base_port(request))
        return {**_host_view(request), "refreshed": refreshed}

    @app.post("/admin/office-addin/dev-url")
    def addin_admin_dev_url(request: Request) -> Any:
        """A task-pane URL that runs against an in-page sample document — for
        trying the pane in a browser without Word or WPS."""
        secret = token.ensure()
        return {
            "status": "ok",
            "url": addin_url(_base_port(request), secret, "taskpane.html?host=mock"),
        }
