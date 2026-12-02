import unittest
from simple import request_device_metadata,compact_result_payload
class DeviceDisplay(unittest.TestCase):
 def test_real_request_versions(self):
  for model,version in [('MacBookPro15,1','14.4.1'),('MacBookPro9,1','10.13.6')]:
   actual=request_device_metadata({'X-MMe-Client-Info':f'<{model}> <Mac OS X;{version};BUILD> <com.apple.AuthKit/1>'})
   self.assertEqual({'device_model':model,'device_os_version':version},actual)
 def test_no_invention_and_header_alias(self):
  self.assertEqual({},request_device_metadata({}))
  self.assertEqual({},request_device_metadata({'X-MMe-Client-Info':'<img onerror=1> <Mac OS X;<script>;bad>'}))
  self.assertEqual('14.4.1',request_device_metadata({'X-Mme-Client-Info':'<Macmini9,1> <Mac OS X;14.4.1;23E224>'})['device_os_version'])
 def test_history_persistence(self):
  row=compact_result_payload({'status':'valid','device_model':'MacBookPro9,1','device_os_version':'10.13.6','stage':'complete','attempts':3},False)
  self.assertEqual('10.13.6',row['device_os_version']);self.assertEqual('complete',row['stage']);self.assertEqual(3,row['attempts'])
