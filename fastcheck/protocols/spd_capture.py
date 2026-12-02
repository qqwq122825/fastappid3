"""Opt-in local SPD diagnostics. Never send requests or change auth verdicts.

Full plaintext and session material are saved ONLY with explicit sensitive-save
opt-in. They are private local files, not application logs or result payloads.
"""
from __future__ import annotations
import base64
import datetime
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import plistlib
import secrets
import sys
import threading
import time

_XML_HEADER = b'<?xml version="1.0" encoding="UTF-8"?>\n'
_STATUS_KEYS = {'ut', 'authmode', 'appleidsecuritylevel', 'securitylevel',
                'hsaversion', 'istwofactorenabled', 'twofactorenabled', 'ishsa2',
                'requiressecondaryauthentication', 'autype', 'authtype', 'au'}
_AUTH_VALUES = {'sa', 'non-sa', 'hsa', 'hsa2', 'dnu', 'repair',
                'secondaryAuth', 'trustedDeviceSecondaryAuth'}


def _json_value(value):
    if isinstance(value, bytes):
        return {'$type': 'bytes', 'byte_length': len(value),
                'base64': base64.b64encode(value).decode('ascii')}
    if isinstance(value, dict):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_value(v) for v in value]
    if isinstance(value, datetime.datetime):
        return {'$type': 'datetime', 'iso8601': value.isoformat()}
    if isinstance(value, plistlib.UID):
        return {'$type': 'UID', 'value': value.data}
    if isinstance(value, float) and not math.isfinite(value):
        return {'$type': 'float', 'value': repr(value)}
    return value


def _write(path, value):
    raw = value if isinstance(value, bytes) else (json.dumps(value, ensure_ascii=False,
                                      indent=2, allow_nan=False) + '\n').encode('utf-8')
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(raw)


def _reserve(root):
    import fcntl  # Local macOS diagnostic only; not part of the sealed release.
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    fd = os.open(str(root / '.capture.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        limit = min(256, max(1, int(os.environ.get('GSA_SPD_CAPTURE_LIMIT', '16'))))
        if len(list(root.glob('spd-*'))) >= limit:
            return None
        folder = root / ('spd-%s-%s-%s' % (time.time_ns(), os.getpid(), secrets.token_hex(6)))
        folder.mkdir(mode=0o700)
        return folder


def _parse_plaintext(raw):
    try:
        value = plistlib.loads(raw)
        variant = 'original'
    except plistlib.InvalidFileException:
        stripped = raw.lstrip()
        if not stripped.startswith((b'<dict', b'<plist')):
            raise
        value = plistlib.loads(_XML_HEADER + stripped)
        variant = 'xml_header_added_for_parser'
    if not isinstance(value, dict):
        raise ValueError('SPD root is not a dictionary')
    return value, variant


def _field_index(value):
    fields, status_values = [], []
    truncated = False
    def visit(v, path, leaf_key='', depth=0):
        nonlocal truncated
        if len(fields) >= 4096 or depth > 32:
            truncated = True
            return
        entry = {'path': path, 'type': type(v).__name__}
        if isinstance(v, (str, bytes, list, dict)):
            entry['length'] = len(v)
        fields.append(entry)
        if leaf_key.casefold() in _STATUS_KEYS:
            item = {'path': path, 'type': type(v).__name__, 'value_saved_in_summary': False}
            if type(v) in (int, bool) or v is None:
                item.update(value=v, value_saved_in_summary=True)
            elif isinstance(v, str) and (v in _AUTH_VALUES or (v.isdecimal() and len(v) <= 12)):
                item.update(value=v, value_saved_in_summary=True)
            status_values.append(item)
        if isinstance(v, dict):
            for k, x in v.items():
                name = str(k)
                if '@' in name or len(name) > 128:
                    name = '<dynamic-key-' + hashlib.sha256(name.encode()).hexdigest()[:12] + '>'
                visit(x, path + '.' + name, name, depth + 1)
        elif isinstance(v, list):
            for i, x in enumerate(v):
                visit(x, path + '[' + str(i) + ']', '', depth + 1)
    visit(value, 'spd')
    return {'fields': fields, 'candidate_status_values': status_values, 'index_truncated': truncated}


def _decrypt(ciphertext, material):
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = hmac.new(material, b'extra data key:', hashlib.sha256).digest()
    iv = hmac.new(material, b'extra data iv:', hashlib.sha256).digest()[:16]
    decoder = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decoder.update(ciphertext) + decoder.finalize()
    unpad = padding.PKCS7(128).unpadder()
    plaintext = unpad.update(padded) + unpad.finalize()
    document, parser_variant = _parse_plaintext(plaintext)
    return plaintext, document, key, iv, parser_variant


def capture_verified_spd(srp, response, *, http=None, session_id=None,
                         init_i=None, init_sp=None, client_info=None, user_agent=None):
    location = os.environ.get('GSA_SPD_CAPTURE_DIR')
    if not location:
        return None
    proof = response.get('M2')
    if not isinstance(proof, bytes) or not srp.verify_M2(proof):
        return {'status': 'rejected_unverified_M2'}  # No files or secrets saved.
    ciphertext = response.get('spd')
    if not isinstance(ciphertext, bytes):
        return {'status': 'missing_spd'}
    folder = _reserve(Path(location))
    if folder is None:
        return {'status': 'capture_limit_reached'}
    sensitive = os.environ.get('GSA_SPD_SAVE_SENSITIVE') == '1'
    hook = sys.modules.get('sitecustomize')
    context = getattr(hook, '_full_context', None)
    status = response.get('Status') or {}
    report = {'status': 'decrypt_pending', 'record_id': folder.name,
              'http': http, 'au': status.get('au'), 'hsc': status.get('hsc'), 'ec': status.get('ec'),
              'init_i': init_i, 'init_sp': init_sp, 'client_info': client_info, 'user_agent': user_agent,
              'pid': os.getpid(), 'thread_id': threading.get_ident(), 'session_id': session_id,
              'account_tag': getattr(context, 'account_tag', None),
              'exchange_id': getattr(context, 'exchange_id', None),
              'M2_verified': True, 'ciphertext_bytes': len(ciphertext),
              'ciphertext_sha256': hashlib.sha256(ciphertext).hexdigest(),
              'sensitive_files_opted_in': sensitive,
              'password_saved': False, 'client_private_a_saved': False,
              'extra_network_requests': 0,
              'outer_wire_capture_directory': os.environ.get('GSA_FULL_CAPTURE_DIR')}
    session_key = bytes(getattr(srp, 'K', b''))
    premaster = bytes(getattr(srp, 'S_bytes', b''))
    materials = [('K_SHA256_S', session_key)]
    if premaster:
        materials += [('S_minimal', premaster), ('S_padded_256', premaster.rjust(256, b'\0'))]
    materials = [(name, key) for name, key in materials if key]
    secret_record = {'K': _json_value(session_key), 'S_minimal': _json_value(premaster),
                     'client_public_A': _json_value(bytes(getattr(srp, 'A_bytes', b''))),
                     'client_proof_M1': _json_value(bytes(getattr(srp, 'M1', b''))),
                     'expected_M2': _json_value(bytes(getattr(srp, 'M2_expected', b''))),
                     'received_M2': _json_value(proof)}
    if sensitive:
        _write(folder / 'spd.ciphertext.bin', ciphertext)
        _write(folder / 'response.parsed.plist', plistlib.dumps({'Response': response}, fmt=plistlib.FMT_BINARY))
    attempts = []
    decoded = None
    if not ciphertext or len(ciphertext) % 16 or len(ciphertext) > 2 * 1024 * 1024:
        report['status'] = 'invalid_ciphertext_size'
    else:
        seen = set()
        for name, material in materials:
            if material in seen:
                continue
            seen.add(material)
            try:
                decoded = _decrypt(ciphertext, material)
                report['selected_material'] = name
                attempts.append({'material': name, 'result': 'valid_plist'})
                break
            except Exception as error:
                attempts.append({'material': name, 'error_type': type(error).__name__})
        report['status'] = 'ok' if decoded is not None else 'decrypt_failed'
    report['attempts'] = attempts
    if decoded is not None:
        plaintext, document, aes_key, aes_iv, parser_variant = decoded
        field_index = _field_index(document)
        report.update(parser_variant=parser_variant, plaintext_bytes=len(plaintext),
                      plaintext_sha256=hashlib.sha256(plaintext).hexdigest(),
                      candidate_status_values=field_index['candidate_status_values'],
                      field_count=len(field_index['fields']), index_truncated=field_index['index_truncated'])
        _write(folder / 'fields.json', field_index)
        if sensitive:
            _write(folder / 'decrypted.original.bin', plaintext)
            _write(folder / 'decrypted.plist', plistlib.dumps(document, fmt=plistlib.FMT_BINARY, sort_keys=False))
            _write(folder / 'decrypted.json', _json_value(document))
            secret_record.update(selected_material=report['selected_material'],
                                 derived_aes_key=_json_value(aes_key), derived_aes_iv=_json_value(aes_iv))
    if sensitive:
        _write(folder / 'session_material.SENSITIVE.json', secret_record)
    # Final manifest marks a complete record; nothing from full plaintext goes to stdout.
    _write(folder / 'manifest.json', report)
    return {k: report[k] for k in ('status', 'record_id', 'selected_material',
            'candidate_status_values', 'field_count') if k in report}
