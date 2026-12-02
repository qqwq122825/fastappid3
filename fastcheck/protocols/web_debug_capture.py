"""Opt-in private Web response capture for calibration, never request payloads."""
from __future__ import annotations
import hashlib,hmac,json,os,secrets,threading,time
from pathlib import Path


def _write(path,body):
    raw=body if isinstance(body,bytes) else (json.dumps(body,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
    fd=os.open(str(path),os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,'wb') as f:f.write(raw)


def _save(context,url,result,full):
    import fcntl
    from . import idmsa
    root=Path(os.environ['GSA_WEB_CAPTURE_DIR']);root.mkdir(parents=True,exist_ok=True,mode=0o700);root.chmod(0o700)
    fd=os.open(str(root/'.capture.lock'),os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,'r+') as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        if len(list(root.glob('web-*')))>=128:return
        folder=root/('web-%s-%s-%s'%(time.time_ns(),os.getpid(),secrets.token_hex(5)));folder.mkdir(mode=0o700)
    code,processed,headers,error=result
    raw=full.get('raw',processed)
    parsed=None
    try:parsed=json.loads(raw)
    except (ValueError,UnicodeError):pass
    _write(folder/'response.original.body',raw)
    _write(folder/'response_headers.SENSITIVE.json',dict(headers))
    if parsed is not None:_write(folder/'response.json',parsed)
    auth=parsed.get('authType') if isinstance(parsed,dict) else None
    errors=parsed.get('serviceErrors') if isinstance(parsed,dict) else None
    metadata={'stage':'web_init' if url==idmsa.IDMSA_INIT else 'web_complete',
              'http':code,'authType':auth if auth in ('sa','non-sa','hsa','hsa2','dnu') else None,
              'authType_present':isinstance(parsed,dict) and 'authType' in parsed,
              'response_fields':sorted(parsed) if isinstance(parsed,dict) else None,
              'service_error_codes':[str(x.get('code')) for x in errors if isinstance(x,dict)] if isinstance(errors,list) else [],
              'account_tag':getattr(context,'web_account_tag',None),
              'web_request_group':getattr(context,'web_request_group',None),
              'pid':os.getpid(),'thread_id':threading.get_ident(),
              'body_source':'requests_full_content' if 'raw' in full else 'client_processed_body',
              'captured_bytes':len(raw),'client_processed_bytes':len(processed),
              'possible_truncation':False if 'raw' in full else len(processed)>=8192,
              'body_sha256':hashlib.sha256(raw).hexdigest(),
              'transport_error_type':error or None,'request_saved':False,
              'password_saved':False,'headers_are_sensitive':True}
    _write(folder/'manifest.json',metadata)


def install(context):
    from . import idmsa
    if getattr(idmsa,'_debug_capture_installed',False):return
    old_post=idmsa._Client.post;old_check=idmsa.check
    class ResponseProxy:
        def __init__(self,original,snapshot):self._original=original;self._snapshot=snapshot
        @property
        def content(self):
            value=self._original.content
            self._snapshot['raw']=value
            return value
        def __getattr__(self,name):return getattr(self._original,name)
    class SessionProxy:
        def __init__(self,original,snapshot):self._original=original;self._snapshot=snapshot
        def post(self,*args,**kwargs):return ResponseProxy(self._original.post(*args,**kwargs),self._snapshot)
        def __getattr__(self,name):return getattr(self._original,name)
    def capture_post(self,url,payload):
        if url not in (idmsa.IDMSA_INIT,idmsa.IDMSA_COMPLETE):return old_post(self,url,payload)
        snapshot={};session=self._sess
        if session is not None:self._sess=SessionProxy(session,snapshot)
        try:result=old_post(self,url,payload)
        finally:self._sess=session
        try:_save(context,url,result,snapshot)
        except Exception as error:os.write(2,('Web capture error: '+type(error).__name__+'\n').encode())
        return result
    def capture_check(email,*args,**kwargs):
        previous_tag=getattr(context,'web_account_tag',None);previous_group=getattr(context,'web_request_group',None)
        try:
            key=Path(os.environ['GSA_ACCOUNT_TAG_KEY']).read_bytes()
            context.web_account_tag=hmac.new(key,str(email).strip().casefold().encode(),hashlib.sha256).hexdigest()
        except Exception:context.web_account_tag=None
        context.web_request_group='%s-%s-%s'%(os.getpid(),threading.get_ident(),secrets.token_hex(6))
        try:return old_check(email,*args,**kwargs)
        finally:context.web_account_tag=previous_tag;context.web_request_group=previous_group
    idmsa._Client.post=capture_post;idmsa.check=capture_check;idmsa._debug_capture_installed=True
