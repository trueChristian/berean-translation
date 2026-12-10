"""Offline paid-submission boundaries for the shared monthly allowance.

The provider returns artificial articles and reviews; these tests establish
accounting and lifecycle behavior, not real translation quality.
"""
from __future__ import annotations

from calendar import monthrange
from contextlib import ExitStack, contextmanager
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from berean_translation import autonomous, monthly_budget
from berean_translation.common import CheckpointError, ContractError, loads
from berean_translation.engine import Engine
from berean_translation.requests import build_request
from berean_translation.scheduler import work_reason
from berean_translation.validation import validate_repository
from support import A, queue, setup


class MonthlyBudgetIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture()

    def fixture(self, articles=1):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.config, self.state, self.source, self.provider,
         self.git, self.engine) = setup(self.root, review_contract_version=2)
        self.config.runtime['monthly_budget_usd'] = None
        self.config.runtime['batch_submission_interval_seconds'] = 0
        self.source.articles = self.source.articles[:articles]
        self.source.rebuild()
        self.engine.discover()
        self.at = datetime(2026, 12, 1, tzinfo=timezone.utc)

    @contextmanager
    def clock(self):
        with ExitStack() as stack:
            for module in ('engine', 'monthly_budget', 'attempts', 'submission_pacing'):
                stack.enter_context(patch(f'berean_translation.{module}.now',
                                          side_effect=lambda: self.at.isoformat()))
            yield

    def enable(self):
        self.config.runtime['monthly_budget_usd'] = 120

    def accept(self, identity='first', **changes):
        with self.clock():
            return self.engine.accept_request(queue(self.state, identity, **changes))

    def task(self, campaign='first'):
        return next(task for task in self.state.tasks() if task['campaign'] == campaign)

    def batch(self, campaign='first', stage='translate'):
        return next(batch for batch in self.state.batches()
                    if batch['campaign'] == campaign and batch['stage'] == stage
                    and not batch.get('budget_partition_parent'))

    def task_cost(self, task):
        return Decimal(str(build_request(self.config, self.state, task)[1]))

    def fund(self, additional):
        """Advance the clock until an independently calculated amount accrues."""
        view = monthly_budget.snapshot(self.config, self.state, at=self.at)
        self.assertEqual(view['issues'], [])
        required = Decimal(view['committed_usd']) + Decimal(str(additional)) + Decimal('0.00001')
        start = self.at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        seconds = Decimal(monthrange(self.at.year, self.at.month)[1] * 86400) * required / Decimal(120)
        self.at = max(self.at, start + timedelta(seconds=float(seconds)) + timedelta(seconds=1))

    def prepare_without_submitting(self):
        with self.clock(), patch.object(self.engine, 'submit'):
            self.engine.prepare()

    @staticmethod
    def reject_first_review(line):
        if line['custom_id'].endswith(':review1'):
            return {'score': 80, 'passed': False, 'findings_complete': True,
                    'findings': [{'severity': 'major', 'location': 'p[0]',
                                  'source_quote': 'Faith', 'translation_quote': 'grace',
                                  'suggested_fix': 'Restore the source theological meaning'}]}
        from support import FakeProvider
        return FakeProvider.default_result(line)

    def reach_stage(self, stage):
        self.accept()
        with self.clock():
            for _ in range(4):
                if self.task()['stage'] == stage:
                    break
                self.engine.prepare()
                self.provider.complete_all(self.reject_first_review)
                self.engine.collect()
        self.assertEqual(self.task()['stage'], stage)
        self.assertEqual(self.task()['status'], 'queued')

    def test_month_start_does_not_release_the_entire_budget_or_burn_an_attempt(self):
        self.accept(budget_usd=1000000)
        self.enable()
        before = copy.deepcopy(self.task())
        with self.clock():
            self.assertEqual(self.engine.prepare(), 0)
            self.assertEqual(self.engine.prepare(), 0)
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (0, 0))
        self.assertEqual(self.task(), before)
        self.assertEqual(self.state.batches(), [])
        self.assertEqual(monthly_budget.snapshot(self.config, self.state, at=self.at)['released_usd'],
                         '0.000000')

    def test_new_payload_contains_only_the_affordable_prefix(self):
        self.fixture(articles=2)
        self.accept()
        queued = self.state.tasks()
        first_cost, second_cost = (self.task_cost(task) for task in queued)
        self.enable()
        self.fund(first_cost + second_cost / 2)
        with self.clock():
            self.assertEqual(self.engine.prepare(), 1)
        self.assertEqual(self.provider.create_calls, 1)
        batch = self.batch()
        self.assertEqual(batch['tasks'], [queued[0]['id']])
        untouched = self.state.read(f'state/tasks/{queued[1]["id"]}/task.json')
        self.assertEqual(untouched['status'], 'queued')
        self.assertEqual((untouched['translation_attempts'], untouched['review_attempts']), (0, 0))
        self.assertIsNone(untouched.get('batch'))
        self.assertEqual(len(self.provider.files[batch['input_file_id']].splitlines()), 1)

    def test_expensive_first_work_keeps_its_turn_until_credit_accumulates(self):
        self.accept('a-expensive', model='gpt-6-astra', review_model='gpt-6-astra')
        self.accept('z-cheap', languages='deu')
        expensive = self.task_cost(self.task('a-expensive'))
        cheap = self.task_cost(self.task('z-cheap'))
        self.assertGreater(expensive, cheap * 2)
        self.enable()
        self.fund(cheap)
        with self.clock():
            self.assertEqual(self.engine.prepare(), 0)
        self.assertEqual(self.provider.create_calls, 0)
        self.assertTrue(all(task['translation_attempts'] == 0 for task in self.state.tasks()))

    def test_prepared_expensive_work_is_not_starved_by_new_cheaper_requests(self):
        self.accept('older', model='gpt-6-astra', review_model='gpt-6-astra')
        self.prepare_without_submitting()
        expensive = self.batch('older')
        self.accept('newer', languages='deu')
        self.enable()
        self.fund(self.task_cost(self.task('newer')))
        with self.clock():
            self.engine.collect()
            self.engine.prepare()
        self.assertEqual(self.provider.create_calls, 0)
        self.assertEqual(self.task('newer')['translation_attempts'], 0)
        self.assertEqual(self.task('older')['translation_attempts'], 1)
        self.fund(monthly_budget.batch_cost(self.state, expensive))
        with self.clock():
            self.engine.collect()
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(self.batch('older')['status'], 'submitted')

    def test_automatic_work_uses_the_same_allowance_as_manual_requests(self):
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime['autonomous_translation']['enabled'] = True
        self.config.runtime['automatic_new_translation'] = True
        with self.clock():
            autonomous.enqueue(self.engine)
            self.engine.accept_queue()
        self.assertTrue(self.state.tasks())
        self.assertTrue(all(task.get('autonomous') for task in self.state.tasks()))
        self.enable()
        with self.clock():
            self.engine.prepare()
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (0, 0))
        self.assertTrue(all(task['translation_attempts'] == 0 for task in self.state.tasks()))

    def test_reviews_corrections_and_final_reviews_wait_without_extra_attempts(self):
        for stage in ('review1', 'correct', 'review2'):
            with self.subTest(stage=stage):
                self.fixture()
                self.reach_stage(stage)
                before = copy.deepcopy(self.task())
                creates, uploads = self.provider.create_calls, self.provider.upload_calls
                self.enable()
                with self.clock():
                    self.engine.prepare()
                self.assertEqual(self.task(), before)
                self.assertEqual((self.provider.create_calls, self.provider.upload_calls), (creates, uploads))

    def test_budget_wait_and_release_preserve_the_frozen_quality_contract(self):
        self.accept(model='gpt-6-astra', review_model='gpt-6.1-sol')
        task = self.task()
        fields = ('model', 'review_model', 'models', 'quality_threshold', 'upgrade_quality_threshold')
        frozen = {key: copy.deepcopy(task.get(key)) for key in fields}
        request_before = build_request(self.config, self.state, task)[0]
        self.enable()
        with self.clock():
            self.engine.prepare()
        self.fund(self.task_cost(self.task()))
        with self.clock():
            self.engine.prepare()
        self.assertEqual({key: self.task().get(key) for key in fields}, frozen)
        sent = loads(self.provider.files[self.batch()['input_file_id']].splitlines()[0])
        self.assertEqual(sent, request_before)
        self.assertEqual(self.config.runtime['quality_threshold'], 95)
        self.assertEqual(self.config.runtime['upgrade_quality_threshold'], 98)

    def test_prior_paid_work_is_counted_on_activation_and_after_restart(self):
        self.accept()
        with self.clock():
            self.engine.prepare()
        paid = self.batch()
        self.assertNotIn('monthly_budget_reservations', paid)
        self.accept('second', languages='deu')
        self.enable()
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock():
            restarted.prepare()
            restarted.collect()
            restarted.prepare()
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(self.task('second')['translation_attempts'], 0)
        view = monthly_budget.snapshot(self.config, restarted.state, at=self.at)
        self.assertGreater(Decimal(view['committed_usd']), 0)
        self.assertEqual(Decimal(view['available_usd']), 0)

    def test_month_rollover_does_not_erase_an_unfinished_paid_batch(self):
        self.accept()
        self.enable()
        self.at = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        with self.clock():
            self.engine.prepare()
        paid_cost = monthly_budget.batch_cost(self.state, self.batch())
        self.accept('second', languages='deu')
        self.at = datetime(2027, 1, 1, tzinfo=timezone.utc)
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock():
            restarted.prepare()
        view = monthly_budget.snapshot(self.config, restarted.state, at=self.at)
        self.assertEqual(view['released_usd'], '0.000000')
        self.assertGreaterEqual(Decimal(view['committed_usd']), paid_cost)
        self.assertEqual(self.provider.create_calls, 1)
        self.fund(self.task_cost(self.task('second')))
        with self.clock():
            restarted.prepare()
        self.assertEqual(self.provider.create_calls, 2)

    def test_month_rollover_during_upload_checkpoint_blocks_create_and_reuses_upload(self):
        self.accept()
        self.prepare_without_submitting()
        batch = self.batch()
        self.enable()
        self.at = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        checkpoint = self.git.checkpoint

        def rollover(message):
            checkpoint(message)
            if 'persist OpenAI input file' in message:
                self.at = datetime(2027, 1, 1, tzinfo=timezone.utc)

        self.git.checkpoint = rollover
        with self.clock():
            self.engine.submit(batch)
        held = self.batch()
        uploaded = held['input_file_id']
        self.assertEqual(held['status'], 'prepared')
        self.assertNotIn('submission_started_at', held)
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 0))
        self.git.checkpoint = checkpoint
        self.fund(monthly_budget.batch_cost(self.state, held))
        with self.clock():
            self.engine.submit(self.batch())
        self.assertEqual(self.batch()['input_file_id'], uploaded)
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 1))

    def test_monthly_reservation_is_durable_before_the_billable_call(self):
        self.accept()
        self.enable()
        self.fund(self.task_cost(self.task()))
        create = self.provider.create

        def observe(input_file, identity, campaign):
            batch = self.state.read(f'state/batches/{identity}/batch.json')
            self.assertEqual(batch['status'], 'submitting')
            self.assertTrue(batch['monthly_budget_reservations'])
            self.assertEqual(batch['monthly_budget_reservations'][-1]['payload_sha256'],
                             batch['payload_sha256'])
            self.assertIsNotNone(self.state.read(monthly_budget.POLICY_PATH))
            self.assertIn('batch submission intent', self.git.checkpoints[-1])
            return create(input_file, identity, campaign)

        with self.clock(), patch.object(self.provider, 'create', side_effect=observe):
            self.engine.prepare()
        self.assertEqual(self.provider.create_calls, 1)

    def test_month_rollover_after_intent_checkpoint_never_purchases_early(self):
        self.accept()
        self.prepare_without_submitting()
        self.enable()
        self.at = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        checkpoint = self.git.checkpoint

        def rollover(message):
            checkpoint(message)
            if 'batch submission intent' in message:
                self.at = datetime(2027, 1, 1, tzinfo=timezone.utc)

        self.git.checkpoint = rollover
        with self.clock():
            self.engine.submit(self.batch())
        held = self.batch()
        uploaded = held['input_file_id']
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 0))
        self.assertEqual(held['status'], 'prepared')
        self.assertNotIn('submission_started_at', held)
        self.assertFalse(held.get('remote_id'))
        self.assertEqual(held['uncreated_submission_intents'], [{
            'submission_started_at': '2026-12-31T23:59:59+00:00',
            'closed_at': '2027-01-01T00:00:00+00:00',
            'reason': 'monthly_budget_period_changed'}])
        self.assertEqual([entry['period'] for entry in held['monthly_budget_reservations']],
                         ['2026-12'])
        view = monthly_budget.snapshot(self.config, self.state, at=self.at)
        self.assertEqual(Decimal(view['released_usd']), 0)
        self.assertEqual(Decimal(view['committed_usd']), 0)
        self.git.checkpoint = checkpoint
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock():
            restarted.collect()
        self.assertEqual(self.provider.create_calls, 0)
        self.fund(monthly_budget.batch_cost(self.state, held))
        with self.clock():
            restarted.collect()
        submitted = self.batch()
        self.assertEqual(submitted['input_file_id'], uploaded)
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 1))
        self.assertEqual([entry['period'] for entry in submitted['monthly_budget_reservations']],
                         ['2026-12', '2027-01'])
        self.assertEqual(submitted['uncreated_submission_intents'], held['uncreated_submission_intents'])

    def test_failed_intent_checkpoint_never_purchases_and_keeps_conservative_debt(self):
        self.accept()
        self.enable()
        self.fund(self.task_cost(self.task()))
        checkpoint = self.git.checkpoint

        def fail_intent(message):
            if 'batch submission intent' in message:
                raise ContractError('Offline durable checkpoint failure')
            checkpoint(message)

        self.git.checkpoint = fail_intent
        with self.clock(), self.assertRaises(CheckpointError):
            self.engine.prepare()
        self.assertEqual(self.provider.create_calls, 0)
        self.git.checkpoint = checkpoint
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock():
            restarted.collect()
        self.assertEqual(self.provider.create_calls, 0)
        self.assertEqual(self.batch()['status'], 'submission_unknown')
        self.assertGreater(Decimal(monthly_budget.snapshot(self.config, restarted.state,
                                                        at=self.at)['committed_usd']), 0)

    def test_already_paid_review_is_collected_and_published_with_no_allowance(self):
        self.reach_stage('review1')
        with self.clock():
            self.engine.prepare()
        self.provider.complete_all()
        self.accept('waiting', languages='deu')
        self.prepare_without_submitting()
        self.enable()
        with self.clock():
            self.engine.collect()
            self.engine.prepare()
        published = self.state.record('afr', A)['published']
        self.assertIsNotNone(published)
        self.assertEqual(published['quality_score'], 97)
        self.assertEqual(self.provider.create_calls, 2)
        self.assertEqual(self.batch('waiting')['status'], 'prepared')
        self.assertEqual(self.task()['status'], 'complete')

    def test_unknown_submission_reconciles_without_spending_again_when_allowance_is_zero(self):
        self.accept()
        self.provider.raise_create = 'after'
        with self.clock():
            self.engine.prepare()
        self.assertEqual(self.batch()['status'], 'submission_unknown')
        self.provider.raise_create = None
        self.enable()
        with self.clock():
            self.engine.collect()
        self.assertEqual(self.batch()['status'], 'submitted')
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 1))
        self.provider.complete_all()
        with self.clock():
            self.engine.collect()
            self.engine.prepare()
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(self.task()['stage'], 'review1')
        self.assertEqual(self.task()['review_attempts'], 0)

    def interrupt_after_campaign_cancellation(self):
        checkpoint = self.git.checkpoint

        def interrupt(message):
            checkpoint(message)
            if message == 'runtime: persist explicit campaign cancellation':
                raise RuntimeError('Interrupted after durable owner cancellation')

        try:
            self.git.checkpoint = interrupt
            with self.clock(), self.assertRaisesRegex(RuntimeError, 'durable owner cancellation'):
                self.engine.cancel_campaign('first')
        finally:
            self.git.checkpoint = checkpoint
        self.assertTrue(self.state.read('state/campaigns/first.json')['cancel_requested'])

    def test_cancelled_campaign_cannot_purchase_after_interrupted_cancellation_restarts(self):
        self.accept()
        self.prepare_without_submitting()
        self.enable()
        self.fund(self.task_cost(self.task()))
        self.interrupt_after_campaign_cancellation()
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock():
            restarted.collect()
            restarted.prepare()
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (0, 0))
        self.assertEqual(self.batch()['status'], 'cancelled_before_submission')
        self.assertEqual(self.task()['status'], 'cancelled')
        self.assertEqual(self.task()['translation_attempts'], 1)
        self.assertEqual(Decimal(monthly_budget.snapshot(self.config, self.state,
                                                       at=self.at)['committed_usd']), 0)

    def test_cancellation_imported_at_upload_or_intent_checkpoint_stops_new_purchase(self):
        for boundary in ('persist OpenAI input file', 'batch submission intent'):
            with self.subTest(boundary=boundary):
                self.fixture()
                self.accept()
                self.prepare_without_submitting()
                self.enable()
                self.fund(self.task_cost(self.task()))
                checkpoint = self.git.checkpoint

                def import_cancellation(message):
                    checkpoint(message)
                    if boundary in message:
                        campaign = self.state.read('state/campaigns/first.json')
                        campaign['cancel_requested'] = True
                        self.state.save_campaign(campaign)

                self.git.checkpoint = import_cancellation
                with self.clock():
                    self.engine.submit(self.batch())
                self.git.checkpoint = checkpoint
                cancelled = self.batch()
                self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (1, 0))
                self.assertEqual(cancelled['status'], 'cancelled_before_submission')
                self.assertEqual(self.task()['status'], 'cancelled')
                self.assertFalse(cancelled.get('remote_id'))
                if cancelled.get('submission_started_at'):
                    self.assertTrue(cancelled['create_not_called'])
                self.assertEqual(Decimal(monthly_budget.snapshot(self.config, self.state,
                                                               at=self.at)['committed_usd']), 0)
                restarted = Engine(self.config, self.source.client, self.provider, self.git)
                with self.clock():
                    restarted.collect()
                self.assertEqual(self.provider.create_calls, 0)

    def test_cancelled_unknown_purchase_still_reconciles_without_erasing_liability(self):
        self.reach_stage('review1')
        self.provider.raise_create = 'after'
        with self.clock():
            self.engine.prepare()
        unknown = self.batch(stage='review1')
        self.assertEqual(unknown['status'], 'submission_unknown')
        remote_id = next(identity for identity, remote in self.provider.batches.items()
                         if remote['metadata']['submission_key'] == unknown['id'])
        self.provider.raise_create = None
        self.enable()
        self.interrupt_after_campaign_cancellation()
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock():
            restarted.collect()
        recovered = self.batch(stage='review1')
        self.assertEqual((self.provider.upload_calls, self.provider.create_calls), (2, 2))
        self.assertEqual(recovered['remote_id'], remote_id)
        self.assertIn(recovered['status'], ('submitted', 'cancelling', 'collected'))
        self.assertTrue(recovered.get('cancel_requested'))
        self.assertGreater(Decimal(monthly_budget.snapshot(self.config, self.state,
                                                         at=self.at)['committed_usd']), 0)
        self.provider.complete_all()
        with self.clock():
            restarted.collect()
        self.assertIsNone(self.state.record('afr', A)['published'])
        self.assertEqual(self.task()['status'], 'cancelled')
        self.assertEqual(self.provider.create_calls, 2)
        self.assertGreater(Decimal(monthly_budget.snapshot(self.config, self.state,
                                                         at=self.at)['committed_usd']), 0)

    def split_legacy_batch(self, *, uploaded=False):
        self.fixture(articles=2)
        self.accept()
        self.prepare_without_submitting()
        parent = self.batch()
        original = self.state.path(f'state/batches/{parent["id"]}/input.jsonl').read_bytes()
        campaign_reserved = self.state.read('state/campaigns/first.json')['reserved_usd']
        attempts = {task['id']: (task['translation_attempts'], task['review_attempts'])
                    for task in self.state.tasks()}
        if uploaded:
            parent['input_file_id'] = self.provider.upload(original, parent['id'] + '.jsonl')
            self.state.save_batch(parent)
        costs = monthly_budget.request_costs(self.state, parent)
        first, second = (costs[identity] for identity in parent['custom_ids'])
        self.enable()
        self.fund(first + second / 2)
        with self.clock():
            self.engine.submit(parent)
            self.engine.collect()
        parent = self.state.read(f'state/batches/{parent["id"]}/batch.json')
        self.assertEqual(parent['status'], 'cancelled_before_submission')
        self.assertEqual(len(parent['budget_partition_children']), 2)
        children = [self.state.read(f'state/batches/{identity}/batch.json')
                    for identity in parent['budget_partition_children']]
        self.assertEqual(self.provider.create_calls, 1)
        self.assertTrue(all(child['budget_partition_parent'] == parent['id'] for child in children))
        self.assertEqual([identity for child in children for identity in child['custom_ids']],
                         parent['custom_ids'])
        child_payloads = [self.state.path(f'state/batches/{child["id"]}/input.jsonl').read_bytes()
                          for child in children]
        self.assertEqual(b''.join(child_payloads), original)
        self.assertEqual(self.state.path(f'state/batches/{parent["id"]}/input.jsonl').read_bytes(), original)
        self.assertEqual(self.state.read('state/campaigns/first.json')['reserved_usd'], campaign_reserved)
        self.assertEqual({task['id']: (task['translation_attempts'], task['review_attempts'])
                          for task in self.state.tasks()}, attempts)
        for child in children:
            self.assertEqual(Decimal(str(child['reserved_usd'])),
                             sum((costs[identity] for identity in child['custom_ids']), Decimal(0)))
            for identity in child['tasks']:
                self.assertEqual(self.state.read(f'state/tasks/{identity}/task.json')['batch'], child['id'])
        return parent, children, original, attempts

    def test_prepared_batch_partition_reuses_exact_requests_without_duplicate_reservations(self):
        parent, children, original, attempts = self.split_legacy_batch(uploaded=True)
        old_input = parent['input_file_id']
        self.assertEqual(self.provider.files[old_input], original)
        self.assertNotIn('submission_started_at', parent)
        self.assertFalse(parent.get('remote_id'))
        self.assertEqual(self.provider.upload_calls, 2)
        self.state.derive(self.config)
        validate_repository(self.config)
        remaining = next(child for child in children if child['status'] == 'prepared')
        self.fund(monthly_budget.batch_cost(self.state, remaining))
        with self.clock():
            self.engine.collect()
        self.assertEqual(self.provider.create_calls, 2)
        self.assertEqual(self.provider.upload_calls, 3)
        self.assertEqual({task['id']: (task['translation_attempts'], task['review_attempts'])
                          for task in self.state.tasks()}, attempts)
        total = sum((monthly_budget.batch_cost(self.state, child) for child in children), Decimal(0))
        view = monthly_budget.snapshot(self.config, self.state, at=self.at)
        self.assertEqual(Decimal(view['committed_usd']), total)
        self.assertEqual(self.provider.files[old_input], original)

    def test_partition_validation_rejects_duplicate_child_evidence(self):
        parent, children, _, _ = self.split_legacy_batch()
        parent['budget_partition_children'] = [children[0]['id'], children[0]['id']]
        self.state.save_batch(parent)
        self.state.derive(self.config)
        with self.assertRaises(ContractError):
            validate_repository(self.config)

    def test_continuation_waits_for_funding_but_recognizes_paid_collection(self):
        self.accept()
        self.enable()
        self.assertIsNone(work_reason(self.engine, at=self.at))
        self.fund(self.task_cost(self.task()))
        self.assertEqual(work_reason(self.engine, at=self.at), 'queued_tasks')
        with self.clock():
            self.engine.prepare()
        self.at = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(Decimal(monthly_budget.snapshot(self.config, self.state,
                                                       at=self.at)['available_usd']), 0)
        self.assertEqual(work_reason(self.engine, at=self.at), 'submitted_batches')

    def test_status_reports_actual_monthly_policy_and_saved_liabilities(self):
        self.accept()
        self.enable()
        self.fund(self.task_cost(self.task()))
        with self.clock():
            self.engine.prepare()
        cost = monthly_budget.batch_cost(self.state, self.batch())
        self.at = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
        with self.clock(), patch('berean_translation.state.datetime', wraps=datetime) as report_clock:
            report_clock.now.return_value = self.at
            self.state.derive(self.config)
        budget = self.state.read('state/monthly-budget-status.json')
        automatic = self.state.read('state/automatic-status.json')
        recovery = self.state.read('RECOVERY.json')
        self.assertEqual(budget['period'], '2026-12')
        self.assertEqual(budget['observed_at'], self.at.isoformat())
        self.assertEqual(Decimal(budget['monthly_limit_usd']), 120)
        self.assertEqual(Decimal(budget['released_usd']), 60)
        self.assertEqual(Decimal(budget['priced_usage_usd']), 0)
        self.assertEqual(Decimal(budget['reserved_usd']), cost)
        self.assertEqual(Decimal(budget['committed_usd']), cost)
        self.assertEqual(Decimal(budget['available_usd']), Decimal(60) - cost)
        self.assertEqual(budget['issues'], [])
        self.assertEqual(automatic['monthly_budget'], budget)
        for record in (automatic, recovery):
            self.assertEqual(record['budget_enforcement'], 'monthly_calendar_pacing')
            self.assertEqual(record['spending_policy'], monthly_budget.POLICY['authorization'])
        self.assertEqual(self.state.read(monthly_budget.POLICY_PATH), monthly_budget.POLICY)
        status = self.state.path('STATUS.md').read_text()
        self.assertIn('## Monthly spending pace', status)
        self.assertIn('Monthly limit: $120.000000', status)
        self.assertIn('Released so far: $60.000000', status)
        self.assertIn(f'Unresolved request reservations: ${budget["reserved_usd"]}', status)
        self.assertIn(f'Available for a new request: ${budget["available_usd"]}', status)
        self.assertIn('Collection, reconciliation and publication continue', status)
        self.assertNotIn('No repository monetary limits apply', status)


if __name__ == '__main__':
    unittest.main()
