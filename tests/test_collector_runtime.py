"""Production-scale scheduling regressions with offline provider fixtures."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from berean_translation import autonomous
from berean_translation.common import json_hash
from berean_translation.requests import build_request
from berean_translation.validation import validate_repository
from support import queue, setup


class CollectorRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        (self.config, self.state, self.source, self.provider,
         self.git, self.engine) = setup(Path(temporary.name))
        self.engine.discover()

    def queue_existing(self, **kwargs):
        queue(self.state, **kwargs)
        self.engine.accept_queue()

    def test_expired_processing_does_not_start_archive_maintenance_or_preparation(self):
        self.queue_existing()
        with patch.object(self.engine.state, 'tasks', side_effect=AssertionError('Expired scan')), \
                patch.object(self.engine.state, 'batches', side_effect=AssertionError('Expired scan')), \
                patch.object(self.engine.state, 'campaigns', side_effect=AssertionError('Expired scan')):
            self.engine.retire_legacy_unsubmitted(continue_work=lambda: False)
            self.assertEqual(self.engine.collect(continue_work=lambda: False), 0)
            self.assertEqual(self.engine.prepare(continue_work=lambda: False), 0)
        self.assertEqual(self.provider.create_calls, 0)

    def test_retirement_reads_each_referenced_campaign_once_for_all_its_tasks(self):
        self.queue_existing(languages=','.join(self.config.languages))
        tasks = self.state.tasks()
        self.assertGreater(len(tasks), 20)
        before = json_hash(tasks)
        campaign_paths = {f'state/campaigns/{task["campaign"]}.json' for task in tasks}
        with patch.object(self.engine.state, 'read', wraps=self.engine.state.read) as read:
            self.engine.retire_legacy_unsubmitted()
        reads = [call.args[0] for call in read.call_args_list if call.args[0] in campaign_paths]
        self.assertCountEqual(reads, campaign_paths)
        self.assertEqual(json_hash(self.state.tasks()), before)
        self.assertEqual(self.provider.create_calls, 0)

    def test_retirement_policy_cache_is_discarded_between_passes(self):
        self.queue_existing()
        self.engine.retire_legacy_unsubmitted()
        self.assertTrue(all(task['status'] == 'queued' for task in self.state.tasks()))
        campaign, = self.state.campaigns()
        campaign['prompt_version'] = '1.0.0'
        self.state.save_campaign(campaign)
        self.engine.retire_legacy_unsubmitted()
        self.assertTrue(all(task['status'] == 'not_ready' and task['failure_kind'] == 'policy_retired'
                            for task in self.state.tasks()))
        self.assertEqual(self.provider.create_calls, 0)

    def test_existing_queue_submits_before_an_archive_scan_consumes_the_window(self):
        self.queue_existing()
        available = True

        def slow_enqueue(engine, **kwargs):
            nonlocal available
            self.assertEqual(self.provider.create_calls, 1)
            self.assertEqual(self.state.batches()[0]['status'], 'submitted')
            available = False
            return []

        with patch.object(autonomous, 'enqueue', side_effect=slow_enqueue):
            self.engine.tick(discover_source=False, continue_work=lambda: available)
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(validate_repository(self.config)['tasks'], 2)

    def test_first_payload_does_not_check_every_other_queued_publication(self):
        self.queue_existing()
        self.config.runtime['max_batch_requests'] = 1
        available = True
        create = self.provider.create

        def create_then_expire(*args):
            nonlocal available
            remote = create(*args)
            available = False
            return remote

        with patch.object(self.provider, 'create', side_effect=create_then_expire), \
                patch.object(self.engine, 'human_protected', wraps=self.engine.human_protected) as protected:
            self.engine.prepare(continue_work=lambda: available)
        self.assertEqual(self.provider.create_calls, 1)
        submitted, = self.state.batches()
        task = self.state.read(f'state/tasks/{submitted["tasks"][0]}/task.json')
        self.assertEqual({call.args for call in protected.call_args_list},
                         {(task['language'], task['article_id'])})
        queued, = [item for item in self.state.tasks() if item['status'] == 'queued']
        self.assertEqual(queued['translation_attempts'], 0)
        validate_repository(self.config)

    def test_expiry_while_building_payload_preserves_prepared_requests_for_resume(self):
        self.queue_existing()
        available = True

        def build_then_expire(*args, **kwargs):
            nonlocal available
            request = build_request(*args, **kwargs)
            available = False
            return request

        with patch('berean_translation.engine.build_request', side_effect=build_then_expire):
            self.engine.prepare(continue_work=lambda: available)
        prepared, = self.state.batches()
        self.assertEqual(prepared['status'], 'prepared')
        self.assertEqual(len(prepared['tasks']), 1)
        self.assertEqual(self.provider.upload_calls, 0)
        self.assertEqual(self.provider.create_calls, 0)
        payload_path = self.state.path(f'state/batches/{prepared["id"]}/input.jsonl')
        payload = payload_path.read_bytes()
        self.engine.tick(discover_source=False)
        self.assertEqual(self.provider.create_calls, 2)
        self.assertEqual(payload_path.read_bytes(), payload)
        self.assertTrue(all(task['translation_attempts'] == 1 for task in self.state.tasks()))
        validate_repository(self.config)

    def test_finalization_does_not_replace_unchanged_campaign_files(self):
        self.queue_existing()
        self.engine.tick(discover_source=False)
        campaign, = self.state.campaigns()
        path = self.state.path(f'state/campaigns/{campaign["id"]}.json')
        before = path.stat()
        self.engine.finalize()
        after = path.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns, before.st_ctime_ns),
                         (after.st_ino, after.st_mtime_ns, after.st_ctime_ns))
        validate_repository(self.config)


if __name__ == '__main__':
    unittest.main()
