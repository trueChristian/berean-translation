"""Local Git transport failures preserve durable provider checkpoints.

Only push responses are fault-injected. Checkpoints, commits, fetches and fresh
worker checkouts use a real temporary bare repository; provider calls are fake.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, redirect_stderr
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from berean_translation.common import CheckpointError
from berean_translation.config import Config
from berean_translation.engine import Engine
from berean_translation.gitstore import BOT_IDENTITY, GitStore
from berean_translation.source import SourceClient
from support import queue, setup


RESERVE = 'runtime: reserve task identities and record cost estimates before OpenAI submission'
INPUT = 'runtime: persist OpenAI input file before creating a batch'
INTENT = 'runtime: record batch submission intent before the billable request'
OUTCOME = 'runtime: persist OpenAI batch identity or uncertain-submission state'


class CheckpointTransportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.root = self.workspace / 'worker'
        self.root.mkdir()
        (self.config, self.state, self.source, self.provider,
         self.memory_git, self.engine) = setup(self.root)
        self.engine.discover()
        self.engine.accept_request(queue(self.state))
        self.state.derive(self.config)

        self.remote = self.workspace / 'origin.git'
        self.git_command('init', '--bare', str(self.remote), root=self.workspace)
        self.git_command('init', '-b', 'main')
        self.git_command('add', '-A')
        self.git_command(*BOT_IDENTITY, 'commit', '-m', 'Authorized offline fixture')
        self.git_command('remote', 'add', 'origin', str(self.remote))
        self.git_command('push', '-u', 'origin', 'main')
        self.git_command('symbolic-ref', 'HEAD', 'refs/heads/main', root=self.remote)
        self.store = GitStore(self.root, publish=True)
        self.engine.gitstore = self.store
        self.effects_at_push = []

    def git_command(self, *args, root=None):
        return subprocess.run(['git', '-C', str(root or self.root), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def remote_batch(self, identity):
        return json.loads(self.git_command(
            'show', f'main:state/batches/{identity}/batch.json', root=self.remote))

    @contextmanager
    def interrupted_pushes(self, messages, *, failures=2, lose_acknowledgment=False):
        attempts = Counter()
        original_git = self.store.git

        def interrupt(*args, **kwargs):
            if args and args[0] == 'push':
                self.assertEqual(args, ('push', 'origin', 'HEAD:refs/heads/main'))
                message = original_git('log', '-1', '--format=%s').stdout.strip()
                if message in messages:
                    attempts[message] += 1
                    self.effects_at_push.append((message, self.provider.upload_calls,
                                                 self.provider.create_calls))
                    if failures is None or attempts[message] <= failures:
                        if lose_acknowledgment:
                            original_git(*args, **kwargs)
                        return subprocess.CompletedProcess(
                            args, 1, '', 'error: RPC failed; HTTP 503\n'
                            'fatal: the remote end hung up unexpectedly\n')
            return original_git(*args, **kwargs)

        with patch.object(self.store, 'git', side_effect=interrupt), \
                patch('berean_translation.gitstore.time.sleep'), redirect_stderr(io.StringIO()):
            yield attempts

    def assert_single_reservation(self, batch):
        self.assertEqual(len(self.state.batches()), 1)
        campaign = self.state.read(f'state/campaigns/{batch["campaign"]}.json')
        self.assertEqual(campaign['reserved_usd'], batch['reserved_usd'])
        tasks = [self.state.read(f'state/tasks/{identity}/task.json') for identity in batch['tasks']]
        self.assertTrue(all(task['translation_attempts'] == 1 for task in tasks))
        self.assertTrue(all(task['batch'] == batch['id'] for task in tasks))

    def test_transient_pushes_at_all_provider_boundaries_do_not_repeat_paid_work(self):
        expected_effects = {RESERVE: (0, 0), INPUT: (1, 0), INTENT: (1, 0), OUTCOME: (1, 1)}
        with self.interrupted_pushes(expected_effects) as attempts:
            self.engine.prepare()
        self.assertEqual(dict(attempts), {message: 3 for message in expected_effects})
        for message, uploaded, created in self.effects_at_push:
            self.assertEqual((uploaded, created), expected_effects[message])
        batch, = self.state.batches()
        self.assert_single_reservation(batch)
        self.assertEqual(batch['status'], 'submitted')
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 1))
        self.assertEqual(self.remote_batch(batch['id']), batch)
        self.assertEqual(self.git_command('rev-parse', 'HEAD'),
                         self.git_command('rev-parse', 'main', root=self.remote))
        self.assertEqual(self.git_command('status', '--porcelain'), '')
        self.engine.collect()
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 1))

    def assert_exhausted_before_create(self, message, *, uploads, remote_input=False):
        with self.interrupted_pushes({message}, failures=None) as attempts:
            with self.assertRaises(CheckpointError):
                self.engine.prepare()
        self.assertEqual(attempts[message], 4)
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (uploads, 0))
        batch, = self.state.batches()
        self.assert_single_reservation(batch)
        if message == RESERVE:
            files = self.git_command('ls-tree', '-r', '--name-only', 'main', root=self.remote).splitlines()
            self.assertFalse(any(path.startswith('state/batches/') for path in files))
        else:
            saved = self.remote_batch(batch['id'])
            self.assertEqual(saved['status'], 'prepared')
            self.assertEqual(bool(saved['input_file_id']), remote_input)
            self.assertIsNone(saved['remote_id'])
            self.assertNotIn('submission_started_at', saved)
        self.assertNotEqual(self.git_command('rev-parse', 'HEAD'),
                            self.git_command('rev-parse', 'main', root=self.remote))

    def test_exhausted_reservation_push_prevents_upload_and_create(self):
        self.assert_exhausted_before_create(RESERVE, uploads=0)

    def test_exhausted_input_checkpoint_prevents_billable_create(self):
        self.assert_exhausted_before_create(INPUT, uploads=1)

    def test_exhausted_intent_checkpoint_prevents_billable_create(self):
        self.assert_exhausted_before_create(INTENT, uploads=1, remote_input=True)

    def test_exhausted_outcome_stops_next_batch_and_fresh_worker_reconciles_existing_create(self):
        self.config.runtime['max_batch_requests'] = 1
        with self.interrupted_pushes({OUTCOME}, failures=None) as attempts:
            with self.assertRaises(CheckpointError):
                self.engine.prepare()
        self.assertEqual(attempts[OUTCOME], 4)
        batch, = self.state.batches()
        self.assert_single_reservation(batch)
        self.assertEqual(batch['status'], 'submitted')
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 1))
        saved = self.remote_batch(batch['id'])
        self.assertEqual(saved['status'], 'submitting')
        self.assertIsNone(saved['remote_id'])
        self.assertEqual(sum(task['status'] == 'queued' for task in self.state.tasks()), 1)

        # The fresh runner has only the pushed intent. It must locate the known
        # provider batch, not replay creation or invent a new reservation.
        restarted_root = self.workspace / 'restarted'
        self.git_command('clone', str(self.remote), str(restarted_root), root=self.workspace)
        config = Config(restarted_root)
        restarted = Engine(config, SourceClient(config, fetch=self.source.fetch),
                           self.provider, GitStore(restarted_root, publish=True))
        with patch.object(self.provider, 'find', wraps=self.provider.find) as reconcile:
            restarted.collect()
        reconcile.assert_called_once_with(batch['id'])
        recovered, = restarted.state.batches()
        self.assertEqual(recovered['id'], batch['id'])
        self.assertEqual(recovered['remote_id'], batch['remote_id'])
        self.assertEqual(recovered['input_file_id'], batch['input_file_id'])
        self.assertEqual(recovered['payload_sha256'], batch['payload_sha256'])
        self.assertEqual(recovered['reserved_usd'], batch['reserved_usd'])
        self.assertEqual(recovered['status'], 'submitted')
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 1))
        self.assertEqual(self.remote_batch(batch['id']), recovered)

    def test_lost_push_acknowledgment_confirms_remote_identity_without_repeating_create(self):
        with self.interrupted_pushes({OUTCOME}, failures=1, lose_acknowledgment=True) as attempts:
            self.engine.prepare()
        self.assertEqual(attempts[OUTCOME], 1)
        batch, = self.state.batches()
        self.assert_single_reservation(batch)
        self.assertEqual(self.remote_batch(batch['id']), batch)
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 1))


if __name__ == '__main__':
    unittest.main()
