"""Offline proofs that held work resumes without inventing publication passes."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from berean_translation import automatic_recovery, autonomous
from berean_translation.common import canonical
from berean_translation.validation import validate_repository
from support import A, drive, queue, setup


class AutomaticRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.config, self.state, self.upstream, self.provider,
         self.git, self.engine) = setup(self.root, review_contract_version=2)
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime['automatic_recovery'] = {
            'model': 'gpt-6-astra', 'review_model': 'gpt-6-astra'}
        self.upstream.articles = self.upstream.articles[:1]
        self.upstream.rebuild()
        self.engine.discover()

    def saved(self, *, kind='quality_rejection', stage='review2', candidate=True):
        campaign = self.engine.accept_request(queue(self.state, 'original'))
        task = self.state.read(f'state/tasks/{campaign["tasks"][0]}/task.json')
        if candidate:
            source = self.state.source(task)
            self.state.save_candidate(task, {
                'html': source['html'],
                **{key: source['article'].get(key) for key in ('title', 'subtitle', 'section')}})
        task.update(stage=stage, failure_kind=kind,
                    translation_model_actual='gpt-4.1-mini' if candidate else None)
        self.state.save_task(task)
        self.engine.finish(task, 'not_ready', 'Final review failed' if kind == 'quality_rejection' else 'Saved failure')
        return self.state.read(f'state/tasks/{task["id"]}/task.json'), campaign

    def automatic(self):
        self.config.runtime['autonomous_translation'].update(enabled=True, page_size=20, max_active_tasks=50)
        self.config.runtime['automatic_new_translation'] = True

    def successor(self, previous, *, kind=None, same_candidate=True):
        child = copy.deepcopy(previous)
        child.update(id='e' * 32, autonomous_recovery=True,
                     automatic_previous_task=previous['id'],
                     model='gpt-6.1-sol', review_model='gpt-6.1-sol')
        if kind is not None:
            child['failure_kind'] = kind
        self.state.save_task(child)
        candidate = self.state.candidate(previous)
        if candidate is not None:
            candidate = copy.deepcopy(candidate)
            if not same_candidate:
                candidate['title'] += ' repaired'
            self.state.save_candidate(child, candidate)
        return child

    def test_repeated_quality_failure_restarts_generation_without_changing_history(self):
        previous, _ = self.saved()
        child = self.successor(previous)
        before = canonical(self.state.read(f'state/tasks/{previous["id"]}/task.json'))
        self.assertEqual(automatic_recovery.select_stage(self.state, child), ('translate', None))
        execution = automatic_recovery.execution_overrides(self.config, self.state, child)
        self.assertEqual((execution['model'], execution['review_model']), ('gpt-6-astra', 'gpt-6-astra'))
        self.assertEqual(canonical(self.state.read(f'state/tasks/{previous["id"]}/task.json')), before)
        self.assertIsNone(self.state.record('afr', A)['published'])

    def test_repeated_source_findings_start_fresh_even_with_changed_candidate(self):
        previous, _ = self.saved()
        finding = {'severity': 'major', 'location': 'p', 'source_quote': 'Faith',
                   'translation_quote': 'different', 'suggested_fix': 'Restore the source meaning'}
        previous['findings'] = [finding]
        self.state.save_task(previous)
        child = self.successor(previous, same_candidate=False)
        self.assertEqual(automatic_recovery.select_stage(self.state, child), ('translate', None))

    def test_uncertain_progress_still_receives_a_real_correction(self):
        previous, _ = self.saved()
        child = self.successor(previous, same_candidate=False)
        child['findings'] = [{'severity': 'major', 'location': 'p', 'source_quote': '...',
                              'translation_quote': 'different', 'suggested_fix': 'Restore meaning'}]
        self.state.save_task(child)
        self.assertEqual(automatic_recovery.select_stage(self.state, child), ('correct', None))

    def test_recent_repeated_technical_failure_has_no_cooldown_or_attempt_hold(self):
        previous, _ = self.saved(kind='truncated', stage='translate', candidate=False)
        child = self.successor(previous)
        child['finished_at'] = '2026-12-04T07:00:00+00:00'
        self.state.save_task(child)
        self.assertEqual(automatic_recovery.select_stage(self.state, child), ('translate', None))
        self.assertEqual(automatic_recovery.execution_overrides(self.config, self.state, child)['model'], 'gpt-6-astra')

    def test_failed_review_reuses_saved_candidate_with_more_output_room(self):
        previous, campaign = self.saved(kind='truncated', stage='review1')
        campaign['review_output_tokens'] = 8192
        self.state.save_campaign(campaign)
        self.assertEqual(automatic_recovery.select_stage(self.state, previous), ('review1', None))
        result = automatic_recovery.execution_overrides(self.config, self.state, previous)
        self.assertEqual(result['review_output_tokens'], 16384)
        self.assertEqual(result['max_output_tokens'], 32768)
        self.assertEqual(result['model'], 'gpt-6.1-sol')

    def test_repeated_failed_reviews_stop_reviewing_identical_candidate(self):
        previous, _ = self.saved(kind='truncated', stage='review1')
        child = self.successor(previous)
        self.assertEqual(automatic_recovery.select_stage(self.state, child), ('translate', None))

    def test_partial_negative_review_gets_correction_and_never_publication(self):
        previous, _ = self.saved(kind='incomplete_review', stage='review1')
        previous['findings'] = [{'severity': 'major', 'location': 'p', 'source_quote': 'Faith',
                                'translation_quote': 'different', 'suggested_fix': 'Restore the meaning'}]
        self.state.save_task(previous)
        self.assertEqual(automatic_recovery.select_stage(self.state, previous), ('correct', None))
        self.assertIsNone(self.state.record('afr', A)['published'])

    def test_output_headroom_respects_model_limit_and_does_not_shrink_later(self):
        previous, campaign = self.saved(kind='truncated', stage='review1')
        previous.update(model='gpt-6.1-sol', review_model='gpt-6.1-sol')
        campaign['review_output_tokens'] = 100000
        self.state.save_campaign(campaign)
        execution = automatic_recovery.execution_overrides(self.config, self.state, previous)
        self.assertEqual(execution['review_output_tokens'], self.config.models['gpt-6-astra']['max_output_tokens'])
        previous['failure_kind'] = 'quality_rejection'
        self.assertEqual(automatic_recovery.execution_overrides(self.config, self.state, previous)['review_output_tokens'], 100000)

    def test_old_saved_candidate_gets_current_review_before_new_translation(self):
        previous, campaign = self.saved()
        campaign['prompt_version'] = '1.0.1'
        self.state.save_campaign(campaign)
        self.assertEqual(automatic_recovery.select_stage(self.state, previous), ('review1', None))

    def test_completed_missing_result_is_retryable_but_unknown_submission_is_not(self):
        previous, campaign = self.saved(kind=None, stage='translate', candidate=False)
        previous['failure'] = 'Missing batch result; remote batch ended as expired'
        self.state.save_task(previous)
        batch = {'id': 'terminal', 'campaign': campaign['id'], 'tasks': [previous['id']],
                 'stage': 'translate', 'status': 'collected', 'remote_status': 'expired', 'remote_id': 'batch-known'}
        self.state.save_batch(batch)
        self.assertEqual(automatic_recovery.select_stage(self.state, previous), ('translate', None))
        batch.update(status='submission_unknown', remote_status=None, remote_id=None,
                     submission_started_at='2026-12-03T12:00:00+00:00')
        self.state.save_batch(batch)
        self.state.write(f'state/tasks/{previous["id"]}/attempts/translate.json',
                         {'response': {'outcome': 'submission_unknown'}})
        self.assertEqual(automatic_recovery.select_stage(self.state, previous),
                         (None, 'legacy_response_outcome_unknown_requires_owner_attention'))
        self.assertEqual(self.provider.create_calls, 0)

    def test_cancellation_and_still_attached_batch_cannot_be_retried(self):
        previous, campaign = self.saved()
        previous['batch'] = 'pending'
        self.assertEqual(automatic_recovery.select_stage(self.state, previous), (None, 'provider_outcome_unresolved'))
        previous.pop('batch')
        campaign['cancel_requested'] = True
        self.state.save_campaign(campaign)
        self.assertEqual(automatic_recovery.select_stage(self.state, previous), (None, 'cancelled_by_owner'))

    def test_refusal_retries_ordinary_task_and_requires_real_passing_review(self):
        campaign = self.engine.accept_request(queue(self.state, 'original'))
        self.engine.prepare()
        self.provider.complete_all()
        for batch in self.provider.batches.values():
            output_id = batch['output_file_id']
            rows = [json.loads(line) for line in self.provider.files[output_id].splitlines()]
            for row in rows:
                row['response']['body']['choices'][0]['message'] = {'content': None, 'refusal': 'Fixture refusal'}
            self.provider.files[output_id] = b'\n'.join(canonical(row) for row in rows)
        self.engine.collect()
        previous = self.state.read(f'state/tasks/{campaign["tasks"][0]}/task.json')
        frozen = {path: path.read_bytes() for path in self.state.path(f'state/tasks/{previous["id"]}').rglob('*') if path.is_file()}
        self.assertEqual(previous['failure_kind'], 'provider_refusal')
        self.assertEqual(automatic_recovery.select_stage(self.state, previous), ('translate', None))
        self.assertIsNone(self.state.record('afr', A)['published'])
        self.automatic()
        self.engine.tick()
        successor = next(task for task in self.state.tasks() if task.get('automatic_previous_task') == previous['id'])
        self.assertEqual(successor['model'], 'gpt-6-astra')
        self.assertIsNone(self.state.record('afr', A)['published'])
        drive(self.engine, self.provider, ticks=5)
        self.assertEqual(self.state.record('afr', A)['published']['task'], successor['id'])
        successor_campaign = self.state.read(f'state/campaigns/{successor["campaign"]}.json')
        self.assertEqual(successor_campaign['prompts']['translation'], self.config.prompt('translation'))
        for path, content in frozen.items():
            self.assertEqual(path.read_bytes(), content)
        validate_repository(self.config)

    def test_human_editorial_authority_still_prevents_automatic_recovery(self):
        previous, _ = self.saved(kind='provider_refusal')
        self.automatic()
        article = self.state.read('state/source.json')['articles'][previous['article_id']]
        with patch.object(self.engine, 'human_protected', return_value=True):
            self.assertEqual(autonomous.selection(self.engine, 'afr', article, previous),
                             (None, 'human_reviewed_or_edited_protected'))
        self.assertEqual(self.provider.create_calls, 0)


if __name__ == '__main__':
    unittest.main()
