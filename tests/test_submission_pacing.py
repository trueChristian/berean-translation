"""Submission spacing regressions using only the offline Batch simulator.

Reviews here are fixtures, not evidence about real translation accuracy.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from berean_translation import submission_pacing
from berean_translation.common import CheckpointError, ContractError
from berean_translation.config import Config
from berean_translation.engine import Engine
from berean_translation.provider import BatchCreationDeferred
from berean_translation.scheduler import work_reason
from support import A, queue, setup


class PacingConfigurationTests(unittest.TestCase):
    def test_actions_variable_overrides_the_operational_default(self):
        config = SimpleNamespace(runtime={'batch_submission_interval_seconds': 180})
        submission_pacing.configure(config, {'BEREAN_BATCH_SUBMISSION_INTERVAL_SECONDS': ' 300 '})
        self.assertEqual(submission_pacing.interval(config), 300)

    def test_blank_actions_variable_preserves_the_operational_default(self):
        for environment in ({}, {'BEREAN_BATCH_SUBMISSION_INTERVAL_SECONDS': ''},
                            {'BEREAN_BATCH_SUBMISSION_INTERVAL_SECONDS': '  '}):
            with self.subTest(environment=environment):
                config = SimpleNamespace(runtime={'batch_submission_interval_seconds': 180})
                submission_pacing.configure(config, environment)
                self.assertEqual(submission_pacing.interval(config), 180)

    def test_zero_override_explicitly_disables_spacing(self):
        config = SimpleNamespace(runtime={'batch_submission_interval_seconds': 180})
        submission_pacing.configure(config, {'BEREAN_BATCH_SUBMISSION_INTERVAL_SECONDS': '0'})
        self.assertEqual(submission_pacing.interval(config), 0)

    def test_invalid_environment_override_is_rejected(self):
        for value in ('-1', '1.5', 'NaN', 'Infinity', '1e3', 'True'):
            with self.subTest(value=value):
                config = SimpleNamespace(runtime={'batch_submission_interval_seconds': 180})
                with self.assertRaises(ContractError):
                    submission_pacing.configure(config, {'BEREAN_BATCH_SUBMISSION_INTERVAL_SECONDS': value})

    def test_invalid_runtime_interval_is_rejected(self):
        for value in (-1, 1.5, True, None):
            with self.subTest(value=value):
                config = SimpleNamespace(runtime={'batch_submission_interval_seconds': value})
                with self.assertRaises(ContractError):
                    submission_pacing.configure(config, {})


class SubmissionPacingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.config, self.state, self.source, self.provider,
         self.git, self.engine) = setup(self.root, review_contract_version=2)
        self.source.articles = self.source.articles[:1]
        self.source.rebuild()
        self.engine.discover()
        self.at = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)

    @contextmanager
    def clock(self, seconds=0, *, mutable=None):
        def stamp():
            return (mutable[0] if mutable is not None else
                    self.at + timedelta(seconds=seconds)).isoformat()
        with ExitStack() as stack:
            for module in ('engine', 'submission_pacing', 'attempts'):
                stack.enter_context(patch(f'berean_translation.{module}.now', side_effect=stamp))
            yield

    def enable(self, seconds=180):
        runtime = self.state.read('config/runtime.json')
        runtime['batch_submission_interval_seconds'] = seconds
        self.state.write('config/runtime.json', runtime)
        with patch.dict('os.environ', {'BEREAN_BATCH_SUBMISSION_INTERVAL_SECONDS': ''}):
            self.config = Config(self.root)
        self.engine.config = self.config

    def accept(self, identity='first', languages='afr'):
        return self.engine.accept_request(queue(self.state, identity, languages=languages))

    def batch(self, campaign='first', stage='translate'):
        return next(batch for batch in self.state.batches()
                    if batch['campaign'] == campaign and batch['stage'] == stage)

    def task(self, campaign='first'):
        return next(task for task in self.state.tasks() if task['campaign'] == campaign)

    def ready(self, seconds, *, state=None):
        return submission_pacing.ready(self.config, state or self.state,
                                       at=self.at + timedelta(seconds=seconds))

    def prepared_second(self, *, uploaded=False):
        self.accept('second', languages='deu')
        with self.clock(1), patch.object(self.engine, 'submit'):
            self.engine.prepare()
        batch = self.batch('second')
        if uploaded:
            payload = self.state.path(f'state/batches/{batch["id"]}/input.jsonl').read_bytes()
            batch['input_file_id'] = self.provider.upload(payload, batch['id'] + '.jsonl')
            self.state.save_batch(batch)
        return batch

    @contextmanager
    def one_collection_unit(self):
        """Spend one simulated minute on the first batch operation, not on checks.

        A prepared submission, remote result retrieval, or uncertain-submission
        reconciliation uses the whole window. The selected operation can finish,
        but another batch cannot start. Checking the deadline costs no time.
        """
        elapsed = [0]

        def timed(operation):
            def run(*args, **kwargs):
                result = operation(*args, **kwargs)
                elapsed[0] += 60
                return result
            return run

        with patch.object(self.provider, 'retrieve', side_effect=timed(self.provider.retrieve)), \
                patch.object(self.engine, 'submit', side_effect=timed(self.engine.submit)):
            yield lambda: elapsed[0] < 60
        self.assertEqual(elapsed[0], 60)

    def test_quality_contract_models_and_attempt_limits_remain_unchanged(self):
        fields = ('quality_threshold', 'upgrade_quality_threshold', 'max_translation_attempts',
                  'default_model', 'default_review_model', 'automatic_recovery',
                  'automatic_downstream_recovery', 'max_output_tokens',
                  'review_output_tokens', 'reasoning_review_output_tokens')
        before = copy.deepcopy({field: self.config.runtime[field] for field in fields})
        self.enable()
        self.assertEqual({field: self.config.runtime[field] for field in fields}, before)
        self.assertEqual(self.config.runtime['quality_threshold'], 95)
        self.assertEqual(self.config.runtime['upgrade_quality_threshold'], 98)

    def test_spacing_survives_engine_restart_and_repeated_ticks(self):
        self.accept()
        self.enable()
        with self.clock():
            self.engine.prepare()
        self.accept('second', languages='deu')
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock(179):
            restarted.collect()
            restarted.prepare()
            restarted.prepare()
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(self.task('second')['translation_attempts'], 0)
        with self.clock(180):
            restarted.collect()
            restarted.prepare()
        self.assertEqual(self.provider.create_calls, 2)

    def test_historical_intent_seeds_spacing_on_first_activation(self):
        self.accept()
        with self.clock():
            self.engine.prepare()
        self.assertIsNone(self.state.read(submission_pacing.STATE_PATH))
        self.enable()
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        self.assertFalse(self.ready(179, state=restarted.state))
        self.assertTrue(self.ready(180, state=restarted.state))

    def test_historical_confirmed_rejection_seeds_spacing_without_current_intent(self):
        self.accept()

        def rejected(*args):
            raise BatchCreationDeferred(30)

        self.provider.create = rejected
        with self.clock():
            self.engine.prepare()
        self.assertNotIn('submission_started_at', self.batch())
        self.assertTrue(self.batch()['creation_rejections'])
        self.enable()
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        self.assertFalse(self.ready(179, state=restarted.state))
        self.assertTrue(self.ready(180, state=restarted.state))

    def test_existing_prepared_batch_waits_without_changing_payload_or_attempts(self):
        self.accept()
        with self.clock():
            self.engine.prepare()
        batch = self.prepared_second()
        path = f'state/batches/{batch["id"]}/input.jsonl'
        original = self.state.path(path).read_bytes()
        self.enable()
        with self.clock(179):
            self.engine.submit(batch)
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(self.provider.upload_calls, 1)
        self.assertEqual(self.batch('second')['status'], 'prepared')
        self.assertEqual(self.task('second')['translation_attempts'], 1)
        self.assertEqual(self.state.path(path).read_bytes(), original)
        with self.clock(180):
            self.engine.submit(self.batch('second'))
        self.assertEqual(self.provider.create_calls, 2)
        self.assertEqual(self.state.path(path).read_bytes(), original)
        self.assertEqual(self.task('second')['translation_attempts'], 1)

    def test_already_uploaded_prepared_input_is_reused_after_spacing(self):
        self.accept()
        with self.clock():
            self.engine.prepare()
        batch = self.prepared_second(uploaded=True)
        uploaded = batch['input_file_id']
        uploads = self.provider.upload_calls
        original = self.provider.files[uploaded]
        self.enable()
        with self.clock(179):
            self.engine.submit(batch)
        self.assertEqual(self.provider.upload_calls, uploads)
        self.assertEqual(self.provider.create_calls, 1)
        with self.clock(180):
            self.engine.submit(self.batch('second'))
        self.assertEqual(self.provider.upload_calls, uploads)
        self.assertEqual(self.provider.create_calls, 2)
        self.assertEqual(self.batch('second')['input_file_id'], uploaded)
        self.assertEqual(self.provider.files[uploaded], original)

    def test_review_followup_waits_without_consuming_an_attempt(self):
        self.accept()
        self.enable()
        with self.clock():
            self.engine.prepare()
        self.provider.complete_all()
        with self.clock(1):
            self.engine.collect()
            self.engine.prepare()
        self.assertEqual(self.task()['stage'], 'review1')
        self.assertEqual(self.task()['status'], 'queued')
        self.assertEqual(self.task()['review_attempts'], 0)
        self.assertEqual(self.provider.create_calls, 1)
        self.assertIsNone(self.state.record('afr', A)['published'])
        with self.clock(180):
            self.engine.prepare()
        self.assertEqual(self.provider.create_calls, 2)
        self.assertEqual(self.task()['review_attempts'], 1)

    def test_successful_slow_provider_call_spaces_from_its_completion(self):
        self.accept()
        self.enable()
        current = [self.at]
        create = self.provider.create

        def delayed(*args):
            current[0] += timedelta(seconds=45)
            return create(*args)

        self.provider.create = delayed
        with self.clock(mutable=current):
            self.engine.prepare()
        self.assertFalse(self.ready(224))
        self.assertTrue(self.ready(225))
        marker = self.state.read(submission_pacing.STATE_PATH)
        self.assertEqual(datetime.fromisoformat(marker['last_attempt_at']), self.at + timedelta(seconds=45))

    def test_slow_confirmed_rejection_keeps_spacing_and_reuses_the_upload(self):
        self.accept()
        self.enable()
        current = [self.at]
        attempts = []
        create = self.provider.create

        def reject_once(*args):
            attempts.append(args)
            if len(attempts) == 1:
                current[0] += timedelta(seconds=45)
                raise BatchCreationDeferred(60)
            return create(*args)

        self.provider.create = reject_once
        with self.clock(mutable=current):
            self.engine.prepare()
        self.assertFalse(self.ready(224))
        with self.clock(224):
            self.engine.collect()
        self.assertEqual(len(attempts), 1)
        with self.clock(225):
            self.engine.collect()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(self.provider.upload_calls, 1)
        self.assertEqual(self.task()['translation_attempts'], 1)

    def test_uncertain_creation_reconciles_during_spacing_without_another_create(self):
        self.accept()
        self.enable()
        self.provider.raise_create = 'after'
        with self.clock():
            self.engine.prepare()
        self.assertEqual(self.batch()['status'], 'submission_unknown')
        self.provider.raise_create = None
        with self.clock(1):
            self.engine.collect()
        self.assertEqual(self.batch()['status'], 'submitted')
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(self.provider.upload_calls, 1)

    def test_late_reconciliation_resumes_spacing_from_recovery_checkpoint(self):
        self.accept()
        self.enable()
        self.provider.raise_create = 'after'
        with self.clock():
            self.engine.prepare()
        self.provider.raise_create = None
        self.accept('second', languages='deu')
        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock(200):
            restarted.submit(self.batch())
            restarted.prepare()
        self.assertEqual(self.batch()['status'], 'submitted')
        self.assertEqual(self.provider.create_calls, 1)
        self.assertFalse(self.ready(379, state=restarted.state))
        with self.clock(380):
            restarted.prepare()
        self.assertEqual(self.provider.create_calls, 2)

    def assert_paid_review_priority(self, remote_state):
        self.accept()
        with self.clock():
            self.engine.prepare()
        self.provider.complete_all()
        with self.clock(1):
            self.engine.collect()
            self.engine.prepare()
        review = self.batch(stage='review1')
        review['status'] = remote_state
        self.state.save_batch(review)
        blocked = self.prepared_second()
        blocked['created_at'] = (self.at - timedelta(days=1)).isoformat()
        self.state.save_batch(blocked)
        self.enable()
        self.provider.complete_all()
        with self.clock(2), self.one_collection_unit() as continue_work:
            self.engine.collect(continue_work=continue_work)
        publication = self.state.record('afr', A)['published']
        self.assertIsNotNone(publication)
        self.assertEqual(publication['quality_score'], 97)
        self.assertEqual(self.batch('second')['status'], 'prepared')
        self.assertEqual(self.provider.create_calls, 2)

    def test_bounded_collector_publishes_submitted_review_before_paced_prepared_work(self):
        self.assert_paid_review_priority('submitted')

    def test_bounded_collector_publishes_cancelling_review_before_paced_prepared_work(self):
        self.assert_paid_review_priority('cancelling')

    def test_bounded_collector_reconciles_unknown_before_paced_prepared_work(self):
        self.accept('blocked')
        with self.clock(), patch.object(self.engine, 'submit'):
            self.engine.prepare()
        blocked = self.batch('blocked')
        blocked['created_at'] = (self.at - timedelta(days=1)).isoformat()
        self.state.save_batch(blocked)
        self.accept('uncertain', languages='deu')
        self.provider.raise_create = 'after'
        with self.clock(1):
            self.engine.prepare()
        self.enable()
        self.provider.raise_create = None
        with self.clock(2), self.one_collection_unit() as continue_work:
            self.engine.collect(continue_work=continue_work)
        self.assertEqual(self.batch('uncertain')['status'], 'submitted')
        self.assertEqual(self.batch('blocked')['status'], 'prepared')
        self.assertEqual(self.provider.create_calls, 1)

    def test_expired_collection_does_not_scan_history_or_contact_provider(self):
        self.accept()
        with self.clock():
            self.engine.prepare()
        original_batch = self.batch()
        with patch.object(self.engine.state, 'tasks', side_effect=AssertionError('expired history scan')), \
                patch.object(self.provider, 'retrieve', side_effect=AssertionError('expired provider read')), \
                patch.object(self.provider, 'find', side_effect=AssertionError('expired reconciliation')):
            self.assertEqual(self.engine.collect(continue_work=lambda: False), 0)
        self.assertEqual(self.batch(), original_batch)
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(self.provider.upload_calls, 1)

    def test_scheduler_waits_for_spacing_then_recognizes_queued_review(self):
        self.accept()
        self.enable()
        with self.clock():
            self.engine.prepare()
        self.assertEqual(work_reason(self.engine, at=self.at + timedelta(seconds=1)), 'submitted_batches')
        self.provider.complete_all()
        with self.clock(1):
            self.engine.collect()
        self.assertIsNone(work_reason(self.engine, at=self.at + timedelta(seconds=179)))
        self.assertEqual(work_reason(self.engine, at=self.at + timedelta(seconds=180)), 'queued_tasks')

    def test_failed_intent_checkpoint_prevents_provider_creation(self):
        self.accept()
        self.enable()
        original = self.git.checkpoint

        def fail_intent(message):
            if 'batch submission intent' in message:
                raise ContractError('Offline checkpoint failure')
            original(message)

        self.git.checkpoint = fail_intent
        with self.clock(), self.assertRaises(CheckpointError):
            self.engine.prepare()
        self.assertEqual(self.provider.create_calls, 0)

    def test_zero_disables_spacing_without_removing_history(self):
        self.accept()
        self.enable()
        with self.clock():
            self.engine.prepare()
        marker = self.state.path(submission_pacing.STATE_PATH).read_bytes()
        self.accept('second', languages='deu')
        self.enable(0)
        with self.clock(1):
            self.engine.prepare()
        self.assertEqual(self.provider.create_calls, 2)
        self.assertEqual(self.state.path(submission_pacing.STATE_PATH).read_bytes(), marker)


if __name__ == '__main__':
    unittest.main()
