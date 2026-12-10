"""Continue validated collection windows without relying solely on cron delivery.

This module reads durable state and dispatches an existing trusted-main workflow.
It never changes translation history or calls the model provider.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
from urllib.error import HTTPError

from . import autonomous, downstream, manual_admission, monthly_budget, submission_pacing
from .common import ContractError, json_hash, read_json
from .engine import Engine
from .queue import github_request
from .state import TERMINAL

WORKER = 'ai-worker.yml'
DISCOVERY = 'ai-discover.yml'
WRITERS = (WORKER, DISCOVERY)
WRITER_JOBS = {WORKER: 'worker', DISCOVERY: 'discover'}
STALE_DISPATCH_AGE = timedelta(hours=1)
ACTIONS_BOT = {'id': 41898282, 'login': 'github-actions[bot]', 'type': 'Bot'}


def _submittable(config, campaign):
    if campaign.get('cancel_requested') or campaign.get('dry_run'):
        return False
    if campaign.get('autonomous'):
        return autonomous.enabled(config) and campaign.get('automatic_acceptance_complete') is True
    if campaign.get('downstream_recovery'):
        return (campaign.get('downstream_acceptance_complete') is True
                and downstream.submission_enabled(config, campaign))
    return True


def work_reason(engine, *, at=None):
    """Find work the normal collector can advance; counters alone are insufficient."""
    config, state = engine.config, engine.state
    campaigns = {c['id']: c for c in state.campaigns()}
    tasks = state.tasks()
    by_id = {t['id']: t for t in tasks}
    batches = state.batches()
    for batch in batches:
        # Cancellation still needs collection and usage accounting. An uncertain
        # creation alone never authorizes another create or a perpetual loop.
        if batch['status'] in ('submitted', 'cancelling') and batch.get('remote_id'):
            return 'submitted_batches'
    if not submission_pacing.ready(config, state, at=at, batches=batches):
        return None  # Scheduled fallback revisits a queue waiting only for pacing.
    budget = monthly_budget.snapshot(config, state, at=at, batches=batches)
    if budget['enabled'] and (budget['issues'] or Decimal(budget['available_usd']) <= 0):
        return None  # Keep collection above; new purchases wait for released credit.
    # A received provider rejection temporarily prevents every new creation.
    # Keep collecting existing remote work above, but let the scheduled fallback
    # revisit a backoff-only queue instead of dispatching idle workers repeatedly.
    retry_not_before = state.read('state/provider-backoff.json', {}).get('retry_not_before')
    if retry_not_before is not None:
        try:
            deadline = datetime.fromisoformat(retry_not_before)
            if deadline.tzinfo is None:
                raise ValueError('missing timezone')
        except (TypeError, ValueError) as exc:
            raise ContractError('Provider retry deadline is invalid; do not guess permission to continue') from exc
        if deadline > (at or datetime.now(timezone.utc)):
            return None
    pending_prepared = False
    for batch in batches:
        campaign = campaigns.get(batch['campaign'], {})
        if batch['status'] == 'prepared' and _submittable(config, campaign):
            if any(not engine.human_protected(by_id[i]['language'], by_id[i]['article_id'])
                   for i in batch['tasks'] if i in by_id):
                pending_prepared = True
                if not budget['enabled']:
                    return 'prepared_batches'
                costs = monthly_budget.request_costs(state, batch)
                if costs[batch['custom_ids'][0]] <= Decimal(budget['available_usd']):
                    return 'prepared_batches'
    if pending_prepared:
        return None  # Existing payloads retain priority over new cheap work.
    ordered_tasks = sorted(tasks, key=lambda task: (task['campaign'], task['stage'],
        task['review_model'] if task['stage'].startswith('review') else task['model'], task['id']))
    for task in ordered_tasks:
        if (task['status'] == 'queued' and not task.get('batch')
                and _submittable(config, campaigns[task['campaign']])
                and manual_admission.admitted(state, task)
                and not engine.human_protected(task['language'], task['article_id'])):
            if budget['enabled']:
                from .requests import build_request
                try:
                    _, cost, _ = build_request(config, state, task, campaign=campaigns[task['campaign']])
                except ContractError:
                    return 'queued_tasks'  # Let the writer record its ordinary diagnostic.
                if Decimal(str(cost)) > Decimal(budget['available_usd']):
                    return None
            return 'queued_tasks'
    for campaign in campaigns.values():
        if campaign.get('cancel_requested') or campaign.get('dry_run'):
            continue
        if (campaign.get('autonomous') and autonomous.enabled(config)
                and not campaign.get('automatic_acceptance_complete')):
            return 'incomplete_automatic_admission'
        if (state.read(f'state/queue/{campaign["id"]}.json') is None
                or state.read(f'state/queue-errors/{campaign["id"]}.json') is not None):
            continue  # The collector only visits surviving, non-rejected requests.
        ledger = state.read(manual_admission.path(campaign['id']))
        if ledger:
            for entry in ledger['entries'].values():
                if (manual_admission._can_resume(entry)
                        and (entry['task_id'] not in by_id or 'resume_fields' in entry)
                        and not any(entry['task_id'] in b['tasks'] for b in batches)):
                    return 'manual_admission'
        elif manual_admission.legacy_targets(campaign):
            return 'manual_admission'
    automatic_room = autonomous.enabled(config) and autonomous.has_capacity(config, sum(
        t['status'] not in TERMINAL for t in tasks if t.get('autonomous')))
    articles = state.read('state/source.json', {}).get('articles', {})
    claims = manual_admission.claims(state, include_attention=True)
    for path in sorted((state.root / 'state/queue').glob('*.json')):
        if path.stem in campaigns or state.read(f'state/queue-errors/{path.stem}.json') is not None:
            continue
        request = read_json(path)
        if request.get('dry_run') or request.get('source_refresh'):
            continue
        if request.get('operation') == 'repair' and not request.get('manual_authorization'):
            continue
        if not request.get('autonomous'):
            return 'manual_request'
        if not automatic_room:
            continue
        for selection in autonomous.request_selections(request):
            article = articles.get(selection['article_id'])
            if article:
                spec, reason = autonomous.selection(engine, selection['language'], article,
                    by_id.get(selection['previous_task_id']), manual_claims=claims)
                if spec is not None and reason is None:
                    return 'pending_automatic_admission'
    if automatic_room:
        records = {(r['language'], r['article_id']): r for r in state.records()}
        for article in articles.values():
            for language in config.languages:
                previous = by_id.get(records.get((language, article['id']), {}).get('latest_task'))
                spec, reason = autonomous.selection(engine, language, article, previous, manual_claims=claims)
                if spec is not None and reason is None:
                    identity = 'auto-' + json_hash(spec)
                    if state.read(f'state/queue-errors/{identity}.json') is None:
                        return 'eligible_automatic_work'
    return None


def _stamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('timezone required')
        return parsed
    except (AttributeError, TypeError, ValueError) as exc:
        raise ContractError('GitHub returned an invalid workflow timestamp') from exc


def _trusted_discovery(run, repository):
    return (type(run.get('id')) is int and run['id'] > 0
            and run.get('head_branch') == 'main'
            and run.get('path') == f'.github/workflows/{DISCOVERY}'
            and all(isinstance(run.get(key), dict)
                    and run[key].get('full_name') == repository
                    for key in ('repository', 'head_repository')))


def _stale_bot_discovery(run, repository, at):
    """Only an untouched, jobless automatic discovery may be superseded."""
    if (not _trusted_discovery(run, repository) or run.get('status') != 'queued'
            or run.get('conclusion') is not None or run.get('event') != 'workflow_dispatch'
            or type(run.get('run_attempt')) is not int or run['run_attempt'] != 1
            or any(not isinstance(run.get(role), dict)
                   or any(run[role].get(key) != value for key, value in ACTIONS_BOT.items())
                   for role in ('actor', 'triggering_actor'))):
        return False
    try:
        return at - max(_stamp(run.get('created_at')), _stamp(run.get('updated_at'))) >= STALE_DISPATCH_AGE
    except ContractError:
        return False  # Unknown timestamps retain the ordinary pending-run guard.


def _newer_discovery(run, stale, repository):
    if (not _trusted_discovery(run, repository) or run['id'] == stale['id']
            or run.get('event') not in ('schedule', 'workflow_dispatch')
            or run.get('status') not in ('completed', 'in_progress')
            or run.get('conclusion') != ('success' if run['status'] == 'completed' else None)):
        return False
    try:
        return _stamp(run.get('created_at')) > _stamp(stale.get('created_at'))
    except ContractError:
        return False


def _successful_discovery_writer(run, jobs):
    """Overall green or skipped workflows do not prove that discovery ran."""
    writers = [job for job in jobs.get('jobs', []) if job.get('name') == WRITER_JOBS[DISCOVERY]]
    if (len(writers) != 1 or writers[0].get('status') != 'completed'
            or writers[0].get('conclusion') != 'success'
            or type(writers[0].get('id')) is not int or writers[0]['id'] <= 0
            or writers[0].get('run_id') != run['id']):
        return None
    try:
        if _stamp(writers[0].get('completed_at')) < _stamp(run.get('created_at')):
            return None
    except ContractError:
        return None
    return writers[0]


def _jobless(jobs):
    return type(jobs.get('total_count')) is int and jobs['total_count'] == 0 and jobs.get('jobs') == []


def continue_collection(config, environment, transport=github_request, *, now=None):
    """Continue after a validated collector or discovery releases its writer lock.

    A discovery dispatched with GITHUB_TOKEN cannot rely on a subsequent
    workflow_run event to restart collection. Both writers therefore hand off
    explicitly; discovery always returns to collection, never to itself.
    """
    result = {'dispatched': False}
    if not config.runtime.get('automatic_collection_continuation', True):
        return {**result, 'reason': 'continuation_disabled'}
    repository = environment.get('GITHUB_REPOSITORY', '')
    run_id = environment.get('GITHUB_RUN_ID', '')
    workflow_ref = environment.get('GITHUB_WORKFLOW_REF')
    current_workflow = next((workflow for workflow in WRITERS
        if workflow_ref == f'{repository}/.github/workflows/{workflow}@refs/heads/main'), None)
    if (not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository)
            or not re.fullmatch(r'[1-9][0-9]*', run_id)
            or environment.get('GITHUB_REF') != 'refs/heads/main'
            or current_workflow is None
            or environment.get('GITHUB_EVENT_NAME') not in ('push', 'schedule', 'workflow_run', 'workflow_dispatch')
            or (current_workflow == DISCOVERY
                and environment.get('GITHUB_EVENT_NAME') not in ('schedule', 'workflow_dispatch'))
            or environment.get('OPERATION', 'collect') != 'collect'):
        raise ContractError('Collection continuation requires a trusted main collector or discovery run')
    token = environment.get('GH_TOKEN', '')
    if not token:
        raise ContractError('GITHUB_TOKEN is required for collection continuation')
    engine = Engine(config, None, None, None)
    if current_workflow == WORKER:
        last = engine.state.read('state/last-collection.json', {})
        if (last.get('operation') != 'collect' or not last.get('completed_at')
                or last.get('collection', {}).get('stop_reason') == 'provider_unavailable'):
            return {**result, 'reason': 'no_provider_collection'}
    current_time = now or datetime.now(timezone.utc)
    reason = work_reason(engine, at=current_time)
    if reason is None:
        return {**result, 'reason': 'no_actionable_work'}
    base = f'https://api.github.com/repos/{repository}'

    def request(method, path, data=None):
        try:
            return transport(method, base + path, token, data)
        except HTTPError as exc:
            # Never blindly retry a dispatch: a lost acknowledgment can mean it
            # succeeded. A visible failed handoff leaves cron/manual recovery.
            raise ContractError(f'Collection continuation rejected by GitHub ({exc.code})') from exc

    def current_run_ready():
        run = request('GET', f'/actions/runs/{run_id}')
        if (run.get('head_branch') != 'main' or run.get('path') != f'.github/workflows/{current_workflow}'
                or run.get('status') != 'in_progress'):
            return False
        jobs = request('GET', f'/actions/runs/{run_id}/jobs?per_page=100')['jobs']
        return any(j['name'] == WRITER_JOBS[current_workflow] and j['status'] == 'completed'
                   and j.get('conclusion') == 'success' for j in jobs)

    if request('GET', '')['default_branch'] != 'main' or not current_run_ready():
        return {**result, 'reason': 'collector_not_successful_or_cancelled'}
    histories = {}
    superseded = []

    def pending(workflow, run):
        return {**result, 'reason': ('discovery_already_pending' if workflow == DISCOVERY
                                    else 'collector_already_pending'),
                'blocking_run': {key: run.get(key) for key in
                                 ('id', 'status', 'created_at', 'updated_at', 'html_url')}}

    def superseding_discovery(run, runs):
        if not _stale_bot_discovery(run, repository, current_time):
            return None
        if not _jobless(request('GET', f'/actions/runs/{run["id"]}/jobs?per_page=100')):
            return None
        for newer in runs:
            if not _newer_discovery(newer, run, repository):
                continue
            jobs = request('GET', f'/actions/runs/{newer["id"]}/jobs?per_page=100')
            writer = _successful_discovery_writer(newer, jobs)
            if writer is not None:
                return {'run_id': run['id'], 'workflow': DISCOVERY,
                        'created_at': run['created_at'], 'updated_at': run['updated_at'],
                        'superseding_run_id': newer['id'], 'writer_job_id': writer['id'],
                        'writer_completed_at': writer['completed_at']}
        return None

    for workflow in WRITERS:
        definition = request('GET', f'/actions/workflows/{workflow}')
        if definition['state'] != 'active':
            if workflow == WORKER:
                return {**result, 'reason': 'collector_disabled'}
            if workflow == current_workflow:
                return {**result, 'reason': 'discovery_disabled'}
            continue
        runs = request('GET', f'/actions/workflows/{workflow}/runs?branch=main&per_page=100')['workflow_runs']
        histories[workflow] = runs
        for run in runs:
            if str(run['id']) == run_id or run['status'] == 'completed':
                continue
            if run['status'] in ('queued', 'pending', 'requested', 'waiting'):
                proof = superseding_discovery(run, runs) if workflow == DISCOVERY else None
                if proof is not None:
                    superseded.append(proof)
                    continue
                return pending(workflow, run)
            # Another run may only be finishing its handoff. It no longer owns
            # the writer lock, so inspect its writer job rather than run totals.
            jobs = request('GET', f'/actions/runs/{run["id"]}/jobs?per_page=100')['jobs']
            writers = [j for j in jobs if j['name'] == WRITER_JOBS[workflow]]
            if not writers or any(j['status'] != 'completed' for j in writers):
                return pending(workflow, run)
    target = WORKER
    if (current_workflow == WORKER and config.runtime.get('automatic_discovery')
            and DISCOVERY in histories):
        # Retry discovery no more than hourly, including failures. Continuous
        # collection must not depend on a separate cron to notice new English.
        attempts = histories[DISCOVERY]
        if not attempts or current_time - max(_stamp(r['created_at']) for r in attempts) >= timedelta(hours=1):
            target = DISCOVERY
    if (target == WORKER and reason in ('manual_request', 'manual_admission',
            'pending_automatic_admission', 'eligible_automatic_work')
            and engine.state.read('state/discovery-status.json', {}).get('status') == 'held'):
        return {**result, 'reason': 'source_discovery_requires_attention'}
    # A stale dispatch may start, be retried by a person, or change while its
    # superseding writer is inspected. Recheck the exact evidence before POST.
    # The normal shared writer lock still serializes any later start race.
    for proof in superseded:
        stale = request('GET', f'/actions/runs/{proof["run_id"]}')
        if (stale.get('id') != proof['run_id']
                or not _stale_bot_discovery(stale, repository, current_time)
                or any(stale.get(key) != proof[key] for key in ('created_at', 'updated_at'))
                or not _jobless(request('GET', f'/actions/runs/{proof["run_id"]}/jobs?per_page=100'))):
            return pending(DISCOVERY, stale)
        newer = request('GET', f'/actions/runs/{proof["superseding_run_id"]}')
        if (newer.get('id') != proof['superseding_run_id']
                or not _newer_discovery(newer, stale, repository)):
            return pending(DISCOVERY, stale)
        writer = _successful_discovery_writer(newer,
            request('GET', f'/actions/runs/{proof["superseding_run_id"]}/jobs?per_page=100'))
        if (writer is None or writer['id'] != proof['writer_job_id']
                or writer['completed_at'] != proof['writer_completed_at']):
            return pending(DISCOVERY, stale)
    if not current_run_ready():
        return {**result, 'reason': 'collector_cancelled_before_dispatch'}
    payload = {'ref': 'main', 'inputs': {'operation': 'collect'}} if target == WORKER else {'ref': 'main'}
    request('POST', f'/actions/workflows/{target}/dispatches', payload)
    return {'dispatched': True, 'workflow': target, 'ref': 'main', 'reason': reason,
            **({'ignored_superseded_discoveries': superseded} if superseded else {})}
