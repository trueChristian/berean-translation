"""Offline monthly spending arithmetic and immutable evidence accounting."""
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from berean_translation import monthly_budget
from berean_translation.common import ContractError, canonical, digest
from berean_translation.requests import reserve_cost, usage_cost
from berean_translation.state import State


NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)  # Exactly halfway through December.
MODEL = {'api_model':'fixture-model', 'input_batch_usd_per_million':1,
         'cached_input_batch_usd_per_million':0.1, 'cache_write_batch_usd_per_million':1.25,
         'output_batch_usd_per_million':2, 'max_output_tokens':1000000, 'context_tokens':2000000}


class MonthlyBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = State(self.root)
        self.config = SimpleNamespace(runtime={'monthly_budget_usd':120})
        self.engine = SimpleNamespace(config=self.config, state=self.state)

    def batch(self, identity='batch-1', *, count=1, stage='translate', status='collected',
              created='2026-12-02T00:00:00+00:00', ended='2026-12-02T01:00:00+00:00',
              campaign_kind='manual'):
        campaign_id = 'campaign-' + identity
        campaign = {'id':campaign_id, 'models':{'fixture-model':copy.deepcopy(MODEL)}}
        if campaign_kind != 'manual':
            campaign[campaign_kind] = True
        self.state.save_campaign(campaign)
        tasks = [identity + '-task-' + str(i) for i in range(count)]
        rows = []
        for task_id in tasks:
            self.state.save_task({'id':task_id, 'campaign':campaign_id,
                'model':'fixture-model', 'review_model':'fixture-model', 'models':copy.deepcopy(campaign['models'])})
            rows.append({'custom_id':task_id + ':' + stage, 'method':'POST', 'url':'/v1/chat/completions',
                         'body':{'model':'fixture-model', 'messages':[{'role':'user', 'content':'Complete article'}],
                                 'max_completion_tokens':1000000}})
            if status == 'collected':
                self.state.write(f'state/tasks/{task_id}/attempts/{stage}.json', {
                    'stage':stage, 'received_at':ended,
                    'response':{'model':'fixture-model', 'usage':{'prompt_tokens':200, 'completion_tokens':100}}})
        payload = b''.join(canonical(row) + b'\n' for row in rows)
        cost = sum((Decimal(str(reserve_cost(MODEL, len(canonical(row['body']))+4096,
                                             row['body']['max_completion_tokens']))) for row in rows), Decimal(0))
        batch = {'id':identity, 'campaign':campaign_id, 'model':'fixture-model', 'stage':stage,
                 'status':status, 'tasks':tasks, 'custom_ids':[row['custom_id'] for row in rows],
                 'created_at':created, 'payload_sha256':digest(payload), 'reserved_usd':float(cost)}
        if status != 'prepared':
            batch['submission_started_at'] = created
            if status != 'submission_unknown':
                batch['remote_id'] = 'remote-' + identity
                batch['remote_status'] = 'completed' if status == 'collected' else 'in_progress'
                batch['remote_created_at'] = int(datetime.fromisoformat(created).timestamp())
            if status == 'collected':
                batch['collected_at'] = batch['completed_at'] = ended
                batch['remote_completed_at'] = int(datetime.fromisoformat(ended).timestamp())
        target = self.state.path(f'state/batches/{identity}/input.jsonl')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        self.state.save_batch(batch)
        return batch

    def snapshot(self, **kwargs):
        return monthly_budget.snapshot(self.config, self.state, at=kwargs.pop('at', NOW), **kwargs)

    def amount(self, value, key):
        return Decimal(value[key])

    def test_continuous_release_uses_actual_month_length_and_utc(self):
        for at, expected in (
                ('2026-12-01T00:00:00+00:00', '0.000000'),
                ('2026-12-16T12:00:00+00:00', '60.000000'),
                ('2026-12-16T14:00:00+02:00', '60.000000'),
                ('2027-02-15T00:00:00+00:00', '60.000000'),
                ('2028-02-15T12:00:00+00:00', '60.000000')):
            with self.subTest(at=at):
                result = self.snapshot(at=at)
                self.assertEqual(result['released_usd'], expected)
        before = self.snapshot(at='2026-12-31T23:59:59.999999+00:00')
        self.assertLess(self.amount(before, 'released_usd'), Decimal(120))
        self.assertEqual(self.snapshot(at='2027-01-01T00:00:00+00:00')['released_usd'], '0.000000')

    def test_disabled_policy_does_not_scan_history_and_invalid_limits_are_rejected(self):
        for value in (None,):
            self.config.runtime['monthly_budget_usd'] = value
            with patch.object(self.state, 'path', side_effect=AssertionError('Disabled policy must not read')):
                self.assertTrue(self.snapshot()['affordable'])
        del self.config.runtime['monthly_budget_usd']
        self.assertFalse(self.snapshot()['enabled'])
        for value in (0, -1, True, 'NaN', float('inf'), 'unknown', '120.0000001'):
            with self.subTest(value=value):
                self.config.runtime['monthly_budget_usd'] = value
                with self.assertRaises(ContractError):
                    self.snapshot()

    def test_exact_microdollar_affordability_and_next_opening(self):
        self.assertTrue(monthly_budget.affordable(self.config, self.state, '60', at=NOW))
        self.assertFalse(monthly_budget.affordable(self.config, self.state, '60.000001', at=NOW))
        result = self.snapshot(cost='60.000001')
        opening = datetime.fromisoformat(result['next_eligible_at'])
        self.assertGreater(opening, NOW)
        self.assertFalse(monthly_budget.affordable(self.config, self.state, '60.000001', at=opening-timedelta(microseconds=1)))
        self.assertTrue(monthly_budget.affordable(self.config, self.state, '60.000001', at=opening))
        self.assertIsNone(self.snapshot(cost=121)['next_eligible_at'])
        # Full release belongs to the next month, whose allowance restarts at
        # zero. Do not advertise midnight as an opening for an entire-month cost.
        self.assertIsNone(self.snapshot(cost=120)['next_eligible_at'])

    def test_every_campaign_type_and_paid_stage_uses_frozen_usage_prices(self):
        expected = Decimal(0)
        for kind in ('manual', 'autonomous', 'downstream_recovery'):
            for stage in ('translate', 'review1', 'correct', 'review2'):
                batch = self.batch(kind + '-' + stage, campaign_kind=kind, stage=stage)
                expected += Decimal(str(usage_cost(MODEL, {'prompt_tokens':200, 'completion_tokens':100})))
        result = self.snapshot()
        self.assertEqual(self.amount(result, 'priced_usage_usd'), expected)
        self.assertEqual(result['reserved_usd'], '0.000000')
        self.assertEqual(result['issues'], [])
        self.config.models = {'fixture-model':{'output_batch_usd_per_million':999999}}
        self.assertEqual(self.snapshot()['committed_usd'], result['committed_usd'])

    def test_partial_batch_settlement_keeps_only_unknown_request_bounds(self):
        batch = self.batch(count=3)
        costs = monthly_budget.request_costs(self.state, batch)
        self.state.path(f'state/tasks/{batch["tasks"][1]}/attempts/translate.json').unlink()
        self.state.write(f'state/tasks/{batch["tasks"][2]}/attempts/translate.json', {
            'stage':'translate', 'response':{'model':None, 'usage':{}}})
        result = self.snapshot()
        self.assertEqual(result['priced_usage_usd'], '0.000450')
        expected = sum((costs[key] for key in batch['custom_ids'][1:]), Decimal(0))
        self.assertEqual(self.amount(result, 'reserved_usd'), expected)
        self.assertLess(expected, Decimal(str(batch['reserved_usd'])))
        self.assertEqual(result['unknown_batch_ids'], [batch['id']])

    def test_zero_reported_usage_is_distinct_from_missing_usage(self):
        batch = self.batch()
        path = f'state/tasks/{batch["tasks"][0]}/attempts/translate.json'
        for usage, expected in (({'prompt_tokens':0, 'completion_tokens':0}, '0.000000'),
                                ({}, None), ({'prompt_tokens':0}, None)):
            with self.subTest(usage=usage):
                self.state.write(path, {'stage':'translate', 'response':{'model':'fixture-model', 'usage':usage}})
                state = State(self.root)
                result = monthly_budget.snapshot(self.config, state, at=NOW)
                if expected is not None:
                    self.assertEqual(result['committed_usd'], expected)
                else:
                    self.assertEqual(self.amount(result, 'reserved_usd'), monthly_budget.batch_cost(state, batch))

    def test_active_cancelled_and_unknown_work_keep_exposure_while_unsubmitted_work_is_free(self):
        exposure = Decimal(0)
        for status in ('submitted', 'cancelling', 'submission_unknown'):
            batch = self.batch(status, status=status)
            exposure += monthly_budget.batch_cost(self.state, batch)
        prepared = self.batch('prepared', status='prepared')
        prepared['input_file_id'] = 'already-uploaded'
        prepared['creation_rejections'] = [{'http_status':429}]
        self.state.save_batch(prepared)
        result = self.snapshot(exclude_batch='submitted')
        self.assertEqual(self.amount(result, 'reserved_usd'), exposure)
        self.assertNotIn('prepared', result['unknown_batch_ids'])

    def test_old_terminal_unknown_usage_does_not_become_permanent_debt(self):
        for legacy in (False, True):
            batch = self.batch('old-' + str(legacy), created='2026-09-29T00:00:00+00:00',
                               ended='2026-09-30T00:00:00+00:00')
            self.state.path(f'state/tasks/{batch["tasks"][0]}/attempts/translate.json').unlink()
            if legacy:
                del batch['remote_completed_at']
                del batch['collected_at']
                self.state.save_batch(batch)
        result = self.snapshot()
        self.assertEqual(result['committed_usd'], '0.000000')
        self.assertEqual(result['issues'], [])

    def test_unresolved_prior_month_work_and_completed_boundary_overlap_count(self):
        unresolved = self.batch('old-unknown', status='submission_unknown', created='2026-10-15T00:00:00+00:00')
        self.batch('overlap', created='2026-11-30T23:55:00+00:00', ended='2026-12-01T00:05:00+00:00')
        result = self.snapshot()
        self.assertEqual(result['priced_usage_usd'], '0.000450')
        self.assertEqual(self.amount(result, 'reserved_usd'), monthly_budget.batch_cost(self.state, unresolved))
        january = self.snapshot(at='2027-01-16T12:00:00+00:00')
        self.assertEqual(january['priced_usage_usd'], '0.000000')
        self.assertEqual(january['reserved_usd'], result['reserved_usd'])

    def test_bad_current_evidence_holds_spending_visibly_without_changing_state(self):
        changes = ('missing_input', 'wrong_hash', 'wrong_custom_ids', 'wrong_task_model',
                   'missing_prices', 'null_models', 'short_reservation', 'bad_timestamp', 'false_old_end')
        for change in changes:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                original_root, original_state = self.root, self.state
                self.root, self.state = Path(directory), State(Path(directory))
                try:
                    batch = self.batch()
                    if change == 'missing_input':
                        self.state.path(f'state/batches/{batch["id"]}/input.jsonl').unlink()
                    elif change == 'wrong_hash':
                        batch['payload_sha256'] = '0' * 64
                    elif change == 'wrong_custom_ids':
                        batch['custom_ids'] = ['another:translate']
                    elif change == 'wrong_task_model':
                        task = self.state.read(f'state/tasks/{batch["tasks"][0]}/task.json')
                        task['models']['fixture-model']['output_batch_usd_per_million'] = 100
                        self.state.save_task(task)
                    elif change in ('missing_prices', 'null_models'):
                        campaign = self.state.read(f'state/campaigns/{batch["campaign"]}.json')
                        campaign['models'] = None if change == 'null_models' else {}
                        self.state.save_campaign(campaign)
                    elif change == 'short_reservation':
                        batch['reserved_usd'] = 0
                    elif change == 'bad_timestamp':
                        batch['submission_started_at'] = 'unknown'
                    else:
                        batch['remote_completed_at'] = int(datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp())
                    self.state.save_batch(batch)
                    before = {p.relative_to(self.root):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
                    result = self.snapshot()
                    self.assertFalse(result['affordable'])
                    self.assertEqual(result['available_usd'], '0.000000')
                    self.assertTrue(result['issues'])
                    self.assertEqual({p.relative_to(self.root):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}, before)
                finally:
                    self.root, self.state = original_root, original_state

    def test_reservation_is_idempotent_preserves_payload_and_requires_available_allowance(self):
        batch = self.batch(status='prepared')
        original = self.state.path(f'state/batches/{batch["id"]}/input.jsonl').read_bytes()
        self.assertFalse(monthly_budget.reserve(self.engine, batch, at='2026-12-01T00:00:00+00:00'))
        self.assertNotIn('monthly_budget_reservations', batch)
        self.assertTrue(monthly_budget.reserve(self.engine, batch, at=NOW))
        self.assertTrue(monthly_budget.reserve(self.engine, batch, at=NOW))
        self.assertEqual(len(batch['monthly_budget_reservations']), 1)
        self.assertEqual(batch['monthly_budget_reservations'][0]['amount_usd'], format(monthly_budget.batch_cost(self.state, batch), '.6f'))
        self.assertEqual(original, self.state.path(f'state/batches/{batch["id"]}/input.jsonl').read_bytes())
        self.assertEqual(self.state.read(monthly_budget.POLICY_PATH), monthly_budget.POLICY)
        self.assertFalse(monthly_budget.ensure_policy(self.engine))
        self.assertFalse(hasattr(self.engine, 'checkpoint'))  # Helpers never checkpoint or contact a provider.

    def test_intent_reservation_survives_restart_and_cannot_be_excluded(self):
        batch = self.batch(status='prepared')
        monthly_budget.reserve(self.engine, batch, at=NOW)
        batch.update(status='submitting', submission_started_at=NOW.isoformat())
        self.state.save_batch(batch)
        restarted = State(self.root)
        result = monthly_budget.snapshot(self.config, restarted, at=NOW, exclude_batch=batch['id'])
        self.assertEqual(self.amount(result, 'reserved_usd'), monthly_budget.batch_cost(restarted, batch))
        with self.assertRaises(ContractError):
            monthly_budget.reserve(self.engine, batch, at=NOW)

    def test_changed_reservation_evidence_and_excess_reported_usage_fail_closed(self):
        batch = self.batch(status='prepared')
        monthly_budget.reserve(self.engine, batch, at=NOW)
        batch.update(status='submission_unknown', submission_started_at=NOW.isoformat())
        batch['monthly_budget_reservations'][0]['amount_usd'] = '0.000001'
        self.state.save_batch(batch)
        self.assertTrue(self.snapshot()['issues'])
        self.assertFalse(self.snapshot()['affordable'])
        other = self.batch('impossible-usage')
        self.state.write(f'state/tasks/{other["tasks"][0]}/attempts/translate.json', {
            'stage':'translate', 'response':{'model':'fixture-model',
                'usage':{'prompt_tokens':999999999, 'completion_tokens':0}}})
        result = self.snapshot(batches=[other])
        self.assertTrue(result['issues'])
        self.assertEqual(result['available_usd'], '0.000000')

    def test_next_month_opening_excludes_proven_old_spend_but_retains_live_liabilities(self):
        self.config.runtime['monthly_budget_usd'] = 3
        batch = self.batch()
        self.state.write(f'state/tasks/{batch["tasks"][0]}/attempts/translate.json', {
            'stage':'translate', 'response':{'model':'fixture-model',
                'usage':{'prompt_tokens':200, 'completion_tokens':1000000}}})
        result = self.snapshot(cost=1)
        opening = datetime.fromisoformat(result['next_eligible_at'])
        self.assertEqual(opening, datetime(2027, 1, 11, 8, tzinfo=timezone.utc))
        self.assertTrue(self.snapshot(at=opening, cost=1)['affordable'])
        unknown = self.batch('unresolved', status='submission_unknown')
        result = self.snapshot(batches=[unknown], cost=1)
        self.assertIsNone(result['next_eligible_at'])

    def test_confirmed_rejection_and_proven_no_create_do_not_claim_a_charge(self):
        batch = self.batch(status='prepared')
        monthly_budget.reserve(self.engine, batch, at=NOW)
        batch['creation_rejections'] = [{'submission_started_at':NOW.isoformat(), 'http_status':429}]
        self.state.save_batch(batch)
        self.assertEqual(self.snapshot()['committed_usd'], '0.000000')
        batch.update(status='cancelled_before_submission', submission_started_at=NOW.isoformat(), create_not_called=True)
        self.state.save_batch(batch)
        self.assertEqual(self.snapshot()['committed_usd'], '0.000000')

    def test_unchanged_batch_assessments_are_cached_and_changed_batches_are_rebuilt(self):
        batch = self.batch()
        expected = self.snapshot()
        cache = self.state._monthly_budget_evidence
        with patch.object(cache, 'requests', side_effect=AssertionError('Do not rescan immutable request history')):
            self.assertEqual(self.snapshot(), expected)
        batch['status'] = 'submitted'
        self.state.save_batch(batch)
        result = self.snapshot()
        self.assertEqual(result['priced_usage_usd'], '0.000000')
        self.assertGreater(self.amount(result, 'reserved_usd'), Decimal(0))
        self.assertEqual(monthly_budget.snapshot(self.config, State(self.root), at=NOW), result)

    def test_policy_tampering_is_rejected_and_old_policy_is_untouched(self):
        historical = {'authorization':'old-owner-policy', 'budget_enforcement':'none'}
        self.state.write('state/policies/provider-managed-spending.json', historical)
        self.assertTrue(monthly_budget.ensure_policy(self.engine))
        self.assertEqual(self.state.read('state/policies/provider-managed-spending.json'), historical)
        self.state.write(monthly_budget.POLICY_PATH, {**monthly_budget.POLICY, 'version':99})
        with self.assertRaises(ContractError):
            monthly_budget.ensure_policy(self.engine)

    def test_candidate_cost_errors_use_the_runtime_contract_boundary(self):
        batch = self.batch(status='prepared')
        campaign = self.state.read(f'state/campaigns/{batch["campaign"]}.json')
        del campaign['models']['fixture-model']['output_batch_usd_per_million']
        self.state.save_campaign(campaign)
        task = self.state.read(f'state/tasks/{batch["tasks"][0]}/task.json')
        task['models'] = campaign['models']
        self.state.save_task(task)
        with self.assertRaises(ContractError):
            monthly_budget.request_costs(self.state, batch)


if __name__ == '__main__':
    unittest.main()
