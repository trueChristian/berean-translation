"""Owner-authorized archive queue with provider-managed spending.

Selection is resumable pagination, never a completion limit. Each exact pair is
admitted only with its complete remaining stage chain reserved. Historical manual
and refresh envelopes retain their own authority and are never repurposed.
"""
from __future__ import annotations
import copy
from collections import defaultdict, deque
from contextlib import contextmanager
from .common import ContractError, csv_values, digest, json_hash, money, now, read_json
from .state import TERMINAL
from . import automatic_recovery, downstream, stage_budget, spending

POLICY = 'autonomous_translation'
AUTHORITY_PATH = 'state/automatic-budget.json'
CURRENT_PROMPT_VERSION = '2.0.0'


class AdmissionPaused(ContractError):
    """A durable pending request can be reconsidered without changing its identity."""


def policy(config):
    value = config.runtime.get(POLICY, {'enabled': False})
    if value == {'enabled': False}:
        return value
    fields = {'enabled', 'max_active_tasks', 'page_size'}
    retired = {'total_budget_usd', 'max_envelope_usd'}
    if (not isinstance(value, dict) or set(value) - retired != fields
            or type(value['enabled']) is not bool):
        raise ContractError('Invalid autonomous translation policy')
    if any(value[k] is not None and (type(value[k]) is not int or not 1 <= value[k] <= 1000)
           for k in ('max_active_tasks', 'page_size')):
        raise ContractError('Automatic concurrency and page size must be null or positive bounded integers')
    return value


def enabled(config):
    return policy(config)['enabled']


def has_capacity(config, active, pending=0):
    """Null removes the repository concurrency ceiling; provider limits remain."""
    maximum = policy(config).get('max_active_tasks')
    return maximum is None or active + pending < maximum


def request_selections(request):
    """Normalize immutable legacy singleton and current explicit-pair requests."""
    single = request.get('selection')
    if isinstance(single, dict) and 'selections' not in request:
        return [single]
    grouped = request.get('selections')
    if isinstance(grouped, list) and 'selection' not in request and all(isinstance(s, dict) for s in grouped):
        return grouped
    return []


def request_identity(request):
    return 'auto-' + json_hash(request.get('selections', request.get('selection')))


def initial_tasks(campaign):
    if 'initial_tasks' in campaign:
        # Bulk campaigns freeze their shared model registry once in execution.
        # Materialized tasks still carry the complete original pricing snapshot.
        return [task if 'models' in task else {**task, 'models': campaign['models']}
                for task in campaign['initial_tasks']]
    return [campaign['initial_task']] if 'initial_task' in campaign else []


def _execution_key(config, state, spec, previous):
    overrides = automatic_recovery.execution_overrides(config, state, previous) if spec['recovery'] else {}
    return (spec['recovery'], spec['stage'], json_hash(overrides))


class _CampaignView:
    """Reuse one pass's read-only campaign and queue inventory during validation."""
    def __init__(self, state, campaigns, requests):
        self.state, self.inventory, self.requests = state, campaigns, requests

    def campaigns(self):
        return self.inventory

    def read(self, path, default=None):
        if path in self.requests:
            return self.requests[path] if self.requests[path] is not None else default
        return self.state.read(path, default)

    def __getattr__(self, name):
        return getattr(self.state, name)


def legacy_allocations(state, campaigns=None, requests=None):
    campaigns = state.campaigns() if campaigns is None else campaigns
    requests = ({f'state/queue/{c["id"]}.json': state.read(f'state/queue/{c["id"]}.json')
                 for c in campaigns} if requests is None else requests)
    downstream.funding_ledger(_CampaignView(state, campaigns, requests))
    return [{'campaign': c['id'], 'allocation_usd': c['downstream_allocation_usd']}
            for c in sorted(campaigns, key=lambda c: c['id'])
            if c.get('downstream_recovery') and not c.get('dry_run') and not c.get('empty_selection')
            and downstream.campaign_funding_scope(c) == downstream.SHARED_SCOPE
            and not spending.external(c)]


def _ensure_authority(engine):
    """Create missing audit authority without revalidating the whole archive.

    Enqueue only writes immutable selections. Full historical validation belongs
    to admission and submission, before either creates tasks or paid work.
    """
    state = engine.state
    spending.record(engine)
    if state.read(AUTHORITY_PATH) is not None:
        return
    baseline = legacy_allocations(state)
    authority = {'version': 2, 'authorization': spending.POLICY_ID,
        'approved_total_usd': None,
        'legacy_recovery_allocations': baseline,
        'separate_legacy_refresh_envelopes': [
            {'campaign': c['id'], 'budget_usd': c['budget_usd']}
            for c in sorted(state.campaigns(), key=lambda c: c['id']) if c.get('source_refresh')],
        'created_at': now()}
    authority['sha256'] = json_hash(authority)
    state.write(AUTHORITY_PATH, authority)
    engine.checkpoint('runtime: record automatic cost history without a spending limit')


def initialize(engine):
    _ensure_authority(engine)
    return ledger(engine.state)


def frozen(campaign):
    task_field = 'initial_tasks' if 'initial_tasks' in campaign else 'initial_task'
    result = {key: campaign[key] for key in ('automatic_request', 'execution', task_field,
        'stage_budget', 'budget_usd', 'automatic_allocation_usd', 'automatic_allocation_index',
        'automatic_allocation_before_usd', 'automatic_approved_total_usd', 'automatic_authority_sha256',
        'automatic_settlement_credits')}
    if task_field == 'initial_tasks':
        result.update(selection=campaign['selection'], skipped=campaign['skipped'],
                      source_revisions=campaign['source_revisions'])
    if 'spending_policy' in campaign:
        result['spending_policy'] = campaign['spending_policy']
    return result


class AdmissionSession:
    """One validated funding snapshot for a serialized queue-admission pass.

    Allocations are appended only after their durable checkpoint. The object is
    discarded at the end of the pass; it never survives a collector tick or an
    exception and does not replace pre-submission history validation.
    """
    def __init__(self, engine):
        self.engine = engine
        self.funding = None
        self.active = None

    def load(self):
        if self.funding is None:
            self.funding = initialize(self.engine)
            self.active = sum(t['status'] not in TERMINAL for t in self.engine.state.tasks()
                              if t.get('autonomous'))
        return self.funding

    def append(self, campaign):
        allocation = money(campaign['automatic_allocation_usd'])
        self.funding = {**self.funding,
            'count': self.funding['count'] + 1,
            'allocated_usd': self.funding['allocated_usd'] + allocation,
            'gross_allocated_usd': self.funding.get('gross_allocated_usd', money(0)) + allocation}
        self.active += len(initial_tasks(campaign))


@contextmanager
def admission_session(engine):
    previous = getattr(engine, '_automatic_admission_session', None)
    session = previous or AdmissionSession(engine)
    engine._automatic_admission_session = session
    try:
        yield session
    finally:
        if previous is None:
            del engine._automatic_admission_session
        else:
            engine._automatic_admission_session = previous


def ledger(state):
    authority = state.read(AUTHORITY_PATH)
    campaigns = []
    inventory = state.campaigns()
    requests = {}
    for campaign in inventory:
        path = f'state/queue/{campaign["id"]}.json'
        request = state.read(path, {})
        requests[path] = request
        if campaign.get('autonomous') or 'automatic_request' in campaign or request.get('autonomous'):
            if campaign.get('autonomous') is not True:
                raise ContractError('Automatic campaign funding marker cannot be removed')
            campaigns.append(campaign)
    if authority is None:
        if campaigns:
            raise ContractError('Autonomous funding authority is missing')
        return {'allocated_usd': money(0), 'count': 0, 'authority': None}
    if (authority.get('version') not in (1, 2) or authority.get('sha256') != json_hash(
            {k: v for k, v in authority.items() if k != 'sha256'})
            or authority['legacy_recovery_allocations'] != legacy_allocations(state, inventory, requests)):
        raise ContractError('Automatic authority or historical allocation baseline changed')
    settlements = validated_settlements(state, campaigns)
    # Historical campaigns can reference the same settled credit many times.
    # Convert its validated amount once for this coherent ledger snapshot; each
    # reference still checks the evidence hash and earlier allocation below.
    settlement_releases = {identity: money(event['released_usd'])
                           for identity, event in settlements.items()}
    total = sum((money(c['allocation_usd']) for c in authority['legacy_recovery_allocations']), money(0))
    gross = total
    by_id = {c['id']: c for c in campaigns}
    for index, campaign in enumerate(sorted(campaigns, key=lambda c: c['automatic_allocation_index']), 1):
        external = spending.external(campaign)
        allocation = money(campaign['automatic_allocation_usd'])
        expected_authority = spending.POLICY_SHA256 if external else authority['sha256']
        expected_cap = None if external else authority['approved_total_usd']
        credits = campaign.get('automatic_settlement_credits', {})
        credit_total = money(0)
        for identity, sha256 in credits.items():
            event = settlements.get(identity)
            if (not event or event['sha256'] != sha256
                    or by_id[identity]['automatic_allocation_index'] >= index):
                raise ContractError('Automatic admission uses an invalid or future settlement credit')
            credit_total += settlement_releases[identity]
        total = gross - credit_total
        if (campaign['automatic_allocation_index'] != index
                or money(campaign['automatic_allocation_before_usd']) != total
                or campaign.get('automatic_frozen_sha256') != json_hash(frozen(campaign))
                or campaign['automatic_authority_sha256'] != expected_authority
                or campaign['automatic_approved_total_usd'] != expected_cap
                or allocation != money(campaign['stage_budget']['total_reserved_usd'])
                or (campaign['budget_usd'] is not None if external else allocation != money(campaign['budget_usd']))):
            raise ContractError('Automatic permanent allocation or complete-stage reservation changed')
        total += allocation
        gross += allocation
    released = sum(settlement_releases.values(), money(0))
    committed = gross - released
    return {'allocated_usd': committed, 'gross_allocated_usd': gross, 'released_usd': released,
            'count': len(campaigns), 'authority': authority, 'settlements': settlements}


def prior_chain(state, previous):
    result, seen = [], set()
    while previous:
        if previous['id'] in seen:
            raise ContractError('Recovery history contains a cycle')
        seen.add(previous['id']); result.append(previous)
        identity = previous.get('automatic_previous_task') or previous.get('downstream_previous_task')
        previous = state.read(f'state/tasks/{identity}/task.json') if identity else None
    return result


def uses_current_review(state, task, prompt_version=CURRENT_PROMPT_VERSION):
    """Compare recorded request provenance; this is not a runtime policy gate."""
    if task.get('plain_policy_resumed') is True:
        return True  # Explicit manual resumption event under the current contract.
    campaign = state.read(f'state/campaigns/{task["campaign"]}.json', {})
    return campaign.get('prompt_version') == prompt_version


def resume_stage(state, previous, *, prompt_version=CURRENT_PROMPT_VERSION):
    """Select a new auditable recovery without rewriting the previous task."""
    return automatic_recovery.select_stage(state, previous, prompt_version=prompt_version)


def selection(engine, language, article, previous=None, *, manual_claims=None, record=None):
    from .manual_admission import covered
    if article.get('source_error'):
        return None, 'source_error_requires_attention'
    if covered(engine.state, language, article['id'], article['translation_key'], claim_index=manual_claims, include_attention=True):
        return None, 'manual_admission_pending'
    record = engine.state.record(language, article['id']) if record is None else record
    if previous and previous['status'] not in TERMINAL:
        return None, 'active'
    pub = record.get('published')
    if pub and pub['translation_key'] == article['translation_key']:
        return None, 'already_translated'
    if engine.human_protected(language, article['id']):
        return None, 'human_reviewed_or_edited_protected'
    if previous and automatic_recovery.cancelled(engine.state, previous):
        return None, 'cancelled_by_owner'
    stage, reason = ('translate', None)
    if previous and previous['translation_key'] == article['translation_key']:
        stage, reason = resume_stage(engine.state, previous,
                                     prompt_version=engine.config.runtime['prompt_version'])
    if reason:
        return None, reason
    spec = {'language': language, 'article_id': article['id'], 'translation_key': article['translation_key'],
            'issue_id': article['issue_id'], 'stage': stage,
            'previous_task_id': previous['id'] if previous else None,
            'previous_task_sha256': json_hash(previous) if previous else None,
            'candidate_sha256': json_hash(engine.state.candidate(previous)) if previous else None,
            'recovery': bool(previous and previous['translation_key'] == article['translation_key'])}
    return spec, None


def selection_matches(expected, recorded):
    """Keep immutable old selector metadata without reviving old processing."""
    return expected is not None and {key: recorded.get(key) for key in expected} == expected


def fair_admission_paths(state, paths):
    """Keep manual priority, then alternate fresh work and recovery admissions.

    Existing holds stay eligible at the back of their lane; a large repair
    backlog cannot consume every bounded admission pass.
    """
    manual, fresh, recovery = [], [], []
    for path in paths:
        request = state.read(f'state/queue/{path.stem}.json', {})
        if not request.get('autonomous'):
            manual.append(path)
        else:
            specs = request_selections(request)
            (recovery if specs and specs[0].get('recovery') else fresh).append(path)
    def age(path):
        return (state.read(f'state/automatic-holds/{path.stem}.json', {}).get('last_checked_at', ''), path.name)
    fresh = deque(sorted(fresh, key=age)); recovery = deque(sorted(recovery, key=age))
    result = sorted(manual, key=lambda p: p.name)
    while fresh or recovery:
        if fresh:
            result.append(fresh.popleft())
        if recovery:
            result.append(recovery.popleft())
    return result


def pending_covers(config, source, request, language, article):
    """Give queued manual article selections priority over automatic spending."""
    if request.get('dry_run') is True or request.get('operation') not in ('translate', 'review'):
        return False
    try:
        if language not in config.select_languages(request.get('languages', 'all')):
            return False
    except (ContractError, TypeError, AttributeError):
        return False
    exact = request.get('article_ids')
    if exact is not None:
        return isinstance(exact, list) and article['id'] in exact
    selector = request.get('issues', 'next')
    if selector in ('all', 'outstanding', 'next'):
        return True
    if not isinstance(selector, str):
        return False
    aliases = {value: issue['id'] for issue in source.get('issues', [])
               for value in (issue['id'], issue.get('slug'), issue.get('source_id')) if value}
    try:
        selected = csv_values(selector)
    except ContractError:
        return False
    return article['issue_id'] in {aliases.get(value) for value in selected}


def enqueue(engine, *, continue_work=None):
    if not enabled(engine.config) or continue_work is not None and not continue_work():
        return []
    _ensure_authority(engine)
    if continue_work is not None and not continue_work():
        return []
    state, config = engine.state, engine.config
    settings = policy(config)
    tasks = state.tasks()
    by_id = {t['id']: t for t in tasks}
    source = state.read('state/source.json', {})
    from .manual_admission import claims
    manual_claims = claims(state, include_attention=True)
    pending, pending_manual, pending_slots = set(), [], 0
    for path in sorted((config.root / 'state/queue').glob('*.json')):
        request = read_json(path)
        if state.read(f'state/campaigns/{path.stem}.json') or state.read(f'state/queue-errors/{path.stem}.json'):
            continue
        if request.get('autonomous'):
            specs = request_selections(request)
            maximum = settings['max_active_tasks']
            superseded = maximum is not None and len(specs) > maximum
            for spec in specs:
                article = source.get('articles', {}).get(spec['article_id'])
                previous = by_id.get(spec['previous_task_id'])
                expected, _ = selection(engine, spec['language'], article, previous,
                    manual_claims=manual_claims) if article else (None, None)
                if expected is not None and not selection_matches(expected, spec):
                    superseded = True
                    break
            if superseded:
                state.write(f'state/queue-errors/{path.stem}.json', {
                    'error': 'Never-accepted request superseded by current translation selection',
                    'request': path.stem})
                continue
            pending.update((spec['language'], spec['article_id']) for spec in specs)
            if state.read(f'state/automatic-holds/{path.stem}.json') is None:
                pending_slots += len(specs)
        elif not request.get('source_refresh'):
            pending_manual.append(request)
    active = sum(t['status'] not in TERMINAL for t in tasks if t.get('autonomous'))
    maximum = settings['max_active_tasks']
    room = None if maximum is None else max(0, maximum - active - pending_slots)
    page = settings['page_size']
    capacity = page if room is None else room if page is None else min(room, page)
    if capacity == 0 or continue_work is not None and not continue_work():
        return []
    # Selection and its immutable queue checkpoint form one resumable unit.
    # Once the coherent scan starts, retain its exact selected pairs even when
    # the work window expires. Admission and paid submission check their own
    # boundaries; an expired window must not discard already selected work.
    records = {(r['language'], r['article_id']): r for r in state.records()}
    fresh, recoveries = deque(), deque()
    for article in sorted(source.get('articles', {}).values(), key=lambda a: (a['issue_id'], a['sequence'], a['id'])):
        for language in config.languages:
            if (language, article['id']) in pending:
                continue
            if any(pending_covers(config, source, request, language, article) for request in pending_manual):
                continue
            record = records.get((language, article['id']), {})
            previous = by_id.get(record.get('latest_task'))
            spec, reason = selection(engine, language, article, previous,
                                    manual_claims=manual_claims, record=record)
            if reason:
                continue
            if state.read(f'state/queue-errors/auto-{json_hash(spec)}.json') is not None:
                continue
            (recoveries if spec['recovery'] else fresh).append(spec)
    selected = []
    while (capacity is None or len(selected) < capacity) and (fresh or recoveries):
        if fresh:
            selected.append(fresh.popleft())
        if recoveries and (capacity is None or len(selected) < capacity):
            selected.append(recoveries.popleft())
    if page is None:
        # Full-throughput requests freeze explicit pairs, never a language/article
        # Cartesian product. Homogeneous campaigns let normal stage batching use
        # the existing provider request and byte limits.
        groups = defaultdict(list)
        for spec in selected:
            previous = by_id.get(spec['previous_task_id'])
            groups[_execution_key(config, state, spec, previous)].append(spec)
        payloads = []
        width = config.runtime['max_tasks_per_request']
        for specs in groups.values():
            payloads.extend({'selections': specs[start:start + width]}
                            for start in range(0, len(specs), width))
    else:
        # Existing bounded policies retain their historical single-pair shape.
        payloads = [{'selection': spec} for spec in selected]
    queued = []
    for payload in payloads:
        request = {'operation': 'automatic', 'autonomous': True,
                   'requested_by': 'owner-authorized-autonomous-archive', **payload}
        identity = request_identity(request)
        request['id'] = identity
        path = f'state/queue/{identity}.json'
        existing = state.read(path)
        if existing is not None:
            if existing != request:
                raise ContractError('Automatic queue identity changed')
            continue
        state.write(path, request)
        queued.append(identity)
    if queued:
        engine.checkpoint('runtime: enqueue exact archive work before admission and paid requests')
    return queued


def template(config, identity, recovery):
    from .review_contract import frozen_fields
    if recovery:
        model, review_model = (config.runtime['automatic_downstream_recovery'][k] for k in ('model', 'review_model'))
    else:
        model, review_model = config.runtime['default_model'], config.runtime['default_review_model']
    return {'id': identity, 'model': model, 'review_model': review_model,
        'models': copy.deepcopy(config.models), 'prompt_version': config.runtime['prompt_version'],
        'prompts': {name: config.prompt(name) for name in ('translation', 'review', 'repair')},
        'language_settings': copy.deepcopy(config.languages),
        'glossaries': read_json(config.root / 'config/glossaries.json')['languages'],
        'max_output_tokens': config.runtime['automatic_downstream_recovery']['max_output_tokens'] if recovery else config.runtime['max_output_tokens'],
        'review_output_tokens': config.runtime['automatic_downstream_recovery']['review_output_tokens'] if recovery else config.review_output_limit(review_model),
        'quality_threshold': config.runtime['quality_threshold'], **frozen_fields(config),
        'automatic_continuation_policy': {'version': 4, 'cooldown_seconds': 0, 'progress_required': False, 'funding': 'provider_managed'}}


def _plan_task(engine, identity, spec, execution, article, previous, record):
    state, config = engine.state, engine.config
    source = state.source(previous) if spec['recovery'] else engine.source_client.snapshot(article['id'])
    if source['translation_key'] != spec['translation_key']:
        raise ContractError('English source changed before automatic admission')
    snapshot_path = f'state/sources/{json_hash(source)}.json'
    if state.read(snapshot_path) != source:
        state.write(snapshot_path, source)
    candidate = state.candidate(previous) if spec['recovery'] and spec['stage'] != 'translate' else None
    pub = record.get('published')
    task = {'id': digest(identity + ':' + spec['language'] + ':' + spec['article_id'])[:32],
        'campaign': identity, 'article_id': spec['article_id'], 'issue_id': spec['issue_id'],
        'language': spec['language'], 'translation_key': spec['translation_key'], 'source_snapshot': snapshot_path,
        'created_at': now(), 'status': 'queued', 'stage': spec['stage'], 'autonomous': True,
        'autonomous_recovery': spec['recovery'], 'automatic_previous_task': spec['previous_task_id'],
        'model': execution['model'], 'review_model': execution['review_model'], 'models': execution['models'],
        'protected': False, 'base_html_sha256': pub['html_sha256'] if pub else None,
        'base_metadata_sha256': pub['metadata_sha256'] if pub else None,
        'translation_model_actual': previous.get('translation_model_actual') if candidate is not None else None,
        'translation_attempts': 0, 'review_attempts': 0, 'events': [],
        'findings': copy.deepcopy(previous.get('findings', [])) if spec['recovery'] and spec['stage'] != 'translate' else [],
        'rejection_reason': 'Audit the full candidate against the authoritative English and substantiate each finding'}
    if previous and not uses_current_review(state, previous, config.runtime['prompt_version']):
        task['findings'] = []
    task['stage_budget'] = stage_budget.plan(config, state, task, execution, source, candidate)
    stage_budget.enforce(task, candidate)
    return task, source['revision']


def _combined_budget(tasks):
    totals = {}
    for task in tasks:
        for stage, estimate in task['stage_budget']['stages_usd'].items():
            totals[stage] = totals.get(stage, money(0)) + money(estimate)
    return {'version': 2, 'stages_usd': {stage: float(value) for stage, value in totals.items()},
            'total_reserved_usd': float(sum(totals.values(), money(0)))}


def accept(engine, request):
    state, config = engine.state, engine.config
    identity = request.get('id', '')
    grouped = 'selections' in request
    fields = {'id', 'operation', 'autonomous', 'requested_by', 'selections' if grouped else 'selection'}
    specs = request_selections(request)
    if (set(request) != fields or request['autonomous'] is not True
            or request['operation'] != 'automatic' or not specs
            or identity != request_identity(request)
            or len(specs) > config.runtime['max_tasks_per_request']
            or len({(s.get('language'), s.get('article_id')) for s in specs}) != len(specs)):
        raise ContractError('Invalid immutable automatic request')
    existing = state.read(f'state/campaigns/{identity}.json')
    if existing:
        if existing.get('automatic_request') != request:
            raise ContractError('Automatic request changed after acceptance')
        ledger(state)
        return existing
    if not enabled(config):
        raise AdmissionPaused('Automatic work is paused')
    session = getattr(engine, '_automatic_admission_session', None) or AdmissionSession(engine)
    funding = session.load()
    maximum = policy(config)['max_active_tasks']
    if maximum is not None and session.active + len(specs) > maximum:
        state.write(f'state/automatic-holds/{identity}.json', {
            'reason': 'automatic_capacity_wait', 'active_tasks': session.active,
            'maximum_active_tasks': maximum, 'last_checked_at': now()})
        raise AdmissionPaused('Automatic work awaits a free active-task slot')
    from .manual_admission import claims
    manual_claims = claims(state, include_attention=True)
    articles = state.read('state/source.json')['articles']
    tasks, selected, skipped, source_revisions = [], [], [], set()
    execution = None
    execution_key = None
    for spec in specs:
        previous = state.read(f'state/tasks/{spec["previous_task_id"]}/task.json') if spec['previous_task_id'] else None
        article = articles.get(spec['article_id'])
        record = state.record(spec['language'], spec['article_id'])
        current, reason = selection(engine, spec['language'], article, previous,
            manual_claims=manual_claims, record=record) if article else (None, 'source_removed')
        if not selection_matches(current, spec) or record.get('latest_task') != spec['previous_task_id']:
            if not grouped:
                raise ContractError('Automatic exact selection is no longer eligible: ' + str(reason))
            skipped.append({'selection': copy.deepcopy(spec), 'reason': reason or 'selection_changed'})
            continue
        key = _execution_key(config, state, spec, previous)
        if execution_key is not None and key != execution_key:
            raise ContractError('Grouped automatic requests must share one execution contract and stage')
        if execution is None:
            execution_key = key
            execution = template(config, identity, spec['recovery'])
            if spec['recovery']:
                execution.update(automatic_recovery.execution_overrides(config, state, previous))
        try:
            task, revision = _plan_task(engine, identity, spec, execution, article, previous, record)
        except ContractError as exc:
            if not grouped:
                raise
            # A technical problem with one exact pair cannot discard the rest
            # of a provider-sized campaign or repeatedly occupy the work queue.
            error_id = 'auto-' + json_hash(spec)
            state.write(f'state/queue-errors/{error_id}.json', {
                'error': str(exc), 'request': error_id, 'grouped_request': identity})
            skipped.append({'selection': copy.deepcopy(spec), 'reason': str(exc)})
            continue
        tasks.append(task)
        selected.append(copy.deepcopy(spec))
        source_revisions.add(revision)
    if execution is None:
        execution = template(config, identity, specs[0]['recovery'])
    languages = sorted({spec['language'] for spec in selected})
    execution['language_settings'] = {language: execution['language_settings'][language] for language in languages}
    budget = _combined_budget(tasks) if grouped else tasks[0]['stage_budget']
    allocation = money(budget['total_reserved_usd'])
    campaign = {**execution, 'autonomous': True, 'operation': 'automatic',
        'created_at': tasks[0]['created_at'] if tasks else now(),
        'requested_by': request['requested_by'], 'automatic_request': copy.deepcopy(request),
        'request_sha256': json_hash(request),
        'source_revision': next(iter(source_revisions)) if len(source_revisions) == 1 else None,
        'budget_usd': None, 'spending_policy': spending.POLICY_ID,
        'reserved_usd': 0.0, 'reported_usage_usd': 0.0,
        'automatic_allocation_usd': float(allocation), 'automatic_allocation_index': funding['count'] + 1,
        'automatic_allocation_before_usd': float(funding['allocated_usd']),
        'automatic_approved_total_usd': None,
        'automatic_authority_sha256': spending.POLICY_SHA256, 'stage_budget': budget,
        'automatic_settlement_credits': {key: event['sha256'] for key, event in funding['settlements'].items()},
        'execution': copy.deepcopy(execution),
        'tasks': [], 'selection': selected, 'skipped': skipped, 'dry_run': False,
        'status': 'acceptance_incomplete', 'automatic_acceptance_complete': False,
        'languages': languages, 'issues': sorted({spec['issue_id'] for spec in selected})}
    if grouped:
        campaign.update(initial_tasks=[{key: copy.deepcopy(value) for key, value in task.items()
                                       if key != 'models'} for task in tasks],
                        source_revisions=sorted(source_revisions))
    else:
        campaign['initial_task'] = copy.deepcopy(tasks[0])
    campaign['automatic_frozen_sha256'] = json_hash(frozen(campaign))
    state.save_campaign(campaign)
    engine.checkpoint('runtime: record full automatic stage estimates before materializing work')
    session.append(campaign)
    return stage_accepted(engine, campaign)


def stage_accepted(engine, campaign, candidate=None):
    """Resume a proven unsubmitted acceptance checkpoint without reallocating."""
    state = engine.state
    originals = initial_tasks(campaign)
    for original in originals:
        task = copy.deepcopy(original)
        record = state.record(task['language'], task['article_id'])
        previous_id = task['automatic_previous_task']
        if record.get('latest_task') not in (previous_id, task['id']):
            raise ContractError('Automatic acceptance predecessor changed')
        if not state.read(f'state/tasks/{task["id"]}/task.json'):
            if task['autonomous_recovery'] and task['stage'] != 'translate':
                previous = state.read(f'state/tasks/{previous_id}/task.json')
                saved = state.candidate(previous)
                if saved is not None:
                    state.save_candidate(task, saved)
            state.save_task(task)
        if record.get('latest_task') != task['id']:
            record['latest_task'] = task['id']
            record['history'].append({'event': 'automatic_requested', 'task': task['id'],
                                     'previous_task': previous_id, 'campaign': campaign['id'], 'at': task['created_at']})
            state.save_record(record)
    campaign.update(tasks=[task['id'] for task in originals], automatic_acceptance_complete=True,
                    status='active' if originals else 'finished')
    state.save_campaign(campaign)
    return campaign


def validate_history(config, state):
    ledger(state)
    for campaign in state.campaigns():
        if not campaign.get('autonomous'):
            continue
        if state.read(f'state/queue/{campaign["id"]}.json') != campaign['automatic_request']:
            raise ContractError('Automatic immutable queue authorization changed')
        if any(campaign.get(k) != v for k, v in campaign['execution'].items()):
            raise ContractError('Automatic frozen execution contract changed')
        originals = initial_tasks(campaign)
        specs = request_selections(campaign['automatic_request'])
        if 'initial_tasks' in campaign:
            selected = campaign['selection']
            skipped = [item.get('selection') for item in campaign['skipped']]
            disposition = selected + skipped
            if (campaign['stage_budget'] != _combined_budget(originals)
                    or len(selected) != len(originals)
                    or len(disposition) != len(specs)
                    or {json_hash(spec) for spec in disposition} != {json_hash(spec) for spec in specs}
                    or len({task['id'] for task in originals}) != len(originals)
                    or campaign['id'] != request_identity(campaign['automatic_request'])):
                raise ContractError('Grouped automatic selection or stage estimates changed')
            specs = campaign['selection']
        if len(originals) != len(specs):
            raise ContractError('Automatic initial task inventory changed')
        if campaign.get('automatic_acceptance_complete') and campaign['tasks'] != [t['id'] for t in originals]:
            raise ContractError('Automatic accepted task inventory changed')
        for original, spec in zip(originals, specs):
            previous = state.read(f'state/tasks/{spec["previous_task_id"]}/task.json') if spec['previous_task_id'] else None
            if previous and (json_hash(previous) != spec['previous_task_sha256']
                             or json_hash(state.candidate(previous)) != spec['candidate_sha256']):
                raise ContractError('Automatic recovery predecessor evidence changed')
            if (original['article_id'] != spec['article_id'] or original['language'] != spec['language']
                    or original['automatic_previous_task'] != spec['previous_task_id']):
                raise ContractError('Automatic task selection changed')
            task = state.read(f'state/tasks/{original["id"]}/task.json')
            if campaign.get('automatic_acceptance_complete') and task is None:
                raise ContractError('Automatic accepted task inventory changed')
            if task:
                for key in ('id', 'campaign', 'article_id', 'issue_id', 'language', 'translation_key', 'source_snapshot',
                            'model', 'review_model', 'models', 'stage_budget', 'autonomous', 'autonomous_recovery',
                            'automatic_previous_task', 'base_html_sha256', 'base_metadata_sha256'):
                    if task.get(key) != original.get(key):
                        raise ContractError('Automatic task provenance changed')
                if task['stage'] not in original['stage_budget']['stages_usd']:
                    raise ContractError('Automatic task stage is outside its funded chain')


def _evidence_signature(state, campaign, batches):
    fields = ('id', 'automatic_acceptance_complete', 'tasks', 'reserved_usd', 'models',
              'automatic_allocation_usd', 'automatic_authority_sha256')
    value = {'campaign': {key: campaign.get(key) for key in fields}, 'batches': batches}
    paths = {f'state/tasks/{identity}/task.json' for identity in campaign['tasks']}
    paths.update(f'state/tasks/{identity}/attempts/{batch["stage"]}.json'
                 for batch in batches for identity in batch['tasks'])
    evidence = []
    for path in sorted(paths):
        try:
            stat = state.path(path).stat()
        except FileNotFoundError:
            evidence.append((path, None))
        else:
            evidence.append((path, stat.st_dev, stat.st_ino, stat.st_mode, stat.st_size,
                             stat.st_mtime_ns, stat.st_ctime_ns))
    value['evidence'] = evidence
    return json_hash(value)


def settlement_proof(state, campaign, batches=None):
    """Reuse unchanged terminal evidence; every input change rebuilds the proof.

    Cached proofs are local to this State object. Metadata includes inode and
    change time, so atomic writes, same-size edits, rebases and removals invalidate
    evidence even when a caller restores its modification timestamp.
    """
    batches = ([batch for batch in state.batches() if batch['campaign'] == campaign['id']]
               if batches is None else batches)
    if not campaign.get('automatic_acceptance_complete') or not campaign['tasks']:
        return None
    signature = _evidence_signature(state, campaign, batches)
    cache = getattr(state, '_automatic_settlement_proofs', None)
    if cache is None:
        cache = {}
        state._automatic_settlement_proofs = cache
    cached = cache.get(campaign['id'])
    if cached is not None and cached[0] == signature:
        return copy.deepcopy(cached[1])
    proof = _settlement_proof(state, campaign, batches)
    if proof is None:
        cache.pop(campaign['id'], None)
    else:
        cache[campaign['id']] = (signature, copy.deepcopy(proof))
    return proof


def _settlement_proof(state, campaign, batches=None):
    """Prove every potentially billable request ended with complete usage.

    Missing rows, missing usage, uncertain submissions and collection failures
    keep the entire envelope. Prices come only from the accepted campaign.
    """
    from decimal import Decimal, ROUND_CEILING
    from .requests import usage_cost
    if not campaign.get('automatic_acceptance_complete') or not campaign['tasks']:
        return None
    tasks = [state.read(f'state/tasks/{identity}/task.json') for identity in campaign['tasks']]
    if any(not t or t['status'] not in TERMINAL for t in tasks):
        return None
    proof, usage = [], money(0)
    batches = ([b for b in state.batches() if b['campaign'] == campaign['id']]
               if batches is None else batches)
    accounted_stages = {(task['id'], kind): set() for task in tasks for kind in ('generation', 'review')}
    for batch in batches:
        for identity in batch['tasks']:
            kind = 'review' if batch['stage'].startswith('review') else 'generation'
            if (identity, kind) not in accounted_stages:
                raise ContractError('Automatic settlement batch is outside its task inventory')
            accounted_stages[(identity, kind)].add(batch['stage'])
    for task in tasks:
        if (len(accounted_stages[(task['id'], 'generation')]) != task['translation_attempts']
                or len(accounted_stages[(task['id'], 'review')]) != task['review_attempts']):
            return None  # A missing batch cannot be treated as proof of no charge.
    if sum((money(b['reserved_usd']) for b in batches if not b.get('reservation_reused_from')), money(0)) != money(campaign['reserved_usd']):
        raise ContractError('Automatic settlement reservation inventory changed')
    for batch in batches:
        if batch['campaign'] != campaign['id']:
            continue
        if not batch.get('remote_id'):
            if (batch.get('submission_started_at') and not batch.get('create_not_called')) or batch['status'] not in ('cancelled_before_submission', 'upload_failed'):
                return None
            proof.append({'batch': batch['id'], 'never_submitted': True,
                          'payload_sha256': batch['payload_sha256']})
            continue
        if batch.get('remote_status') not in ('completed', 'failed', 'expired', 'cancelled') or batch['status'] != 'collected':
            return None
        attempts = []
        for identity in batch['tasks']:
            path = f'state/tasks/{identity}/attempts/{batch["stage"]}.json'
            attempt = state.read(path)
            if not attempt:
                return None
            price = campaign['models'][batch['model']]
            # Both aggregate counters must exist; zero is a real report, not a default.
            value = usage_cost(price, attempt.get('response', {}).get('usage'))
            if value is None:
                return None
            usage += Decimal(str(value))
            attempts.append({'task': identity, 'stage': batch['stage'], 'evidence_sha256': json_hash(attempt),
                             'priced_usage_usd': value})
        proof.append({'batch': batch['id'], 'remote_id': batch['remote_id'],
                      'remote_status': batch['remote_status'], 'payload_sha256': batch['payload_sha256'],
                      'attempts': attempts})
    usage = usage.quantize(Decimal('0.000001'), rounding=ROUND_CEILING)
    allocation = money(campaign['automatic_allocation_usd'])
    return {'version': 1, 'campaign': campaign['id'], 'authority_sha256': campaign['automatic_authority_sha256'],
            'allocation_usd': float(allocation), 'provider_reported_usage_priced_usd': float(usage),
            'released_usd': float(max(money(0), allocation - usage)),
            'tasks': {task['id']: json_hash(task) for task in tasks}, 'batches': proof}


def validated_settlements(state, campaigns, batches=None):
    by_id = {c['id']: c for c in campaigns}
    by_campaign = {}
    for batch in state.batches() if batches is None else batches:
        by_campaign.setdefault(batch['campaign'], []).append(batch)
    result = {}
    for path in sorted((state.root / 'state/automatic-settlements').glob('*.json')):
        event = read_json(path)
        campaign = by_id.get(path.stem)
        if campaign is None or event.get('campaign') != path.stem:
            raise ContractError('Settlement has no matching autonomous campaign')
        proof = settlement_proof(state, campaign, by_campaign.get(campaign['id'], []))
        expected = {**proof, 'sha256': json_hash(proof)} if proof is not None else None
        if event != expected:
            raise ContractError('Automatic settlement proof, usage or immutable event changed')
        result[path.stem] = event
    return result


def settle(engine):
    """Append once; cancellation, failure or cheap actual use cannot erase history."""
    state = engine.state
    campaigns, batches = state.campaigns(), state.batches()
    existing = validated_settlements(state, [c for c in campaigns if c.get('autonomous')], batches)
    by_campaign = {}
    for batch in batches:
        by_campaign.setdefault(batch['campaign'], []).append(batch)
    changed = False
    for campaign in campaigns:
        if not campaign.get('autonomous') or campaign['id'] in existing:
            continue
        proof = settlement_proof(state, campaign, by_campaign.get(campaign['id'], []))
        if proof is None:
            continue
        event = {**proof, 'sha256': json_hash(proof)}
        state.write(f'state/automatic-settlements/{campaign["id"]}.json', event)
        changed = True
    if changed:
        engine.checkpoint('runtime: settle proven completed automatic requests at frozen rates')


def frontier(config, state, tasks, *, work_summary=None):
    funding = ledger(state)
    by_id = {task['id']: task for task in tasks}
    articles = state.read('state/source.json', {}).get('articles', {})
    rows, counts = [], {}
    for record in state.records():
        task = by_id.get(record.get('latest_task'))
        if not task or task['status'] == 'complete':
            continue
        pub = record.get('published') or {}
        article = articles.get(task['article_id'])
        if pub.get('human_reviewed') or pub.get('edit_issue'):
            reason = 'human_reviewed_or_edited_protected'
        elif article and article.get('source_error'):
            reason = 'source_error_requires_attention'
        elif task['status'] not in TERMINAL:
            reason = 'active'
        elif article is None:
            reason = 'source_removed_requires_attention'
        elif pub and pub['translation_key'] == article['translation_key']:
            reason = 'already_translated'
        elif automatic_recovery.cancelled(state, task):
            reason = 'cancelled_by_owner'
        elif task['translation_key'] != article['translation_key']:
            reason = 'eligible_source_refresh' if enabled(config) else 'automatic_paused'
        else:
            _, reason = resume_stage(state, task, prompt_version=config.runtime['prompt_version'])
            reason = reason or ('eligible_automatic' if enabled(config) else 'automatic_paused')
        rows.append({'language': task['language'], 'article_id': task['article_id'], 'latest_task': task['id'],
                     'processing_status': task['status'], 'reason': reason,
                     'accepted_cycles': sum(bool(t.get('autonomous_recovery') or t.get('downstream_recovery'))
                                            for t in prior_chain(state, task))})
        counts[reason] = counts.get(reason, 0) + 1
    by_pair = {(row['language'], row['article_id']):row for row in rows}
    for path in sorted((config.root / 'state/queue').glob('auto-*.json')):
        if state.read(f'state/campaigns/{path.stem}.json') or state.read(f'state/queue-errors/{path.stem}.json'):
            continue
        request = read_json(path)
        hold = spending.current_hold(state.read(f'state/automatic-holds/{path.stem}.json', {}))
        for spec in request_selections(request):
            key = (spec['language'], spec['article_id'])
            by_pair[key] = {**by_pair.get(key, {}), 'language': key[0], 'article_id': key[1],
                'latest_task': spec['previous_task_id'], 'processing_status': 'pending', 'request_id': path.stem,
                'reason': hold.get('reason', 'pending_automatic_admission'),
                **{k: hold[k] for k in ('detail', 'required_usd', 'remaining_usd') if k in hold}}
    if hasattr(state, 'work_summary'):
        # Include admission/source holds without duplicating every untouched
        # pair. STATUS and automatic-status retain the full target counts.
        summary = work_summary if work_summary is not None else state.work_summary(config, tasks=tasks)
        for pair in summary['pairs']:
            if pair['category'] == 'unstarted':
                continue
            key = (pair['language'], pair['article_id'])
            article = articles.get(pair['article_id'], {})
            admission = pair.get('admission_status')
            if (key in by_pair and admission not in ('attention', 'pending', 'ready')
                    and not article.get('source_error')):
                continue
            if pair.get('published') and key not in by_pair and not article.get('source_error'):
                continue
            reason = ('source_error_requires_attention' if article.get('source_error') else
                      pair.get('reason') or
                      ('manual_admission_attention' if admission == 'attention' else
                       'manual_admission_pending' if admission in ('pending', 'ready') else pair['category']))
            by_pair[key] = {**by_pair.get(key, {}), 'language': key[0], 'article_id': key[1],
                'latest_task': pair.get('latest_task'), 'processing_status': pair['category'],
                'reason': reason,
                **({'admission_status': admission} if admission else {})}
    rows, counts = list(by_pair.values()), {}
    for row in rows:
        counts[row['reason']] = counts.get(row['reason'], 0) + 1
    authority = funding['authority']
    if authority is None:
        funding['allocated_usd'] = sum((money(item['allocation_usd']) for item in legacy_allocations(state)), money(0))
        funding['gross_allocated_usd'] = funding['allocated_usd']
    from . import monthly_budget
    monthly_limit = monthly_budget.limit(config)
    return {'format_version': '2', 'derived': True, 'automatic_policy_version': 3,
            'source_revision': state.read('state/source.json', {}).get('revision'),
            'automatic_enabled': enabled(config), 'approved_total_usd': None,
            'budget_enforcement': 'monthly_calendar_pacing' if monthly_limit is not None else 'none',
            'spending_policy': monthly_budget.POLICY['authorization'] if monthly_limit is not None else spending.POLICY_ID,
            **({'monthly_budget_usd': float(monthly_limit)} if monthly_limit is not None else {}),
            'historical_approved_total_usd': authority.get('approved_total_usd') if authority else None,
            'committed_usd': float(funding['allocated_usd']),
            'gross_allocated_usd': float(funding.get('gross_allocated_usd', 0)),
            'settled_unused_usd': float(funding.get('released_usd', 0)),
            'usage_description': 'Provider-reported usage priced at frozen rates; not invoice reconciliation',
            'counts': dict(sorted(counts.items())), 'items': sorted(rows, key=lambda r: (r['language'],r['article_id']))}
