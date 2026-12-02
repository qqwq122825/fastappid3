import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import web
from gsanode.byte_range_source import line_start_offset, plan_byte_shards
from simple import DelayedRetryQueue


class V818StartLineTests(unittest.TestCase):
    def test_mixed_newlines_find_exact_one_based_start(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'accounts.txt'
            path.write_bytes(b'a\r\nb\nc\rd----p\n')
            self.assertEqual(0, line_start_offset(path, 1, chunk_bytes=3))
            self.assertEqual(3, line_start_offset(path, 2, chunk_bytes=3))
            self.assertEqual(5, line_start_offset(path, 3, chunk_bytes=3))
            self.assertEqual(7, line_start_offset(path, 4, chunk_bytes=3))
            self.assertEqual(path.stat().st_size,
                             line_start_offset(path, 999, chunk_bytes=3))
            plan = plan_byte_shards(path, processes=2,
                                    total_concurrency=4, range_start=5)
            self.assertEqual(5, plan.shards[0].range_start)
            self.assertEqual(path.stat().st_size, plan.shards[-1].range_end)


class V818PauseTests(unittest.TestCase):
    def test_pause_drops_ready_but_keeps_owned_record(self):
        queue = DelayedRetryQueue(iter([(i,) for i in range(30)]),
                                  ready_max=20, max_records=30)
        deadline = time.time() + 2
        while queue.snapshot()['ready'] < 2 and time.time() < deadline:
            time.sleep(.01)
        task, _, _ = queue.take()
        self.assertIsNotNone(task)
        ticket = queue.terminal_ticket()
        queue._thread_ticket.value = ticket
        self.assertEqual(1, queue.request_pause())
        snapshot = queue.snapshot()
        self.assertTrue(snapshot['paused'])
        self.assertEqual(0, snapshot['ready'])
        self.assertEqual(1, snapshot['inflight'])
        self.assertIsNone(queue.take()[0])
        queue.complete_tickets([ticket])
        self.assertTrue(queue.finished())

    def test_web_pause_creates_cooperative_request(self):
        with tempfile.TemporaryDirectory() as directory:
            pause_file = os.path.join(directory, 'task.pause-request')
            live = os.path.join(directory, 'live.json')
            Path(live).write_text(json.dumps({'running': True}), encoding='utf-8')
            record = {'pid': 1, 'pgid': 1, 'byte_stream': True,
                      'pause_file': pause_file, 'task_id': 'run-123',
                      'run_out': os.path.join(directory, 'run-123.jsonl')}
            with patch.object(web, '_active_task_record', return_value=record), \
                 patch.object(web, 'LIVE', live), \
                 patch.object(web, '_read_task_history_record', return_value=None):
                result = web.pause_job()
            self.assertTrue(result['ok'])
            request = json.loads(Path(pause_file).read_text(encoding='utf-8'))
            self.assertEqual('drain_inflight', request['mode'])
            state = json.loads(Path(live).read_text(encoding='utf-8'))
            self.assertTrue(state['pause_requested'])
            self.assertEqual('pausing', state['status'])


if __name__ == '__main__':
    unittest.main()
