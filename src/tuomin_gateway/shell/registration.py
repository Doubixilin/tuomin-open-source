"""Admin-only setup, kept separate from daily clipboard capability operations."""
from __future__ import annotations
import hashlib
from pathlib import Path
from urllib.parse import quote
from tuomin_gateway.capability_tokens import generate_capability_token
from tuomin_gateway.profiles import RULES_WORKBENCH
from .defaults import is_public_lite_build
from .storage import read_private, write_private

CAPABILITIES = ('detect', 'redact', 'namespace', 'trusted_refill')


class ClipboardRegistration:
    def __init__(self, client, admin_token, directory, *, demo=False):
        self.demo = demo
        self.client, self.admin_token = client, admin_token
        self.path = Path(directory) / 'clipboard-tokens.json'
        self.tokens = read_private(self.path)
        if self.tokens and (set(self.tokens) != set(CAPABILITIES) or not all(isinstance(v, str) and len(v) >= 32 for v in self.tokens.values())):
            raise ValueError('invalid clipboard credentials; open settings to reset')
        if not self.tokens:
            self.tokens = {name: generate_capability_token()[0] for name in CAPABILITIES}
            write_private(self.path, self.tokens)

    def _admin(self, method, path, payload=None):
        status, value = self.client.request(method, path, payload, token=self.admin_token, admin=True)
        if status != 200:
            raise RuntimeError('clipboard configuration unavailable')
        return value

    def sources(self):
        apps = self._admin('GET', '/admin/apps').get('apps', [])
        return [{'app_id': '', 'label': '不使用词典（仅规则识别）'}] + [
            {'app_id': app['app_id'], 'label': app['name'] if isinstance(app.get('name'), str) and app['name'] else app['app_id']}
            for app in apps if app.get('app_id') != 'clipboard' and app.get('has_dictionary')]

    def _existing_profile(self):
        """已有 clipboard 条目里可构造且完全可逆的 profile；否则 None。

        规则助手会把规则写进 clipboard 应用，启动时不能再用 file_workbench 冲掉。
        条目不存在、读取失败、档位坏掉或含不可逆泛化时一律回到 file_workbench。"""
        status, value = self.client.request('GET', '/admin/apps/clipboard', None, token=self.admin_token, admin=True)
        if status != 200 or not isinstance(value, dict):
            return None
        existing = value.get('entry')
        if not isinstance(existing, dict) or 'profile' not in existing:
            return None
        spec = existing['profile']
        try:
            from tuomin_gateway.profiles import is_fully_reversible
            from tuomin_gateway.service.registry import _profile_from_spec
            profile = _profile_from_spec(spec)
        except Exception:
            return None
        return spec if is_fully_reversible(profile) else None

    def configure(self, source=''):
        profile = self._existing_profile()
        entry = {
            'profile': profile if profile is not None else 'file_workbench', 'name': '剪贴板',
            'capabilities': list(CAPABILITIES),
            'capability_tokens': {k: 'sha256:' + hashlib.sha256(v.encode()).hexdigest() for k, v in self.tokens.items()},
            'refill_contracts': ['trusted_display'], 'mapping_scopes': ['namespace'],
        }
        original = {}
        if source:
            original = self._admin('GET', '/admin/apps/' + quote(source, safe='')).get('entry', {})
            if not original.get('dictionary'):
                raise ValueError('selected dictionary unavailable')
            entry['dictionary'] = original['dictionary']
        if self.demo or is_public_lite_build():
            # Keep an existing stricter clipboard policy when refreshing credentials.
            apps = self._admin('GET', '/admin/apps').get('apps', [])
            existing = next((app for app in apps if app.get('app_id') == 'clipboard'), {})
            policy_fields = ('profile', 'scenario', 'sensitivity')
            policy = original
            if existing.get('profile') != RULES_WORKBENCH and any(existing.get(k) for k in policy_fields):
                policy = existing
            declared = {k: policy[k] for k in policy_fields if policy.get(k)}
            entry.pop('profile')
            entry.update(declared or {'profile': 'strict' if source else RULES_WORKBENCH})
        self._admin('PUT', '/admin/apps/clipboard', entry)
        self._admin('POST', '/dict/reload', {})
