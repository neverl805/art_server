from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from app.services.monitor_service import MonitorService
from app.utils.log_parser import LogParser


class NativeLogContractTests(unittest.TestCase):
    def test_native_fields_queue_and_network_count_survive_indexing(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            service=MonitorService(nodes=(),monitor_database=root/'monitor.db',
                service_database=root/'unused.db',service_url='http://127.0.0.1:1')
            entries=[]
            started=datetime.now()
            dimensions={'profile_id':'m5-sg-base','profile_variant':'m5-sg-base',
                'locale':'zh-SG','timezone':'Asia/Singapore','safari_version':'27.0',
                'screen_width':1512,'screen_height':982,'viewport_width':1324,'viewport_height':825,
                'device_scale_factor':2.0,'hardware_concurrency':8,'platform':'MacIntel',
                'max_touch_points':0,'visible':False,'hcaptcha_version':'fixture-version',
                'vmdata_length':1800,'vmdata_slots':30,'n_length':9000,'request_type':'image_label_binary',
                'task_count':1,'proxy_country':'SG','proxy_timezone':'Asia/Singapore',
                'proxy_geo_source':'native_https_initial','proxy_asn':'64500',
                'locale_geo_match':True,'timezone_geo_match':True}
            trace={'attempt':1,'timing':{'total_ms':1200,'http_total_ms':100,
                'request_count':11,'http':[{'method':'POST','host':'api.hcaptcha.com',
                'path':'/getcaptcha/fixture','start_ms':500,'duration_ms':100,'status':200,'bytes':2048,'ok':True}]},
                'dimensions':dimensions}
            events=[('request_started',{'method':'POST','path':'/get_hcaptcha_key'}),
                ('solver_admitted',{'queue_ms':12.5}),('hcaptcha_trace',trace),
                ('solve_failed',{'host':'fixture.invalid','attempts':1,'elapsed':1.2,
                    'requests':11,'error':'interactive challenge required'})]
            for index,(event,data) in enumerate(events):
                entry=LogParser.parse_line(json.dumps({'ts':(started+timedelta(milliseconds=index)).isoformat(),
                    'event':event,'level':'INFO','request_id':'native-contract','session_id':'fixture',
                    'ip':'127.0.0.1','module':'fixture','data':data}))
                self.assertIsNotNone(entry);entries.append(entry)
            service.repository.insert_entries(entries,source='fixture',host='185')
            result=service.get_request_detail('native-contract')
            self.assertIsNotNone(result)
            self.assertEqual(result.upstream_requests,11)
            self.assertEqual(result.trace_metrics.queue_wait_ms,12.5)
            self.assertEqual(result.fingerprint.viewport_width,1324)
            self.assertEqual(result.fingerprint.n_length,9000)
            self.assertEqual(result.fingerprint.max_touch_points,0)
            self.assertIs(result.fingerprint.visible,False)
            self.assertIsNone(result.fingerprint.device_memory_gb)
            self.assertEqual(result.fingerprint.proxy_asn,'64500')
            self.assertEqual(result.spans[0].start_ms,500)
            self.assertEqual(result.spans[0].duration_ms,100)
            self.assertEqual(result.spans[0].response_bytes,2048)
            self.assertEqual(result.error,'interactive challenge required')

            # An interrupted worker has no measured count. Its terminal event must
            # neither erase an earlier measurement nor turn an unknown count into 0.
            for request_id, expected in (('native-contract', 11), ('unknown-count', None)):
                entry=LogParser.parse_line(json.dumps({'ts':datetime.now().isoformat(),
                    'event':'solve_failed','level':'ERROR','request_id':request_id,
                    'session_id':'fixture','ip':'127.0.0.1','module':'fixture',
                    'data':{'host':'fixture.invalid','elapsed':1.3,'requests':None,
                        'error':'worker interrupted'}}))
                service.repository.insert_entries([entry],source='fixture',host='185')
                result=service.get_request_detail(request_id)
                self.assertEqual(result.upstream_requests,expected)

    def test_non_dict_response_payload_body_does_not_crash_log_list_or_detail(self):
        from app.models.log import LogSearchParams

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            service=MonitorService(nodes=(),monitor_database=root/'monitor.db',
                service_database=root/'unused.db',service_url='http://127.0.0.1:1')
            now=datetime.now()
            entries=[]
            for idx,body in enumerate(('', 'method not allowed', None, ['unexpected'])):
                rid=f'non-dict-{idx}'
                events=[
                    ('request_started',{'method':'GET','path':'/get_hcaptcha_key'}),
                    ('response_payload',{'body':body,'status':405}),
                    ('request_completed',{'method':'GET','path':'/get_hcaptcha_key','status':405,'elapsed_ms':0.1}),
                ]
                for step,(event,data) in enumerate(events):
                    entry=LogParser.parse_line(json.dumps({'ts':(now+timedelta(milliseconds=idx*10+step)).isoformat(),
                        'event':event,'level':'INFO','request_id':rid,'session_id':'fixture',
                        'ip':'127.0.0.1','module':'hcaptcha_server','data':data}))
                    self.assertIsNotNone(entry);entries.append(entry)
            service.repository.insert_entries(entries,source='fixture',host='185')
            listed=service.search_requests(LogSearchParams(page=1,page_size=20))
            self.assertEqual(listed.total,4)
            self.assertEqual(len(listed.data),4)
            for row in listed.data:
                self.assertIsNone(row.failure)
            detail=service.get_request_detail('non-dict-0')
            self.assertIsNotNone(detail)
            self.assertIsNone(detail.failure)


if __name__=='__main__':unittest.main()
