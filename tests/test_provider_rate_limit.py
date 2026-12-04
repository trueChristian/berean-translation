"""Known HTTP rejection is distinct from an uncertain paid Batch creation."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from berean_translation.engine import Engine
from berean_translation.provider import (
    BatchCreationBlocked, BatchCreationDeferred, OpenAIProvider,
    confirmed_account_limit, confirmed_rate_limit,
)
from support import queue, setup


class ReturnedAPIError(Exception):
    def __init__(self, status=429, *, code='rate_limit_exceeded', kind='rate_limit_error', headers=None):
        super().__init__('Sensitive fixture error body must never be persisted')
        self.status_code = status
        self.response = SimpleNamespace(status_code=status, headers=headers or {})
        self.body = {'error': {'code': code, 'type': kind, 'message': str(self)}}


class ProviderRateLimitTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 12, 4, 7, tzinfo=timezone.utc)

    def test_confirmed_rate_limit_preserves_retry_after_seconds(self):
        deferred = confirmed_rate_limit(ReturnedAPIError(headers={'retry-after': '3600'}), at=self.at)
        self.assertIsInstance(deferred, BatchCreationDeferred)
        self.assertEqual(deferred.retry_after_seconds, 3600)
        self.assertEqual(deferred.code, 'rate_limit_exceeded')
        self.assertNotIn('Sensitive fixture', str(deferred))

    def test_retry_after_http_date_and_milliseconds_are_respected(self):
        date = format_datetime(self.at + timedelta(hours=3), usegmt=True)
        deferred = confirmed_rate_limit(ReturnedAPIError(code='slow_down', headers={'Retry-After': date}), at=self.at)
        self.assertEqual(deferred.retry_after_seconds, 10800)
        deferred = confirmed_rate_limit(ReturnedAPIError(headers={'retry-after-ms': '1500'}), at=self.at)
        self.assertEqual(deferred.retry_after_seconds, 1.5)
        deferred = confirmed_rate_limit(ReturnedAPIError(headers={
            'retry-after-ms': '1500', 'retry-after': '120'}), at=self.at)
        self.assertEqual(deferred.retry_after_seconds, 120)

    def test_missing_or_invalid_delay_uses_collectors_backoff(self):
        for value in (None, 'NaN', 'Infinity', '-1', 'not a time'):
            with self.subTest(value=value):
                headers = {} if value is None else {'retry-after': value}
                deferred = confirmed_rate_limit(ReturnedAPIError(headers=headers), at=self.at)
                self.assertIsNone(deferred.retry_after_seconds)

    def test_quota_and_spend_rejections_are_not_transient_rate_retries(self):
        for code in ('insufficient_quota', 'credit_balance_exhausted',
                     'organization_spend_limit_exceeded', 'project_spend_limit_exceeded',
                     'api_key_spend_limit_exceeded', 'organization_usage_limit_exceeded'):
            with self.subTest(code=code):
                self.assertIsNone(confirmed_rate_limit(ReturnedAPIError(code=code), at=self.at))
                rejection = confirmed_account_limit(ReturnedAPIError(code=code), at=self.at)
                self.assertIsInstance(rejection, BatchCreationBlocked)
                self.assertEqual(rejection.code, code)

    def test_timeout_server_error_and_missing_response_stay_uncertain(self):
        self.assertIsNone(confirmed_rate_limit(TimeoutError('Response lost'), at=self.at))
        self.assertIsNone(confirmed_rate_limit(ReturnedAPIError(500), at=self.at))
        missing = ReturnedAPIError()
        missing.response = None
        self.assertIsNone(confirmed_rate_limit(missing, at=self.at))
        unknown = ReturnedAPIError(code=None, kind=None)
        self.assertIsNone(confirmed_rate_limit(unknown, at=self.at))

    def test_rate_limit_type_without_code_remains_explicit_transient_rejection(self):
        result = confirmed_rate_limit(ReturnedAPIError(code=None, kind='rate_limit_error'), at=self.at)
        self.assertIsInstance(result, BatchCreationDeferred)

    def test_provider_reports_deferral_without_retrying_itself(self):
        calls = []
        def create(**kwargs):
            calls.append(kwargs)
            raise ReturnedAPIError(headers={'retry-after': '120'})
        provider = OpenAIProvider(client=SimpleNamespace(batches=SimpleNamespace(create=create)))
        with self.assertRaises(BatchCreationDeferred) as captured:
            provider.create('file-saved', 'submission-key', 'campaign')
        self.assertEqual(captured.exception.retry_after_seconds, 120)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['input_file_id'], 'file-saved')
        self.assertEqual(calls[0]['metadata']['submission_key'], 'submission-key')

    def test_provider_leaves_uncertain_failures_unchanged_for_reconciliation(self):
        failure = ReturnedAPIError(500)
        def create(**kwargs):
            raise failure
        provider = OpenAIProvider(client=SimpleNamespace(batches=SimpleNamespace(create=create)))
        with self.assertRaises(ReturnedAPIError) as captured:
            provider.create('file-saved', 'submission-key', 'campaign')
        self.assertIs(captured.exception, failure)


class BatchCreationRetryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.config, self.state, self.source, self.provider,
         self.git, self.engine) = setup(self.root)
        self.source.articles = self.source.articles[:1]
        self.source.rebuild()
        self.engine.discover()
        self.campaign = self.engine.accept_request(queue(self.state, 'first'))
        self.at = datetime(2026, 12, 4, 7, tzinfo=timezone.utc)

    def clock(self, seconds=0):
        return patch('berean_translation.engine.now', return_value=(self.at + timedelta(seconds=seconds)).isoformat())

    def batch(self):
        return next(batch for batch in self.state.batches() if batch['campaign'] == self.campaign['id'])

    def task(self):
        return self.state.read(f'state/tasks/{self.campaign["tasks"][0]}/task.json')

    def reservation(self):
        return self.state.read(f'state/campaigns/{self.campaign["id"]}.json')['reserved_usd']

    def test_rejected_creation_resumes_after_restart_without_reupload_or_reservation(self):
        attempts = []
        create = self.provider.create
        def initially_limited(*args):
            attempts.append(args)
            if len(attempts) == 1:
                raise BatchCreationDeferred(120)
            return create(*args)
        self.provider.create = initially_limited
        with self.clock():
            self.engine.prepare()
        rejected = self.batch()
        original_file = rejected['input_file_id']
        reservation = self.reservation()
        self.assertEqual(rejected['status'], 'prepared')
        self.assertNotIn('submission_started_at', rejected)
        self.assertEqual(rejected['creation_rejections'][0]['submission_started_at'], self.at.isoformat())
        self.assertEqual(self.task()['translation_attempts'], 1)
        self.assertEqual(self.provider.upload_calls, 1)
        self.assertEqual(len(attempts), 1)

        restarted = Engine(self.config, self.source.client, self.provider, self.git)
        with self.clock(119):
            restarted.collect()
        self.assertEqual(len(attempts), 1)
        with self.clock(120):
            restarted.collect()
        submitted = self.batch()
        self.assertEqual(submitted['status'], 'submitted')
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(submitted['input_file_id'], original_file)
        self.assertEqual(submitted['creation_rejections'], rejected['creation_rejections'])
        self.assertEqual(self.provider.upload_calls, 1)
        self.assertEqual(self.provider.create_calls, 1)
        self.assertEqual(self.task()['translation_attempts'], 1)
        self.assertEqual(self.reservation(), reservation)
        self.assertNotIn('retry_not_before', submitted)

    def test_shared_backoff_does_not_block_collection_of_existing_remote_results(self):
        with self.clock():
            self.engine.prepare()
        first = self.batch()
        second_campaign = self.engine.accept_request(queue(self.state, 'second', languages='deu'))
        def limited(*args):
            raise BatchCreationDeferred(3600)
        self.provider.create = limited
        with self.clock():
            self.engine.prepare()
        second = next(batch for batch in self.state.batches() if batch['campaign'] == second_campaign['id'])
        self.assertEqual(second['status'], 'prepared')
        self.provider.complete_all()
        with self.clock(1):
            self.engine.collect()
        self.assertEqual(self.state.read(f'state/batches/{first["id"]}/batch.json')['status'], 'collected')
        self.assertEqual(self.task()['stage'], 'review1')
        self.assertIsNotNone(self.state.candidate(self.task()))
        uploads = self.provider.upload_calls
        # Pending review creation must respect the same provider deadline too.
        with self.clock(2):
            self.engine.prepare()
        self.assertEqual(self.provider.upload_calls, uploads)
        self.assertEqual(self.provider.create_calls, 1)

    def test_missing_retry_after_uses_exponential_backoff_without_retiring_request(self):
        attempts = []
        def limited(*args):
            attempts.append(args)
            raise BatchCreationDeferred(None)
        self.provider.create = limited
        with self.clock():
            self.engine.prepare()
        reservation = self.reservation()
        self.assertEqual(datetime.fromisoformat(self.batch()['retry_not_before']), self.at + timedelta(seconds=60))
        with self.clock(59):
            self.engine.collect()
        self.assertEqual(len(attempts), 1)
        with self.clock(60):
            self.engine.collect()
        self.assertEqual(datetime.fromisoformat(self.batch()['retry_not_before']), self.at + timedelta(seconds=180))
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.batch()['status'], 'prepared')
        self.assertEqual(len(self.batch()['creation_rejections']), 2)
        self.assertEqual(self.reservation(), reservation)
        self.assertEqual(self.provider.upload_calls, 1)

    def test_quota_rejection_is_explicit_and_reuses_request_after_access_returns(self):
        create = self.provider.create
        def blocked(*args):
            raise BatchCreationBlocked(None, 'credit_balance_exhausted')
        self.provider.create = blocked
        with self.clock():
            self.engine.prepare()
        rejected = self.batch()
        self.assertEqual(rejected['status'], 'prepared')
        self.assertTrue(rejected['provider_action_required'])
        self.assertEqual(rejected['creation_rejection_code'], 'credit_balance_exhausted')
        self.assertEqual(self.state.read('state/provider-backoff.json')['reason'], 'provider_account_limit')
        self.assertEqual(datetime.fromisoformat(rejected['retry_not_before']), self.at + timedelta(hours=1))
        self.state.write('state/report-generation.json', {'generated_at': self.at.isoformat()})
        self.state.derive(self.config)
        status = self.state.path('STATUS.md').read_text()
        self.assertIn('Provider creation backoff: `credit_balance_exhausted`', status)
        self.assertIn('Check provider account quota or billing settings.', status)
        self.assertNotIn('Submission remains uncertain.', status)
        self.provider.create = create  # The fixture provider now permits creation.
        with self.clock(3600):
            self.engine.collect()
        self.assertEqual(self.batch()['status'], 'submitted')
        self.assertNotIn('provider_action_required', self.batch())
        self.assertEqual(self.provider.upload_calls, 1)
        self.assertEqual(self.provider.create_calls, 1)
        self.state.write('state/report-generation.json', {
            'generated_at': (self.at + timedelta(hours=1)).isoformat()})
        self.state.derive(self.config)
        status = self.state.path('STATUS.md').read_text()
        self.assertNotIn('Provider creation backoff:', status)
        self.assertNotIn('Creation was rejected with HTTP 429', status)

    def test_server_error_remains_unknown_and_never_gets_a_blind_create_retry(self):
        attempts = []
        def failing(*args):
            attempts.append(args)
            raise ReturnedAPIError(500)
        self.provider.create = failing
        with self.clock():
            self.engine.prepare()
        self.assertEqual(self.batch()['status'], 'submission_unknown')
        self.assertIsNone(self.state.read('state/provider-backoff.json'))
        with self.clock(3600):
            self.engine.collect()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.batch()['status'], 'submission_unknown')
        self.assertNotIn('Sensitive fixture', self.state.path(f'state/batches/{self.batch()["id"]}/batch.json').read_text())

    def test_lost_success_is_reconciled_even_during_an_unrelated_backoff(self):
        self.provider.raise_create = 'after'
        with self.clock():
            self.engine.prepare()
        self.assertEqual(self.batch()['status'], 'submission_unknown')
        self.state.write('state/provider-backoff.json', {
            'retry_not_before': (self.at + timedelta(hours=1)).isoformat()})
        with self.clock(1):
            self.engine.collect()
        self.assertEqual(self.batch()['status'], 'submitted')
        self.assertEqual(self.provider.create_calls, 1)


if __name__ == '__main__':
    unittest.main()
