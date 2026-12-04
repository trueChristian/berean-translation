"""Offline throughput, grouped provenance and unchanged-evidence regressions."""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from berean_translation import autonomous
from berean_translation.common import CheckpointError, ContractError, canonical, json_hash, loads
from berean_translation.config import Config
from berean_translation.engine import Engine
from support import A, B, drive, setup


class AutonomousThroughputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.config, self.state, self.source, self.provider,
         self.git, self.engine) = setup(self.root)
        self.config.runtime['autonomous_translation'].update(enabled=True, page_size=None,
                                                             max_active_tasks=None)
        self.config.runtime['automatic_new_translation'] = True
        self.engine.discover()

    def expand_source(self, count):
        prototype = self.source.articles[0]
        original = self.source.contents[prototype['html']['repository_path']]
        self.source.articles = []
        for number in range(count):
            identity = str(UUID(int=number + 1, version=4))
            item = copy.deepcopy(prototype)
            item.update(id=identity, sequence=number + 1)
            item['html']['repository_path'] = f'content/articles/{identity}.html'
            item['images'][0]['public_path'] = f'/images/articles/{identity}-1.jpg'
            self.source.articles.append(item)
            self.source.contents[item['html']['repository_path']] = original.replace(A, identity)
        self.source.rebuild()
        self.engine.discover()

    def request(self, selections):
        request = {'operation': 'automatic', 'autonomous': True,
                   'requested_by': 'owner-authorized-autonomous-archive', 'selections': selections}
        request['id'] = autonomous.request_identity(request)
        self.state.write(f'state/queue/{request["id"]}.json', request)
        return request

    def test_null_processing_limits_are_valid_and_negative_limits_are_rejected(self):
        runtime = self.state.read('config/runtime.json')
        runtime['autonomous_translation'].update(enabled=True, page_size=None, max_active_tasks=None)
        runtime.update(automatic_new_translation=True, max_batches_per_tick=None,
                       max_pending_campaigns_per_tick=None)
        self.state.write('config/runtime.json', runtime)
        Config(self.root)
        self.assertTrue(autonomous.has_capacity(self.config, 100000))
        runtime['max_batches_per_tick'] = 0
        self.state.write('config/runtime.json', runtime)
        with self.assertRaises(ContractError):
            Config(self.root)

    def test_six_hundred_pairs_use_two_real_batches_without_the_old_fifty_task_ceiling(self):
        self.expand_source(30)
        self.engine.tick()
        tasks = self.state.tasks()
        self.assertEqual(len(tasks), 600)
        self.assertEqual(len(self.state.campaigns()), 1)
        self.assertEqual(self.provider.create_calls, 2)
        self.assertEqual(sorted(len(batch['tasks']) for batch in self.state.batches()), [100, 500])
        requests = [loads(line) for batch in self.state.batches()
                    for line in self.state.path(f'state/batches/{batch["id"]}/input.jsonl').read_bytes().splitlines()]
        self.assertEqual({line['custom_id'] for line in requests}, {task['id'] + ':translate' for task in tasks})
        self.assertEqual(len(requests), 600)
        self.assertTrue(all(task['translation_attempts'] == 1 for task in tasks))
        autonomous.validate_history(self.config, self.state)

    def test_provider_submission_starts_before_the_next_campaign_is_admitted(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime['max_tasks_per_request'] = 1
        accepted = []
        original = autonomous.accept
        def observe(engine, request):
            if accepted:
                self.assertEqual(self.provider.create_calls, 1)
                self.assertEqual(self.state.batches()[0]['status'], 'submitted')
            campaign = original(engine, request)
            accepted.append(campaign['id'])
            return campaign
        with patch.object(autonomous, 'accept', side_effect=observe):
            self.engine.tick()
        self.assertEqual(len(accepted), 2)
        self.assertEqual(self.provider.create_calls, 2)

    def test_interleaved_submission_shares_one_finite_batch_limit_for_the_tick(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime.update(max_tasks_per_request=1, max_batches_per_tick=1)
        self.engine.tick()
        self.assertEqual(len(self.state.campaigns()), 2)
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(sorted(task['status'] for task in self.state.tasks()), ['in_batch', 'queued'])
        self.engine.tick(discover_source=False)
        self.assertEqual(self.provider.create_calls, 2)
        self.assertTrue(all(task['status'] == 'in_batch' for task in self.state.tasks()))

    def test_deadline_after_first_submission_defers_the_next_campaign(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime['max_tasks_per_request'] = 1
        available = True
        create = self.provider.create
        def finish_first(*args):
            nonlocal available
            remote = create(*args)
            available = False
            return remote
        with patch.object(self.provider, 'create', side_effect=finish_first):
            self.engine.tick(continue_work=lambda: available)
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(len(self.state.campaigns()), 1)
        self.assertEqual(self.state.batches()[0]['status'], 'submitted')
        self.assertEqual(len(self.state.tasks()), 1)
        self.assertEqual(len(list((self.root / 'state/queue').glob('*.json'))), 2)
        autonomous.validate_history(self.config, self.state)

    def test_queue_splits_by_technical_campaign_size_and_keeps_exact_pairs(self):
        self.expand_source(60)
        ids = autonomous.enqueue(self.engine)
        requests = [self.state.read(f'state/queue/{identity}.json') for identity in ids]
        self.assertEqual(sorted(len(autonomous.request_selections(request)) for request in requests), [200, 1000])
        pairs = [(spec['language'], spec['article_id']) for request in requests
                 for spec in autonomous.request_selections(request)]
        self.assertEqual(len(pairs), 1200)
        self.assertEqual(len(set(pairs)), 1200)
        self.assertEqual(autonomous.enqueue(self.engine), [])
        self.assertEqual(self.provider.create_calls, 0)

    def test_grouped_explicit_pairs_never_expand_to_a_cartesian_product(self):
        source = self.state.read('state/source.json')['articles']
        selections = [autonomous.selection(self.engine, 'afr', source[A])[0],
                      autonomous.selection(self.engine, 'deu', source[B])[0]]
        campaign = autonomous.accept(self.engine, self.request(selections))
        self.assertEqual({(task['language'], task['article_id']) for task in self.state.tasks()},
                         {('afr', A), ('deu', B)})
        self.assertEqual(len(campaign['initial_tasks']), 2)
        autonomous.validate_history(self.config, self.state)

    def test_one_admission_pass_validates_the_historical_ledger_once(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime['autonomous_translation']['page_size'] = 2
        autonomous.enqueue(self.engine)
        with patch.object(autonomous, 'ledger', wraps=autonomous.ledger) as checked:
            self.engine.accept_queue()
        self.assertEqual(checked.call_count, 1)
        self.assertEqual(len(self.state.tasks()), 2)
        self.assertEqual(sorted(c['automatic_allocation_index'] for c in self.state.campaigns()), [1, 2])
        autonomous.validate_history(self.config, self.state)

    def test_full_finite_capacity_does_not_scan_the_archive_again(self):
        self.config.runtime['autonomous_translation'].update(page_size=1, max_active_tasks=1)
        autonomous.enqueue(self.engine)
        self.engine.accept_queue()
        with patch.object(self.state, 'records', side_effect=AssertionError('unnecessary archive scan')):
            self.assertEqual(autonomous.enqueue(self.engine), [])

    def test_grouped_acceptance_resumes_after_checkpoint_without_duplicate_tasks_or_allocation(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        autonomous.enqueue(self.engine)
        checkpoint = self.engine.checkpoint
        def crash(message):
            checkpoint(message)
            if 'record full automatic stage estimates' in message:
                raise RuntimeError('stop after durable grouped acceptance')
        with patch.object(self.engine, 'checkpoint', side_effect=crash):
            with self.assertRaises(RuntimeError):
                self.engine.accept_queue()
        allocation = autonomous.ledger(self.state)['allocated_usd']
        self.assertEqual(self.state.tasks(), [])
        campaign = self.state.campaigns()[0]
        self.assertEqual(len(campaign['initial_tasks']), 2)
        autonomous.stage_accepted(self.engine, campaign)
        autonomous.stage_accepted(self.engine, self.state.campaigns()[0])
        self.assertEqual(len(self.state.tasks()), 2)
        self.assertEqual(autonomous.ledger(self.state)['allocated_usd'], allocation)
        self.assertTrue(all(len(record['history']) == 1 for record in self.state.records()))
        autonomous.validate_history(self.config, self.state)

    def test_checkpoint_rejection_stops_admission_before_reusing_an_allocation_index(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime['autonomous_translation']['page_size'] = 2
        autonomous.enqueue(self.engine)
        checkpoint = self.git.checkpoint
        def reject(message):
            if 'record full automatic stage estimates' in message:
                raise ContractError('fixture rejected conflicting checkpoint')
            checkpoint(message)
        with patch.object(self.git, 'checkpoint', side_effect=reject):
            with self.assertRaises(CheckpointError):
                self.engine.accept_queue()
        self.assertEqual([c['automatic_allocation_index'] for c in self.state.campaigns()], [1])
        self.assertEqual(self.provider.create_calls, 0)
        self.assertEqual(list((self.root / 'state/queue-errors').glob('*.json')), [])
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        for campaign in restarted.state.campaigns():
            if not campaign['automatic_acceptance_complete']:
                autonomous.stage_accepted(restarted, campaign)
        restarted.accept_queue()
        self.assertEqual(sorted(c['automatic_allocation_index'] for c in restarted.state.campaigns()), [1, 2])
        self.assertEqual(len(restarted.state.tasks()), 2)
        self.assertTrue(all(len(record['history']) == 1 for record in restarted.state.records()))
        self.assertEqual(self.provider.create_calls, 0)
        self.assertEqual(list((self.root / 'state/queue-errors').glob('*.json')), [])
        autonomous.validate_history(self.config, restarted.state)

    def test_one_invalid_pair_does_not_block_other_group_members(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        identity = autonomous.enqueue(self.engine)[0]
        request = self.state.read(f'state/queue/{identity}.json')
        plan = autonomous._plan_task
        def fail_one(engine, campaign_id, spec, *args):
            if spec['article_id'] == A:
                raise ContractError('fixture complete source exceeds model context')
            return plan(engine, campaign_id, spec, *args)
        with patch.object(autonomous, '_plan_task', side_effect=fail_one):
            campaign = autonomous.accept(self.engine, request)
        self.assertEqual([task['article_id'] for task in self.state.tasks()], [B])
        self.assertEqual(len(campaign['skipped']), 1)
        bad = next(spec for spec in request['selections'] if spec['article_id'] == A)
        self.assertIsNotNone(self.state.read('state/queue-errors/auto-' + json_hash(bad) + '.json'))
        self.assertEqual(autonomous.enqueue(self.engine), [])
        autonomous.validate_history(self.config, self.state)

    def test_unchanged_settlement_proof_is_reused_but_attempt_tampering_is_detected(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        drive(self.engine, self.provider, ticks=3)
        campaign = self.state.campaigns()[0]
        batches = [batch for batch in self.state.batches() if batch['campaign'] == campaign['id']]
        self.state._automatic_settlement_proofs = {}
        with patch.object(autonomous, '_settlement_proof', wraps=autonomous._settlement_proof) as rebuild:
            first = autonomous.settlement_proof(self.state, campaign, batches)
            self.assertIsNotNone(first)
            self.assertEqual(first, autonomous.settlement_proof(self.state, campaign, batches))
            self.assertEqual(rebuild.call_count, 1)
            task = self.state.tasks()[0]
            path = f'state/tasks/{task["id"]}/attempts/translate.json'
            attempt = self.state.read(path)
            attempt['response']['usage']['completion_tokens'] += 1
            self.state.write(path, attempt)
            changed = autonomous.settlement_proof(self.state, campaign, batches)
            self.assertEqual(rebuild.call_count, 2)
            self.assertNotEqual(first, changed)
        with self.assertRaises(ContractError):
            autonomous.validated_settlements(self.state, [campaign], batches)

    def test_legacy_singleton_frozen_history_remains_byte_identical(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime['autonomous_translation'].update(page_size=1, max_active_tasks=2)
        identity = autonomous.enqueue(self.engine)[0]
        request = self.state.read(f'state/queue/{identity}.json')
        self.assertIn('selection', request)
        campaign = autonomous.accept(self.engine, request)
        original = canonical(campaign)
        self.assertIn('initial_task', campaign)
        self.config.runtime['autonomous_translation'].update(page_size=None, max_active_tasks=None)
        autonomous.enqueue(self.engine)
        self.engine.accept_queue()
        self.assertEqual(canonical(self.state.read(f'state/campaigns/{identity}.json')), original)
        self.assertEqual(len(self.state.tasks()), 2)
        autonomous.validate_history(self.config, self.state)


if __name__ == '__main__':
    unittest.main()
