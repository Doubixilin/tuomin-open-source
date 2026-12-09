"""Word / WPS add-in support: pairing token, host registration, replace ops.

The add-in is a thin task pane served by the local gateway. It reads the open
document's text, asks the gateway what to replace, and writes placeholders back
into the document in place. Three pieces live here, all GUI-free and pure
enough to unit-test:

- :class:`AddinToken` — the pairing secret. It is embedded in the add-in URL
  that we register with WPS / Word (a file only the current user can read), so
  the page can prove it was installed by this gateway. A web page from another
  origin can neither read that URL nor send the custom header carrying it.
- host registration — WPS reads ``jsaddons/publish.xml``; Word for Mac
  sideloads manifests from its ``wef`` folder. Both are merged/written
  atomically and never clobber other vendors' entries.
- :func:`build_replace_ops` — turns detected spans into "replace the n-th
  occurrence of X with Y" instructions. Detection is span-based (a value is
  sensitive *in context*), while Word/WPS can only search for text; occurrence
  indexes keep the in-place write faithful to what was actually detected.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Iterable

from tuomin_gateway.placeholders import PLACEHOLDER_RE

ADDIN_APP_ID = "office_addin"
WPS_PLUGIN_NAME = "TuominRedact"
WORD_MANIFEST_ID = "d021e46f-b05e-4ad6-820b-1858b257d2de"
TOKEN_FILE = "office-addin.json"
URL_PREFIX = "/office-addin/t/"
DOC_PROPERTY = "TUOMIN_DOC_ID"

_TOKEN_MIN_CHARS = 32


class AddinInstallError(RuntimeError):
    """Registration with the Office host failed; ``code`` is machine-readable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- #
# pairing token
# --------------------------------------------------------------------------- #
class AddinToken:
    """One long-lived pairing token stored in a private file of the data dir.

    It must outlive gateway restarts: WPS and Word only re-read their add-in
    registration at startup, so the URL written there has to stay valid.
    """

    def __init__(self, data_dir: Path | str) -> None:
        self.path = Path(data_dir) / TOKEN_FILE

    def current(self) -> str | None:
        from tuomin_gateway.shell.storage import read_private

        try:
            value = read_private(self.path).get("token")
        except (OSError, ValueError):
            return None
        if isinstance(value, str) and len(value) >= _TOKEN_MIN_CHARS:
            return value
        return None

    def ensure(self) -> str:
        return self.current() or self.rotate()

    def rotate(self) -> str:
        from tuomin_gateway.shell.storage import write_private

        token = secrets.token_urlsafe(32)
        write_private(self.path, {"token": token})
        return token

    def verify(self, candidate: object) -> bool:
        expected = self.current()
        if expected is None or not isinstance(candidate, str) or not candidate:
            return False
        return secrets.compare_digest(
            hashlib.sha256(candidate.encode("utf-8")).digest(),
            hashlib.sha256(expected.encode("utf-8")).digest(),
        )


def addin_url(port: int, token: str, suffix: str = "") -> str:
    """Loopback URL of an add-in resource. ``suffix`` is e.g. ``wps/``."""
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("invalid port")
    return f"http://127.0.0.1:{port}{URL_PREFIX}{token}/{suffix}"


# --------------------------------------------------------------------------- #
# host registration: WPS
# --------------------------------------------------------------------------- #
def wps_jsaddons_dir(
    *, platform: str | None = None, home: Path | None = None, env: dict | None = None
) -> Path:
    platform = platform or sys.platform
    home = home or Path.home()
    env = os.environ if env is None else env
    if platform == "darwin":
        return home / "Library/Containers/com.kingsoft.wpsoffice.mac/Data/.kingsoft/wps/jsaddons"
    if platform.startswith("win"):
        appdata = env.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "kingsoft" / "wps" / "jsaddons"
    return home / ".local/share/Kingsoft/wps/jsaddons"


def _parse_publish(existing: str | None) -> ET.Element:
    if existing is None or not existing.strip():
        return ET.Element("jsplugins")
    try:
        root = ET.fromstring(existing)
    except ET.ParseError as exc:
        raise AddinInstallError("publish_unreadable", "WPS 的 publish.xml 无法解析，未改动") from exc
    if root.tag != "jsplugins":
        raise AddinInstallError("publish_unreadable", "WPS 的 publish.xml 结构不认识，未改动")
    return root


def _serialize_publish(root: ET.Element) -> str:
    ET.indent(root, space="    ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def merge_wps_publish(existing: str | None, url: str) -> str:
    """Add or replace only OUR ``jspluginonline`` entry; keep everyone else's."""
    root = _parse_publish(existing)
    for item in list(root):
        if item.get("name") == WPS_PLUGIN_NAME:
            root.remove(item)
    ET.SubElement(
        root,
        "jspluginonline",
        {"name": WPS_PLUGIN_NAME, "type": "wps", "url": url, "enable": "true"},
    )
    return _serialize_publish(root)


def remove_wps_publish(existing: str | None) -> str | None:
    """Drop our entry. Returns ``None`` when the file had nothing of ours."""
    if existing is None or not existing.strip():
        return None
    root = _parse_publish(existing)
    ours = [item for item in root if item.get("name") == WPS_PLUGIN_NAME]
    if not ours:
        return None
    for item in ours:
        root.remove(item)
    return _serialize_publish(root)


def wps_registered_url(existing: str | None) -> str | None:
    try:
        root = _parse_publish(existing)
    except AddinInstallError:
        return None
    for item in root:
        if item.get("name") == WPS_PLUGIN_NAME:
            return item.get("url")
    return None


# --------------------------------------------------------------------------- #
# host registration: Word
# --------------------------------------------------------------------------- #
def word_wef_dir(*, platform: str | None = None, home: Path | None = None) -> Path | None:
    """Word for Mac's sideload folder; ``None`` where sideloading differs."""
    platform = platform or sys.platform
    home = home or Path.home()
    if platform == "darwin":
        return home / "Library/Containers/com.microsoft.Word/Data/Documents/wef"
    return None


def word_manifest_name() -> str:
    return f"{WORD_MANIFEST_ID}.manifest.xml"


def _manifest_version(version: str) -> str:
    """Office wants up to four numeric parts and re-reads the ribbon only when
    the version changes, so derive it from the gateway version."""
    parts: list[str] = []
    for chunk in str(version).replace("-", ".").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if digits:
            parts.append(str(int(digits[:5])))
    parts = (parts + ["0", "0", "0", "0"])[:4]
    if parts[0] == "0":
        parts[0] = "1"
    return ".".join(parts)


def render_word_manifest(base_url: str, version: str) -> str:
    """Task-pane manifest for Word. ``base_url`` ends with ``/`` and already
    carries the pairing token."""
    from xml.sax.saxutils import escape, quoteattr

    pane = quoteattr(base_url + "taskpane.html?host=word")
    icon16 = quoteattr(base_url + "icon-16.png")
    icon32 = quoteattr(base_url + "icon-32.png")
    icon80 = quoteattr(base_url + "icon-80.png")
    origin = escape(base_url.split("/office-addin/")[0])
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<OfficeApp xmlns="http://schemas.microsoft.com/office/appforoffice/1.1"
           xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
           xmlns:bt="http://schemas.microsoft.com/office/officeappbasictypes/1.0"
           xmlns:ov="http://schemas.microsoft.com/office/taskpaneappversionoverrides"
           xsi:type="TaskPaneApp">
  <Id>{WORD_MANIFEST_ID}</Id>
  <Version>{_manifest_version(version)}</Version>
  <ProviderName>Tuomin</ProviderName>
  <DefaultLocale>zh-CN</DefaultLocale>
  <DisplayName DefaultValue="Tuomin 脱敏" />
  <Description DefaultValue="在 Word 里直接脱敏和还原，数据只在本机处理。" />
  <IconUrl DefaultValue={icon32} />
  <HighResolutionIconUrl DefaultValue={icon80} />
  <SupportUrl DefaultValue="https://github.com/Doubixilin/tuomin-open-source" />
  <AppDomains>
    <AppDomain>{origin}</AppDomain>
  </AppDomains>
  <Hosts>
    <Host Name="Document" />
  </Hosts>
  <DefaultSettings>
    <SourceLocation DefaultValue={pane} />
  </DefaultSettings>
  <Permissions>ReadWriteDocument</Permissions>
  <VersionOverrides xmlns="http://schemas.microsoft.com/office/taskpaneappversionoverrides" xsi:type="VersionOverridesV1_0">
    <Requirements>
      <bt:Sets DefaultMinVersion="1.1">
        <bt:Set Name="WordApi" />
      </bt:Sets>
    </Requirements>
    <Hosts>
      <Host xsi:type="Document">
        <DesktopFormFactor>
          <GetStarted>
            <Title resid="Tuomin.Title" />
            <Description resid="Tuomin.Description" />
            <LearnMoreUrl resid="Tuomin.LearnMore" />
          </GetStarted>
          <ExtensionPoint xsi:type="PrimaryCommandSurface">
            <OfficeTab id="TabHome">
              <Group id="Tuomin.Group">
                <Label resid="Tuomin.Title" />
                <Icon>
                  <bt:Image size="16" resid="Tuomin.Icon16" />
                  <bt:Image size="32" resid="Tuomin.Icon32" />
                  <bt:Image size="80" resid="Tuomin.Icon80" />
                </Icon>
                <Control xsi:type="Button" id="Tuomin.OpenPane">
                  <Label resid="Tuomin.Open" />
                  <Supertip>
                    <Title resid="Tuomin.Open" />
                    <Description resid="Tuomin.Description" />
                  </Supertip>
                  <Icon>
                    <bt:Image size="16" resid="Tuomin.Icon16" />
                    <bt:Image size="32" resid="Tuomin.Icon32" />
                    <bt:Image size="80" resid="Tuomin.Icon80" />
                  </Icon>
                  <Action xsi:type="ShowTaskpane">
                    <TaskpaneId>Tuomin.Taskpane</TaskpaneId>
                    <SourceLocation resid="Tuomin.PaneUrl" />
                  </Action>
                </Control>
              </Group>
            </OfficeTab>
          </ExtensionPoint>
        </DesktopFormFactor>
      </Host>
    </Hosts>
    <Resources>
      <bt:Images>
        <bt:Image id="Tuomin.Icon16" DefaultValue={icon16} />
        <bt:Image id="Tuomin.Icon32" DefaultValue={icon32} />
        <bt:Image id="Tuomin.Icon80" DefaultValue={icon80} />
      </bt:Images>
      <bt:Urls>
        <bt:Url id="Tuomin.PaneUrl" DefaultValue={pane} />
        <bt:Url id="Tuomin.LearnMore" DefaultValue="https://github.com/Doubixilin/tuomin-open-source" />
      </bt:Urls>
      <bt:ShortStrings>
        <bt:String id="Tuomin.Title" DefaultValue="Tuomin 脱敏" />
        <bt:String id="Tuomin.Open" DefaultValue="打开脱敏" />
      </bt:ShortStrings>
      <bt:LongStrings>
        <bt:String id="Tuomin.Description" DefaultValue="打开侧栏，对当前文档脱敏、逐项复核和还原。" />
      </bt:LongStrings>
    </Resources>
  </VersionOverrides>
</OfficeApp>
"""


# --------------------------------------------------------------------------- #
# atomic file helpers
# --------------------------------------------------------------------------- #
def _write_atomic(path: Path, text: str) -> None:
    """Write next to the target, then rename. A failed write must leave the
    previous registration intact (never delete-then-copy)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    except PermissionError as exc:
        raise AddinInstallError("denied", "系统拒绝写入该目录") from exc
    except OSError as exc:
        raise AddinInstallError("write_failed", "无法写入该目录") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except PermissionError as exc:
        raise AddinInstallError("denied", "系统拒绝写入该目录") from exc
    except OSError as exc:
        raise AddinInstallError("write_failed", "写入失败") from exc
    finally:
        if os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        raise AddinInstallError("denied", "系统拒绝读取该目录") from exc
    except (OSError, UnicodeError) as exc:
        raise AddinInstallError("read_failed", "无法读取现有配置") from exc


# --------------------------------------------------------------------------- #
# install / uninstall / status
# --------------------------------------------------------------------------- #
class AddinInstaller:
    """Registers the add-in with WPS and Word for the CURRENT user.

    Paths are injectable so tests never touch the real Office containers.
    """

    def __init__(
        self,
        *,
        platform: str | None = None,
        home: Path | None = None,
        env: dict | None = None,
        manifest_dir: Path | None = None,
    ) -> None:
        self.platform = platform or sys.platform
        self.home = home or Path.home()
        self.env = os.environ if env is None else env
        # Where the Word manifest is kept on platforms without a wef folder.
        self.manifest_dir = manifest_dir

    # -- WPS ---------------------------------------------------------------- #
    @property
    def wps_publish_path(self) -> Path:
        return wps_jsaddons_dir(platform=self.platform, home=self.home, env=self.env) / "publish.xml"

    def wps_present(self) -> bool:
        """WPS has run at least once for this user (its config tree exists)."""
        directory = self.wps_publish_path.parent
        return directory.exists() or directory.parent.exists()

    def install_wps(self, url: str) -> Path:
        if not self.wps_present():
            raise AddinInstallError("host_missing", "没有找到 WPS：请先安装并打开一次 WPS")
        path = self.wps_publish_path
        _write_atomic(path, merge_wps_publish(_read_text(path), url))
        return path

    def uninstall_wps(self) -> bool:
        path = self.wps_publish_path
        updated = remove_wps_publish(_read_text(path))
        if updated is None:
            return False
        _write_atomic(path, updated)
        return True

    def wps_url(self) -> str | None:
        try:
            return wps_registered_url(_read_text(self.wps_publish_path))
        except AddinInstallError:
            return None

    # -- Word --------------------------------------------------------------- #
    @property
    def word_manifest_path(self) -> Path | None:
        wef = word_wef_dir(platform=self.platform, home=self.home)
        if wef is not None:
            return wef / word_manifest_name()
        if self.manifest_dir is not None:
            return Path(self.manifest_dir) / word_manifest_name()
        return None

    def word_present(self) -> bool:
        wef = word_wef_dir(platform=self.platform, home=self.home)
        if wef is not None:
            # .../com.microsoft.Word/Data/Documents/wef — the container exists
            # once Word has been launched.
            return wef.parents[2].exists()
        return self.platform.startswith("win")

    def install_word(self, manifest: str) -> Path:
        path = self.word_manifest_path
        if path is None:
            raise AddinInstallError("unsupported_platform", "这个系统上暂不支持自动安装 Word 插件")
        if not self.word_present():
            raise AddinInstallError("host_missing", "没有找到 Word：请先安装并打开一次 Word")
        _write_atomic(path, manifest)
        if self.platform.startswith("win"):
            self._register_word_windows(path)
        return path

    def uninstall_word(self) -> bool:
        path = self.word_manifest_path
        if path is None:
            return False
        if self.platform.startswith("win"):
            self._unregister_word_windows()
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        except PermissionError as exc:
            raise AddinInstallError("denied", "系统拒绝删除该文件") from exc
        return True

    def word_installed(self) -> bool:
        path = self.word_manifest_path
        return bool(path is not None and path.exists())

    # Windows desktop Word loads developer add-ins listed under this key
    # (value name = manifest id, value = manifest path).
    _WIN_DEVELOPER_KEY = r"Software\Microsoft\Office\16.0\WEF\Developer"

    def _register_word_windows(self, manifest_path: Path) -> None:
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, self._WIN_DEVELOPER_KEY) as key:
                winreg.SetValueEx(key, WORD_MANIFEST_ID, 0, winreg.REG_SZ, str(manifest_path))
        except (ImportError, OSError) as exc:
            raise AddinInstallError("registry_failed", "无法写入 Word 加载项注册表项") from exc

    def _unregister_word_windows(self) -> None:
        try:
            import winreg  # type: ignore[import-not-found]

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, self._WIN_DEVELOPER_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.DeleteValue(key, WORD_MANIFEST_ID)
        except (ImportError, OSError):
            pass


# --------------------------------------------------------------------------- #
# replace ops
# --------------------------------------------------------------------------- #
def occurrence_starts(text: str, needle: str) -> list[int]:
    """Left-to-right, non-overlapping match positions — the order in which a
    word processor's Find walks the document."""
    if not needle:
        return []
    starts: list[int] = []
    position = text.find(needle)
    while position != -1:
        starts.append(position)
        position = text.find(needle, position + len(needle))
    return starts


def placeholder_segments(text: str) -> list[tuple[int, str]]:
    """Plain-text stretches between existing placeholders, with their offsets.

    A document that was redacted before still carries ``<ORG_001>`` tokens.
    Re-running detection must not touch them (or build spans across them), so
    each stretch is masked on its own.
    """
    segments: list[tuple[int, str]] = []
    cursor = 0
    for match in PLACEHOLDER_RE.finditer(text):
        if match.start() > cursor:
            segments.append((cursor, text[cursor : match.start()]))
        cursor = match.end()
    if cursor < len(text):
        segments.append((cursor, text[cursor:]))
    return [(offset, chunk) for offset, chunk in segments if chunk.strip()]


def build_replace_ops(
    text: str, spans: Iterable[dict], *, excluded: Iterable[str] = ()
) -> list[dict]:
    """Group detected spans into search-and-replace instructions.

    Each op says: of all ``total`` occurrences of ``original`` in the text,
    replace the ones at indexes ``nth`` (``None`` = every occurrence) with
    ``replacement``. Ops whose ``original`` the user switched off come back
    with ``excluded: true`` and are not meant to be applied.
    """
    excluded_values = set(excluded)
    grouped: dict[tuple[str, str], dict] = {}
    for span in sorted(spans, key=lambda item: item["start"]):
        original, replacement = span["original"], span["replacement"]
        if not original or original == replacement:
            continue
        group = grouped.setdefault(
            (original, replacement),
            {
                "original": original,
                "replacement": replacement,
                "label": span.get("label", ""),
                "source": span.get("source", ""),
                "action": span.get("action", "redact"),
                "starts": [],
            },
        )
        group["starts"].append(span["start"])

    positions_cache: dict[str, list[int]] = {}
    ops: list[dict] = []
    for group in grouped.values():
        original = group["original"]
        positions = positions_cache.get(original)
        if positions is None:
            positions = occurrence_starts(text, original)
            positions_cache[original] = positions
        index_of = {start: index for index, start in enumerate(positions)}
        nth: list[int] | None = []
        for start in group.pop("starts"):
            index = index_of.get(start)
            if index is None:
                # A detected span that a plain search would not land on
                # (self-overlapping text). Replace every occurrence instead.
                nth = None
                break
            nth.append(index)
        if nth is not None:
            nth = sorted(set(nth))
            if len(nth) == len(positions):
                nth = None
        group["nth"] = nth
        group["total"] = len(positions)
        group["count"] = len(positions) if nth is None else len(nth)
        group["excluded"] = original in excluded_values
        ops.append(group)
    # Longest first: the list reads better and hosts that fall back to plain
    # replace-all will not let a short value eat part of a longer one.
    ops.sort(key=lambda item: (-len(item["original"]), item["original"]))
    return ops
