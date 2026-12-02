"""Reusable profile templates, separate from the registered device identity pool.

No network calls or identity registration occur in this module. A new slot gets
one atomic, immutable assignment; registration and every retry reuse that file.
"""
from __future__ import annotations
import json
from pathlib import Path
import random
from types import MappingProxyType
from fastcheck.devices import PoolError, file_lease, save_json


class ProfileError(PoolError):
    pass


_KIT = '<com.apple.AuthKit/1 (com.apple.akd/1.0)>'
_STACKS = {'10.13.6': ('17G65', '17.7.0', '902.2')}
_MODELS = {'MacBookPro11,1', 'MacBookPro12,1', 'MacBookAir6,2', 'MacBookAir7,2'}


def validate_template(template):
    if not isinstance(template, dict):
        raise ProfileError('画像模板不是对象。')
    model, version = template.get('model'), template.get('os_version')
    if model not in _MODELS or version not in _STACKS:
        raise ProfileError('画像模板型号或系统版本未列入已配置组合。')
    build, darwin, cfnetwork = _STACKS[version]
    expected = {'profile_schema': 'curated-v1', 'os_name': 'Mac OS X',
                'os_build': build, 'darwin': darwin, 'cfnetwork': cfnetwork,
                'client_info': f'<{model}> <Mac OS X;{version};{build}> {_KIT}',
                'user_agent': f'akd/1.0 CFNetwork/{cfnetwork} Darwin/{darwin}'}
    if any(template.get(key) != value for key, value in expected.items()):
        raise ProfileError('画像模板的版本/build/CFNetwork/Darwin/UA 不成套。')
    if not isinstance(template.get('template_id'), str) or not template['template_id']:
        raise ProfileError('画像模板缺少编号。')
    return dict(template)


class ProfileTemplatePool:
    def __init__(self, path=None):
        path = Path(path) if path else Path(__file__).with_name('device_profile_templates.json')
        try:
            catalog = json.loads(path.read_text('utf-8'))
            templates = catalog['templates']
            if catalog.get('schema') != 1 or not isinstance(templates, list) or not 1 <= len(templates) <= 128:
                raise ValueError('schema/count')
            checked = [validate_template(item) for item in templates]
            if len({item['template_id'] for item in checked}) != len(checked):
                raise ValueError('duplicate template ID')
        except (OSError, KeyError, ValueError, TypeError) as error:
            raise ProfileError('画像模板池无法读取或校验失败：'+type(error).__name__) from None
        self._templates = tuple(MappingProxyType(item) for item in checked)
        self._rng = random.SystemRandom()

    def sample(self, rng=None):
        # Pick an already-complete bundle; never randomize its components separately.
        return dict((rng or self._rng).choice(self._templates))

    def describe(self):
        return {'pool_kind': 'reusable_profile_templates', 'template_count': len(self._templates),
                'versions': sorted({item['os_version'] for item in self._templates}, key=lambda v: tuple(map(int, v.split('.')))),
                'selection': 'new_slot_only_uniform_complete_bundle_then_pinned',
                'templates_reusable': True, 'registered_identity_pool_separate': True,
                'templates': [dict(item) for item in self._templates]}


PROFILE_TEMPLATE_POOL = ProfileTemplatePool()


def _read_existing(path):
    try:
        value = json.loads(path.read_text('utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ProfileError('已有设备画像无法读取；不会自动改写，请恢复原画像。') from None
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value[k] for k in ('client_info', 'user_agent')):
        raise ProfileError('已有设备画像不完整；不会自动换型号/系统，请恢复原画像。')
    # Preserve older schemas and bytes. Do not retrofit new templates onto registered identities.
    return value


def assign_device_profile(pool, slot, *, template_pool=None):
    try:
        path = Path(pool.slot_directory(slot)) / 'device-profile.json'
    except Exception:
        raise ProfileError('无法确定设备槽位路径；拒绝创建不能固定保存的随机画像。') from None
    existing = _read_existing(path)
    if existing is not None:
        return existing
    with file_lease(path.with_name('.profile-assignment.lock'), wait=30):
        existing = _read_existing(path)
        if existing is not None:
            return existing
        try:
            state = pool.inspect(slot).get('state')
        except Exception:
            raise ProfileError('无法确认设备是否已经注册；不修改已有设备画像。') from None
        if state != 'missing':
            raise ProfileError('已注册、部分注册或状态异常的设备缺少画像文件；请恢复原画像或停用该设备，不会随机覆盖身份。')
        profile = (template_pool or PROFILE_TEMPLATE_POOL).sample()
        save_json(path, profile)
        return _read_existing(path)


def apply_profile_headers(raw, profile):
    if not profile or not isinstance(raw, dict):
        return raw
    result = dict(raw)
    result['X-MMe-Client-Info'] = profile['client_info']
    result['X-Mme-Client-Info'] = profile['client_info']
    result['User-Agent'] = profile['user_agent']
    return result
