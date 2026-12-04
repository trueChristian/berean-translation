"""Continue unfinished translations using new, auditable successor tasks.

Terminal attempts remain immutable. A failed response is never a publication:
the successor still follows ordinary generation, validation and independent
review. Only unresolved external work, cancellation and editorial ownership
prevent a new attempt; retry counts and elapsed time do not retire a pair.
"""
from __future__ import annotations

from .common import ContractError, json_hash
from . import continuation, downstream, spending


CURRENT_PROMPT_VERSION = '2.0.0'
TERMINAL_PROVIDER_STATUSES = {'completed', 'failed', 'expired', 'cancelled'}
COLLECTED_BATCH_STATUSES = {'collected', 'results_invalid'}
UNSUBMITTED_BATCH_STATUSES = {'cancelled_before_submission', 'upload_failed'}
OUTPUT_FAILURES = {'truncated', 'invalid_response', 'invalid_result',
                   'incomplete_review', 'candidate_size_limit'}
RETURNED_RESPONSE_OUTCOMES = {'content_filter', 'provider_refusal', 'truncated',
                             'structured_response', 'invalid_response', 'provider_error',
                             'invalid_result'}


def validate_policy(config):
    """Resolve the existing registered models used after a failed recovery.

    Repositories without the new setting retain their configured recovery models;
    there is no implicit API model, pricing entry or provider change.
    """
    fallback = config.runtime.get('automatic_downstream_recovery', {})
    value = config.runtime.get('automatic_recovery', {
        'model': fallback.get('model', config.runtime.get('default_model')),
        'review_model': fallback.get('review_model', config.runtime.get('default_review_model')),
    })
    if (not isinstance(value, dict) or set(value) != {'model', 'review_model'}
            or any(not isinstance(value[key], str) for key in value)):
        raise ContractError('Automatic recovery requires registered generation and review models')
    for key in value:
        config.model(value[key])
    return value


def _history(state, previous):
    # Imported at call time because autonomous delegates stage selection here.
    from .autonomous import prior_chain
    return [task for task in prior_chain(state, previous)
            if task['translation_key'] == previous['translation_key']]


def cancelled(state, previous):
    """Keep explicit cancellation effective across later English revisions."""
    if previous.get('status') == 'cancelled':
        return True
    campaign = state.read(f'state/campaigns/{previous["campaign"]}.json', {})
    return bool(campaign.get('cancel_requested') or campaign.get('status') in
                ('cancelled', 'acceptance_aborting', 'acceptance_aborted'))


def _legacy_outcome_known(state, previous):
    """Use stored evidence to distinguish a missing result from a live request.

An absent row from a definitively ended batch can receive a new successor. A
submission whose existence is unknown must be reconciled by the collector; a
failed lookup or missing archive is not evidence that no request was made.
    """
    stage = previous.get('stage', '')
    attempt = state.read(f'state/tasks/{previous["id"]}/attempts/{stage}.json', {})
    response = attempt.get('response') if isinstance(attempt, dict) else None
    if isinstance(response, dict) and response.get('outcome') in RETURNED_RESPONSE_OUTCOMES:
        return True
    result = state.read(f'state/tasks/{previous["id"]}/results/{stage}.json')
    if isinstance(result, dict) and 'result' in result:
        return True
    related = [batch for batch in state.batches()
               if previous['id'] in batch.get('tasks', ()) and batch.get('stage') == stage]
    if not related:
        return False
    for batch in related:
        if batch.get('status') in UNSUBMITTED_BATCH_STATUSES:
            if (batch.get('remote_id') or
                    batch.get('submission_started_at') and not batch.get('create_not_called')):
                return False
            continue
        if (batch.get('remote_status') not in TERMINAL_PROVIDER_STATUSES
                or batch.get('status') not in COLLECTED_BATCH_STATUSES):
            return False
    return True


def _ambiguous_legacy_outcome(previous):
    if previous.get('failure_kind'):
        return False
    failure = previous.get('failure', '')
    return ('Missing, ambiguous, or truncated model response' in failure
            or 'Missing batch result' in failure
            or previous.get('provider_failure', {}).get('code') == 'provider_error')


def _stalled_candidate(state, previous, candidate, history):
    """A repeated defect calls for a fresh translation, not another stop flag."""
    if not any(task.get('autonomous_recovery') or task.get('downstream_recovery') for task in history):
        return False
    source = None
    current_anchors = None
    for older in history[1:]:
        old_candidate = state.candidate(older)
        if downstream.usable_candidate(old_candidate) and json_hash(candidate) == json_hash(old_candidate):
            return True
        if older.get('failure_kind') != 'quality_rejection':
            continue
        if source is None:
            source = state.source(previous)
            current_anchors = continuation.anchors(previous, source)
        old_anchors = continuation.anchors(older, source)
        if current_anchors and old_anchors and any(
                a in b or b in a for a in current_anchors for b in old_anchors):
            return True
    return False


def select_stage(state, previous, *, prompt_version=CURRENT_PROMPT_VERSION):
    """Choose the smallest useful next step without modifying saved evidence."""
    from .autonomous import uses_current_review

    if cancelled(state, previous):
        return None, 'cancelled_by_owner'
    if previous.get('batch'):
        return None, 'provider_outcome_unresolved'
    if previous.get('status') not in ('not_ready', 'budget_blocked', 'source_error'):
        return None, 'terminal_outcome_requires_attention'
    if _ambiguous_legacy_outcome(previous) and not _legacy_outcome_known(state, previous):
        return None, 'legacy_response_outcome_unknown_requires_owner_attention'

    candidate = state.candidate(previous)
    usable = downstream.usable_candidate(candidate) and previous.get('translation_model_actual')
    if not usable:
        return 'translate', None
    if not uses_current_review(state, previous, prompt_version):
        # Reassess paid historical candidates before buying a new translation.
        return 'review1', None

    kind = previous.get('failure_kind')
    stage = previous.get('stage')
    history = _history(state, previous)
    quality = kind == 'quality_rejection' or 'Final review failed' in previous.get('failure', '')
    if quality:
        return ('translate' if _stalled_candidate(state, previous, candidate, history) else 'correct'), None
    if spending.budget_only(previous) and stage in ('translate', 'review1', 'correct', 'review2'):
        return stage, None

    if stage in ('review1', 'review2'):
        # Incomplete and overlong negative reports still contain useful defects.
        # Preserve them as repair evidence, never reinterpret them as a pass.
        if kind == 'incomplete_review' and previous.get('findings'):
            return 'correct', None
        archived = state.read(f'state/tasks/{previous["id"]}/results/{stage}.json', {})
        result = archived.get('result') if isinstance(archived, dict) else None
        if (kind == 'invalid_result' and isinstance(result, dict)
                and result.get('passed') is False and result.get('findings')):
            return 'correct', None
        # Once independent recovery reviews have repeatedly failed on this same
        # candidate, return to generation instead of buying identical reviews.
        review_failures = [task for task in history
                           if str(task.get('stage', '')).startswith('review')
                           and task.get('failure_kind') not in (None, 'quality_rejection')]
        if len(review_failures) >= 2 and _stalled_candidate(state, previous, candidate, history):
            return 'translate', None
        # A review response failure says nothing about an otherwise usable
        # candidate. Reuse that candidate with a stronger/expanded review.
        return stage, None
    # Invalid generation with a usable candidate gets a full correction. A
    # known provider refusal receives the ordinary task without special prompts.
    return 'correct', None


def execution_overrides(config, state, previous):
    """Freeze stronger models and adequate output room for the new successor.

Escalation changes the next campaign, never a paid request already in history.
Technical output failures increase the matching stage's allowance only, bounded
by the selected model's registered capability. Quality rejection alone does not
inflate token allowances.
    """
    settings = config.runtime['automatic_downstream_recovery']
    escalation = validate_policy(config)
    history = _history(state, previous)
    retrying_recovery = any(task.get('autonomous_recovery') or task.get('downstream_recovery')
                           for task in history)
    stronger_already_used = any(
        task.get('model') == settings['model'] or task.get('review_model') == settings['review_model']
        or task.get('model') == escalation['model'] or task.get('review_model') == escalation['review_model']
        for task in history)
    selected = escalation if (retrying_recovery or stronger_already_used or downstream.refusal(previous)) else settings
    result = {key: selected[key] for key in ('model', 'review_model')}
    result.update(max_output_tokens=settings['max_output_tokens'],
                  review_output_tokens=settings['review_output_tokens'])
    old_campaign = state.read(f'state/campaigns/{previous["campaign"]}.json', {})
    for field in ('max_output_tokens', 'review_output_tokens'):
        old_limit = old_campaign.get(field)
        if type(old_limit) is int and old_limit > 0:
            result[field] = max(result[field], old_limit)
    if previous.get('failure_kind') in OUTPUT_FAILURES:
        field = 'review_output_tokens' if str(previous.get('stage', '')).startswith('review') else 'max_output_tokens'
        old_limit = old_campaign.get(field, result[field])
        if type(old_limit) is int and old_limit > 0:
            result[field] = max(result[field], old_limit * 2)
    for field, role in (('max_output_tokens', 'model'), ('review_output_tokens', 'review_model')):
        result[field] = min(result[field], config.model(result[role])['max_output_tokens'])
    return result
