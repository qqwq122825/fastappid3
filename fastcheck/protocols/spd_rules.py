"""Experimental SPD evidence rules; no network calls or persistent secrets."""
from __future__ import annotations


def inspect_verified_spd(srp, response):
    proof = response.get('M2')
    if not isinstance(proof, bytes) or not srp.verify_M2(proof):
        return {'status': 'unverified_M2'}
    blob = response.get('spd')
    if not isinstance(blob, bytes):
        return {'status': 'missing_spd'}
    if not blob or len(blob) % 16 or len(blob) > 2 * 1024 * 1024:
        return {'status': 'invalid_spd_size'}
    from .spd_capture import _decrypt
    k = bytes(getattr(srp, 'K', b''))
    s = bytes(getattr(srp, 'S_bytes', b''))
    materials = [('K_SHA256_S', k)]
    if s:
        materials += [('S_minimal', s), ('S_padded_256', s.rjust(256, b'\0'))]
    for name, material in materials:
        if not material:
            continue
        try:
            _, doc, _, _, _ = _decrypt(blob, material)
        except Exception:
            continue
        info = doc.get('additionalInfo')
        phones = info.get('phoneNumbers') if isinstance(info, dict) else None
        types = []
        if isinstance(phones, list):
            for phone in phones:
                purpose = phone.get('type') if isinstance(phone, dict) else None
                if isinstance(purpose, str):
                    purpose = purpose.strip().casefold()
                    types.append(purpose if purpose in ('2fa', 'sms', 'voice', 'trusted') else 'other')
        ut = doc.get('ut')
        mode = doc.get('authmode')
        return {'status': 'ok', 'ut': ut if type(ut) is int else None,
                'authmode': mode if type(mode) is int else None,
                'phone_2fa': '2fa' in types,
                'phone_types': sorted(set(types)),
                'phone_field_present': isinstance(phones, list),
                'selected_material': name}
    return {'status': 'decrypt_failed'}


def resolve_spd_rule(au, facts):
    """Return an explicit, conservative sample-derived decision, not a login token."""
    result = {'version': 'spd-ut-phone-v2-experimental', 'resolved': False,
              'decision': 'unknown', 'override_status': None,
              'account_two_factor_status': 'unknown'}
    if not isinstance(facts, dict) or facts.get('status') != 'ok':
        return result
    ut, mode = facts.get('ut'), facts.get('authmode')
    if type(ut) is not int or type(mode) is not int or mode != 1:
        return result
    auth = str(au or '').strip().casefold()
    phone_2fa = facts.get('phone_2fa') is True
    if ut == 4 and phone_2fa:
        result['account_two_factor_status'] = 'enabled'
        if not auth:
            result.update(resolved=True, decision='two_factor_enabled_no_current_challenge')
        elif auth in ('repair', 'trusteddevicesecondaryauth', 'secondaryauth', 'hsa', 'hsa2'):
            result.update(resolved=True, decision='two_factor', override_status='need_2fa',
                          reason='spd.ut=4; phone.type=2fa（实验规则）')
        return result
    # User-selected business rule: verified/decrypted ut=1 or 2, mode=1.
    # Raw au remains available; this is not a claim that MFA was disabled.
    if ut in (1, 2):
        result.update(resolved=True, decision='password_verified_setup', override_status='valid',
                      reason=f'spd.ut={ut}; authmode=1；密码正确（实验规则）')
    return result
