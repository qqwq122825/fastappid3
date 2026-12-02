from pathlib import Path
import base64,json,tempfile,threading,concurrent.futures,subprocess,sys,unittest
from unittest.mock import patch
from fastcheck.device_profiles import (PROFILE_TEMPLATE_POOL,assign_device_profile,
 apply_profile_headers,validate_template,ProfileError)
from fastcheck.devices import DevicePool
import simple

class FakePool:
 def __init__(self,root,state='missing'):self.root=Path(root);self.state=state
 def slot_directory(self,slot):return self.root/str(slot)
 def inspect(self,slot):return {'state':self.state}

class ProfileTemplateTests(unittest.TestCase):
 def test_six_complete_templates_and_validation(self):
  info=PROFILE_TEMPLATE_POOL.describe();self.assertEqual(4,info['template_count']);self.assertEqual(['10.13.6'],info['versions'])
  for item in info['templates']:self.assertEqual(item,validate_template(item))
  bad=dict(info['templates'][0],user_agent='wrong Darwin/0');self.assertRaises(ProfileError,validate_template,bad)
  a=PROFILE_TEMPLATE_POOL.sample();a['model']='MUTATED';self.assertNotIn('MUTATED',{x['model'] for x in PROFILE_TEMPLATE_POOL.describe()['templates']})
 def test_pinned_legacy_and_registered_missing(self):
  with tempfile.TemporaryDirectory() as td:
   pool=FakePool(td);first=assign_device_profile(pool,1);p=pool.slot_directory(1)/'device-profile.json';before=p.read_bytes();self.assertEqual(first,assign_device_profile(pool,1));self.assertEqual(before,p.read_bytes())
   legacy={'model':'MacBookPro9,1','client_info':'<MacBookPro9,1> <Mac OS X;10.13.6;17G65> <com.apple.AuthKit/1>','user_agent':'LEGACY_FIXED_UA'};p.write_text(json.dumps(legacy));before=p.read_bytes();pool.state='ready';self.assertEqual(legacy,assign_device_profile(pool,1));self.assertEqual(before,p.read_bytes())
   for state in ('ready','pending','invalid'):
    pool.state=state
    with self.assertRaises(ProfileError):assign_device_profile(pool,2)
    self.assertFalse((pool.slot_directory(2)/'device-profile.json').exists())
 def test_atomic_thread_assignment(self):
  with tempfile.TemporaryDirectory() as td:
   pool=FakePool(td)
   with patch.object(PROFILE_TEMPLATE_POOL,'sample',wraps=PROFILE_TEMPLATE_POOL.sample) as choose:
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as executor:values=list(executor.map(lambda _:assign_device_profile(pool,1),range(48)))
    self.assertEqual(1,choose.call_count)
   self.assertTrue(all(x==values[0] for x in values));self.assertEqual(values[0],json.loads((pool.slot_directory(1)/'device-profile.json').read_text()))
 def test_process_safe_assignment(self):
  with tempfile.TemporaryDirectory() as td:
   program="from pathlib import Path;import sys,json;sys.path.insert(0,sys.argv[1]);from fastcheck.device_profiles import assign_device_profile;P=type('P',(),{'slot_directory':lambda self,n:Path(sys.argv[2])/str(n),'inspect':lambda self,n:{'state':'missing'}});print(json.dumps(assign_device_profile(P(),1),sort_keys=True))"
   root=str(Path(__file__).resolve().parents[1]);processes=[subprocess.Popen([sys.executable,'-c',program,root,td],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(6)];answers=[]
   for process in processes:
    out,err=process.communicate(timeout=30);self.assertEqual(0,process.returncode,err);answers.append(json.loads(out))
   self.assertTrue(all(x==answers[0] for x in answers))
 def test_request_headers_are_exact_pinned_pair(self):
  p=PROFILE_TEMPLATE_POOL.sample();raw={'User-Agent':'PROVIDER_OTHER_VERSION','X-Apple-I-MD':'SYNTHETIC_NOT_REAL'};result=apply_profile_headers(raw,p);self.assertEqual(p['user_agent'],result['User-Agent']);self.assertEqual(p['client_info'],result['X-MMe-Client-Info']);self.assertEqual('PROVIDER_OTHER_VERSION',raw['User-Agent']);self.assertEqual(raw['X-Apple-I-MD'],result['X-Apple-I-MD'])
 def test_real_registered_pool_bridge_without_network(self):
  with tempfile.TemporaryDirectory() as td:
   calls=[]
   class FakeClient:
    def __init__(self,origin,store,client_info,**kw):self.store=store;self.info=client_info;calls.append(dict(client_info))
    def headers(self):
     self.store.save({'identifier':base64.b64encode(b'0'*16).decode(),'adi_pb':base64.b64encode(b'SYNTHETIC_LOCAL_ONLY').decode()});return {'User-Agent':'PROVIDER_OTHER_VERSION'}
    def close(self):pass
   pool=DevicePool(td,'https://fixture.invalid',client_factory=FakeClient);pool.configure_worker_slots([],new_slot_start=1);lease=pool.reserve_new_worker_slot();slot=lease.slot
   with patch.object(PROFILE_TEMPLATE_POOL,'sample',wraps=PROFILE_TEMPLATE_POOL.sample) as choose:
    profile=simple.device_profile(pool,slot);info=simple._shared_device_info(pool,profile,{},threading.Lock(),1)
    with patch('fastcheck.protocols.gsa_status._build_cpd',return_value={}):pool.fetch_headers(slot,info,1,registered=False)
    self.assertEqual('ready',pool.inspect(slot)['state']);pool.mark_worker_slot_ready(slot);lease.close();reused=pool.acquire_ready_worker_slot();self.assertEqual(slot,reused.slot);again=simple.device_profile(pool,slot);reused.close();self.assertEqual(profile,again);self.assertEqual(1,choose.call_count)
   self.assertEqual([{'client_info':profile['client_info'],'user_agent':profile['user_agent']}],calls)
