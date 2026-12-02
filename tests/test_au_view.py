import unittest,concurrent.futures
from fastcheck.protocols import gsa_status as gs
from au_view import public_au_page
from simple import compact_result_payload
class AUViewTests(unittest.TestCase):
 def test_thread_local_observations(self):
  @gs._with_au_observations
  def observe(value):
   gs._observe_au({'Status':{'au':value}},'init');return {'stage':'init'}
  with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
   result=list(pool.map(observe,['AU_'+str(i) for i in range(40)]))
  self.assertEqual(['AU_'+str(i) for i in range(40)],[x['gsa_au'] for x in result])
 def test_missing_blank_literal_none(self):
  @gs._with_au_observations
  def observe(status):
   gs._observe_au({'Status':status},'complete');return {'stage':'complete'}
  self.assertEqual('missing',observe({})['gsa_au_state']);self.assertEqual('blank',observe({'au':''})['gsa_au_state']);self.assertEqual('present',observe({'au':'none'})['gsa_au_state'])
 def test_api_credentials_pruned(self):
  page=public_au_page({'rows':[{'email':'SECRET_EMAIL','password':'SECRET_PASSWORD','stage':'init','gsa_au_state':'present','gsa_au':'iForgotAppleIdLocked','gsa_au_events':[{'stage':'init','state':'present','au':'iForgotAppleIdLocked','password':'NESTED_SECRET'}]}]})
  text=str(page);self.assertNotIn('SECRET',text);self.assertEqual('iForgotAppleIdLocked',page['rows'][0]['gsa_au'])
 def test_old_unknown_not_guessed(self):
  row=public_au_page({'rows':[{'auth_type':'none'}]})['rows'][0];self.assertEqual('unknown',row['gsa_au_state'])
 def test_normal_history_bounded(self):
  row=compact_result_payload({'status':'valid','gsa_au_state':'missing','gsa_au':None,'gsa_au_events':[{'stage':'complete','state':'missing'}]*5},False)
  self.assertEqual(2,len(row['gsa_au_events']));self.assertEqual('missing',row['gsa_au_state'])
