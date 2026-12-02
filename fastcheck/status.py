"""Mutually exclusive result counts and a one-second terminal status panel."""
from difflib import SequenceMatcher
from functools import lru_cache
import shutil
import sys
import time
import unicodedata


_APPLE_REASON_BUCKETS = (
    ('this action could not be completed due to possible environment', 'timeout'),
    ('unable to sign you in to your apple account. try again later', 'timeout'),
    ('this request could not be completed because of a server error', 'timeout'),
    ('this action cannot be completed', 'timeout'),
    ('this action could not be completed. try again', 'timeout'),
    ('the request cannot be processed at this time. please try again later', 'timeout'),
    ('we cannot process your request, please try again later', 'timeout'),
    ('this apple account has been locked for security reasons', 'locked'),
    ('this apple account has been locked', 'locked'),
    ('enter the correct password for this apple account', 'wrong_password'),
    ('this apple account is not active', 'not_active'),
    ('your account information was entered incorrectly', 'not_found'),
    ('the account does not exist', 'not_found'),
)

ACCOUNT_INFORMATION_INCORRECT = 'your account information was entered incorrectly'


def _normalized_apple_reason(*values):
    """Normalize Apple prose without changing the raw reason we persist."""
    text = ' '.join(str(value).strip() for value in values if value)
    return ' '.join(unicodedata.normalize('NFKC', text).split()).casefold()


def _apple_reason_matches(text, phrase, threshold=0.90):
    if phrase in text:
        return True
    # Apple reasons start the field; compare the phrase-sized prefix so an
    # official help suffix (for example iForgot) cannot dilute similarity.
    candidate = text[:len(phrase)]
    return bool(candidate and SequenceMatcher(
        None, phrase, candidate, autojunk=False).ratio() >= threshold)


@lru_cache(maxsize=512)
def _cached_apple_reason_bucket(text):
    """Classify one normalized Apple reason without repeating fuzzy work.

    Official messages are stable and repeat across many accounts.  Check all
    exact phrases first so a common reason near the end of the table does not
    pay for several SequenceMatcher calls.  Only genuinely unknown/changed
    prose reaches the fuzzy fallback, and that result is cached too.
    """
    for phrase, bucket in _APPLE_REASON_BUCKETS:
        if phrase in text:
            return bucket
    for phrase, bucket in _APPLE_REASON_BUCKETS:
        if _apple_reason_matches(text, phrase):
            return bucket
    return None


def verified_spd_bucket(result):
    """Only authenticated, decrypted and resolved SPD can outrank prose."""
    if result.get('web_status') not in (None, ''):
        return None  # An executed Web review owns the final result.
    if result.get('password_verified') is not True or result.get('gsa_spd_decided') is not True:
        return None
    facts, rule = result.get('spd_facts'), result.get('spd_rule')
    if not isinstance(facts, dict) or facts.get('status') != 'ok':
        return None
    if not isinstance(rule, dict) or rule.get('resolved') is not True:
        return None
    verdict = rule.get('override_status')
    return verdict if verdict in ('valid', 'need_2fa') else None


def explicit_au_bucket(result):
    """Only the confirmed iForgotAppleIdLocked enum directly maps to locked."""
    if result.get('web_status') not in (None, ''):
        return None
    au = result.get('gsa_au')
    if result.get('gsa_au_state') == 'present' and isinstance(au, str) and au.strip() == 'iForgotAppleIdLocked':
        return 'locked'
    return None


def apple_reason_bucket(result):
    """Classify only explicit English account reasons returned by Apple."""
    values = (result.get('apple_message'), result.get('reason'), result.get('detail'))
    for value in values:
        if not value:
            continue
        bucket = _cached_apple_reason_bucket(_normalized_apple_reason(value))
        if bucket:
            return bucket
    return None


def account_information_incorrect(result):
    """This Apple reason is retryable until the caller exhausts its attempts."""
    if verified_spd_bucket(result) is not None or explicit_au_bucket(result) is not None:
        return False
    values = (result.get('apple_message'), result.get('reason'), result.get('detail'))
    return any(ACCOUNT_INFORMATION_INCORRECT in _normalized_apple_reason(value)
               for value in values if value)


def result_bucket(result):
    spd_bucket = verified_spd_bucket(result)
    if spd_bucket is not None:
        return spd_bucket
    # A complete/-20970 result is only promoted here after its normal retry
    # budget has been exhausted.  Keep it separate even if that ambiguous
    # response also happened to carry an AU field.
    status = result.get('status')
    if (status == 'suspicious'
            or result.get('retry_exhausted') == 'complete_ec_-20970'):
        return 'suspicious'
    au_bucket = explicit_au_bucket(result)
    if au_bucket is not None:
        return au_bucket
    try:
        apple_ec = int(result.get('apple_ec'))
    except (TypeError, ValueError):
        apple_ec = None
    if result.get('retry_exhausted') == 'account_information_incorrect':
        return 'not_found'
    if result.get('kind') == 'timeout' or status == 'timeout':
        return 'timeout'
    # 请求没有拿到任何 HTTP 响应时，协议层统一记录 http=0。它不是业务
    # 返回，也不应该落入“其他未验证”；按用户可理解的口径归为超时。
    try:
        explicit_http = (int(result['http']) if 'http' in result
                         and result.get('http') is not None else None)
    except (TypeError, ValueError):
        explicit_http = None
    if explicit_http == 0:
        return 'timeout'
    # HTTP 503 is a transient Apple/service-chain failure.  It already enters
    # the retry + proxy-rotation path; keep the exhausted result in the same
    # user-facing "timeout" bucket instead of leaking it into "other".
    if explicit_http == 503:
        return 'timeout'
    # 账号业务分类以 Apple 返回的英文原因为准，不用可复用于多种
    # 原因的 ec 错误码猜测账号状态。-22421 仅是设备环境异常的重试信号。
    reason_bucket = apple_reason_bucket(result)
    if reason_bucket:
        return reason_bucket
    if apple_ec in (-22421, -22410, -332000, -33200, -3000303):
        return 'timeout'
    if status == 'not_active':
        return 'not_active'
    if status == 'need_2fa':
        # secondaryAuth is only a GSA intermediate result. It must complete
        # the independent Web verification before it can become valid.
        return 'need_2fa'
    if status == 'valid' or (status == 'needs_setup' and result.get('password_verified') is True):
        return 'valid'
    return 'undetermined'


def snapshot(total, results, active=0):
    counts = {key: 0 for key in ('valid','wrong_password','need_2fa','locked','not_active','suspicious','timeout','not_found','undetermined')}
    processed = 0
    for result in results.values():
        if result.get('attempts', 1) <= 0 or result.get('status') == 'not_started':
            continue
        processed += 1
        counts[result_bucket(result)] += 1
    return dict(counts, total=total, processed=processed, remaining=max(0,total-processed), active=active)


def status_tokens(counts, elapsed, phase, devices=None):
    seconds = max(0,int(elapsed))
    duration = f'{seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}'
    speed = round(counts['processed']*3600/elapsed) if elapsed>0 else 0
    tokens = [f'[{phase}]',f'总数:{counts["total"]}',f'已运行:{counts["processed"]}',
              f'剩余:{counts["remaining"]}',f'运行中:{counts["active"]}',
              f'密码正确:{counts["valid"]}',f'密码错误:{counts["wrong_password"]}',
              f'双重:{counts["need_2fa"]}',f'锁定:{counts["locked"]}',
              f'未激活:{counts["not_active"]}',
              f'可疑:{counts["suspicious"]}',
              f'请重试:{counts["timeout"]}',
              f'不存在:{counts["not_found"]}',
              f'其他错误:{counts["undetermined"]}',
              f'用时:{duration}',f'速度:{speed}/时']
    if devices is not None:
        if isinstance(devices,dict):
            tokens.extend((f'就绪设备:{devices["ready"]}/{devices["total"]}',
                           f'空闲设备:{devices["idle"]}',f'休息设备:{devices["resting"]}'))
        else:
            tokens.append(f'设备:{devices}')
    return tokens


def wrap_tokens(tokens, width):
    lines, current, used = [], [], 0
    for token in tokens:
        size = sum(2 if unicodedata.east_asian_width(c) in ('W','F') else 1 for c in token)
        if current and used+1+size > width:
            lines.append(' '.join(current))
            current, used = [], 0
        used += size+(1 if current else 0)
        current.append(token)
    if current:
        lines.append(' '.join(current))
    return lines


class StatusPanel:
    def __init__(self, stream=None, clock=time.monotonic):
        self.stream = stream if stream is not None else sys.stdout
        self.clock = clock
        self.last = None
        self.previous_rows = 0

    def update(self, counts, elapsed, phase, *, devices=None, final=False):
        now = self.clock()
        if not final and self.last is not None and now-self.last < 1:
            return False
        tokens = status_tokens(counts,elapsed,phase,devices)
        if self.stream.isatty():
            width = max(20,shutil.get_terminal_size((120,24)).columns-1)
            lines = wrap_tokens(tokens,width)
            if self.previous_rows:
                self.stream.write('\r')
                for _ in range(self.previous_rows-1):
                    self.stream.write('\x1b[2K\x1b[1A\r')
                self.stream.write('\x1b[2K\r')
            self.stream.write('\n'.join(lines))
            self.previous_rows = len(lines)
            if final:
                self.stream.write('\n')
                self.previous_rows = 0
        else:
            self.stream.write(' '.join(tokens)+'\n')
        self.stream.flush()
        self.last = now
        return True
