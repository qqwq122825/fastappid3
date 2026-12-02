"""Offline integrity/dependency/SPD/Web self-test; no account/network requests."""
from pathlib import Path
import hashlib,json,os,sys
root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
manifest=root/'PACKAGE_MANIFEST.txt'
if manifest.exists():
 count=0
 for line in manifest.read_text('utf-8').splitlines():
  sha,size,name=line.split(maxsplit=2);p=root/name
  assert p.is_file() and p.stat().st_size==int(size) and hashlib.sha256(p.read_bytes()).hexdigest()==sha, 'Integrity: '+name
  count+=1
 print('INTEGRITY=PASS; FILES='+str(count))
import aiohttp,gmpy2,psutil,requests,websockets,cryptography,cffi
from fastcheck.protocols.spd_capture import _decrypt
from fastcheck.protocols.spd_rules import inspect_verified_spd,resolve_spd_rule
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher,algorithms,modes
import hmac,plistlib
class SRP:
 K=b'OFFLINE_SYNTHETIC_KEY_NOT_A_REAL_ACCOUNT';S_bytes=b''
 def verify_M2(self,p):return p==b'OFFLINE_SYNTHETIC_SERVER_PROOF'
srp=SRP()
for ut in (1,2,4):
 doc={'ut':ut,'authmode':1,'additionalInfo':{'phoneNumbers':[{'type':'2fa'}]} if ut==4 else {}}
 plain=plistlib.dumps(doc);pad=padding.PKCS7(128).padder();data=pad.update(plain)+pad.finalize()
 key=hmac.new(srp.K,b'extra data key:',hashlib.sha256).digest();iv=hmac.new(srp.K,b'extra data iv:',hashlib.sha256).digest()[:16]
 enc=Cipher(algorithms.AES(key),modes.CBC(iv)).encryptor();blob=enc.update(data)+enc.finalize()
 facts=inspect_verified_spd(srp,{'M2':b'OFFLINE_SYNTHETIC_SERVER_PROOF','spd':blob})
 assert facts['ut']==ut and facts['authmode']==1
 rule=resolve_spd_rule('repair',facts);assert rule['override_status']==('need_2fa' if ut==4 else 'valid')
 assert inspect_verified_spd(srp,{'M2':b'WRONG','spd':blob})['status']=='unverified_M2'
import simple,web
assert web.APP_VERSION=='2026.12.03.8.27'
assert simple._OS=='Mac OS X;10.13.6;17G65'
assert simple._UA=='akd/1.0 CFNetwork/902.2 Darwin/17.7.0'
for au in ('secondaryAuth','repair'):
 assert not simple.needs_secondary_web_verification('valid',au,False,False,spd_decided=True)
 assert simple.needs_secondary_web_verification('valid',au,True,False,spd_decided=True)
assert simple.refine_repair_web_status('valid',{'status':'need_2fa'},required=True,web_status='need_2fa')=='need_2fa'
assert simple.refine_repair_web_status('need_2fa',{'status':'needs_setup','auth_type':'non-sa'},{'complete':{'auth_type':'non-sa','http':412}},required=True)=='valid'
from fastcheck.protocols.gsa_status import classify
assert classify(-100,'The account does not exist')[0]=='not_found'
assert classify(-100,'This account is locked for security reasons')[0]=='security_lock'
assert classify(-100,'Your password was entered incorrectly')[0]=='wrong_password'
assert not (root/'diagnostic').exists()
print('DEPENDENCIES=PASS; AES_SPD=PASS; M2_GUARD=PASS; UT1_UT2=valid; UT4_2FA=need_2fa')
print('UNCHECKED=no_web; CHECKED=secondaryAuth/repair_web; WEB_FINAL=PASS; FAILURE_REASONS=UNCHANGED')
from fastcheck.device_profiles import PROFILE_TEMPLATE_POOL,validate_template
catalog=PROFILE_TEMPLATE_POOL.describe()
assert catalog['template_count']==4 and catalog['versions']==['10.13.6']
for template in catalog['templates']:validate_template(template)
assert catalog['registered_identity_pool_separate'] and catalog['templates_reusable']
print('PROFILE_TEMPLATE_POOL=4; COMPONENT_MATCHES=PASS; REGISTERED_IDENTITY_POOL=SEPARATE')
print('VERSION='+web.APP_VERSION+'; NETWORK_REQUESTS=0; SELF_TEST=PASS')
