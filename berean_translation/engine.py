"""Resumable translation state machine with shared calendar-month spending pace.

Manual and authorized source-refresh requests are immutable queue entries. Only the serialized worker mutates
campaign/task/batch records. Checkpoints precede every potentially billable
Batch creation. Uncertain submissions are reconciled, never blindly retried.
"""
from __future__ import annotations
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
import re
from collections import defaultdict
from uuid import uuid4
from .batch_telemetry import failure_reason, observe_batch, request_failure
from .common import (CheckpointError, ContractError, canonical, csv_values, digest, json_hash, loads, now,
                     read_json, read_regular_bytes, write_text)
from .html import notice, validate_translation
from .requests import accepted_review, build_request, parse_response
from .state import State, TERMINAL
from .publication_cache import PublicationIndexInputs
from .provider import BatchCreationBlocked, BatchCreationDeferred
from . import downstream, autonomous, stage_budget, manual_admission
from . import monthly_budget, plain_policy, spending, submission_pacing
from .attempts import archive, decision

BATCH_TERMINAL = {'completed','failed','expired','cancelled'}


def may_continue(check):
    """A soft runtime boundary, never permission to interrupt a checkpoint."""
    return check is None or check()


class Engine:
    def __init__(self, config, source_client, provider, gitstore):
        self.config, self.source_client, self.provider, self.gitstore = config,source_client,provider,gitstore
        self.state = State(config.root)
        self._publication_inputs = PublicationIndexInputs(self.state)
        self._publication_index_key = None
        self._publication_index = None

    def checkpoint(self, message):
        # Website polling may select any checkpoint, including the first one
        # after a publication or source/editorial change. Keep its index in the
        # same commit; detailed reports still wait until the end of the pass.
        try:
            key = self._publication_inputs.key(self.config)
            if key != self._publication_index_key:
                # Published hashes and source snapshots are immutable between
                # publication changes. GitStore separately verifies changed content
                # before staging it. Provider/task-only checkpoints reuse this scan.
                self._publication_index = self.state.projection(self.config)
                self._publication_index_key = key
            self.state.write('index.json', self._publication_index)
            # Durable task/provider checkpoints still precede external effects.
            self.gitstore.checkpoint(message)
        except ContractError as exc:
            # A failed durable write is not a malformed queue item. Continuing
            # with cached allocation state could reuse an allocation index or
            # submit work whose authorization was never committed.
            raise CheckpointError(str(exc)) from exc

    def task_campaign(self, task):
        campaign = self.state.read(f'state/campaigns/{task["campaign"]}.json')
        return plain_policy.effective_campaign(self.state, task, campaign, self.config)

    def validate_candidate(self, task, candidate):
        validate_translation(self.state.source(task), candidate, language=task['language'])

    def discover(self):
        discovered = self.source_client.discover()
        self.state.write('state/source.json',discovered)
        paths = {}
        for identity, article in discovered['articles'].items():
            if article.get('source_error'):
                continue
            snapshot = self.source_client.snapshot(identity)
            path = f'state/sources/{json_hash(snapshot)}.json'
            self.state.write(path, snapshot)
            paths[identity] = path
        self.state.write('state/source-snapshots.json', {
            'revision': discovered['revision'], 'articles': paths})
        return discovered

    def restore_source_cache(self):
        """Use discovery's coherent immutable source set during collection."""
        if self.source_client.index is not None:
            return
        inventory = self.state.read('state/source.json', {})
        cache = self.state.read('state/source-snapshots.json', {})
        if not cache or cache.get('revision') != inventory.get('revision'):
            # One initial read seeds existing installations at policy activation.
            self.discover()
            return
        snapshots = {}
        for identity, path in cache.get('articles', {}).items():
            snapshot = self.state.source({'source_snapshot': path})
            article = inventory.get('articles', {}).get(identity)
            if (not article or snapshot['article']['id'] != identity
                    or snapshot['revision'] != cache['revision']
                    or snapshot['translation_key'] != article['translation_key']):
                raise ContractError('Cached English source identity changed')
            snapshots[identity] = snapshot
        self.source_client.revision = cache['revision']
        self.source_client.index = inventory
        self.source_client.snapshots = snapshots

    def retire_legacy_unsubmitted(self, *, continue_work=None):
        """Retain old payloads/reservations; recover saved work with new policy.

        Submitted and uncertain batches must be collected/reconciled normally.
        Only a proven never-created prepared payload may be retired here.
        """
        if not may_continue(continue_work):
            return
        # Grouped campaigns contain the frozen contracts of up to 1,000 tasks.
        # Retain only the three policy fields needed here, reading each referenced
        # campaign once. This pass performs no external effect or Git rebase.
        policies = {}

        def campaign_policy(identity):
            if identity not in policies:
                campaign = self.state.read(f'state/campaigns/{identity}.json')
                policies[identity] = {
                    'prompt_version': campaign['prompt_version'],
                    'cancel_requested': campaign.get('cancel_requested'),
                    'status': campaign.get('status'),
                }
            return policies[identity]

        for batch in self.state.batches():
            if not may_continue(continue_work):
                return
            if (batch['status'] != 'prepared' or batch.get('remote_id')
                    or batch.get('submission_started_at')):
                continue
            tasks = [self.state.read(f'state/tasks/{identity}/task.json') for identity in batch['tasks']]
            campaign = campaign_policy(batch['campaign'])
            if not tasks or campaign["prompt_version"] == self.config.runtime["prompt_version"]:
                continue
            batch.update(status='cancelled_before_submission', create_not_called=True,
                         exclusion_reason='plain_translation_policy_retirement')
            self.state.save_batch(batch)
            for task in tasks:
                task['failure_kind'] = 'policy_retired'
                self.finish(task, 'not_ready', 'Retired unsubmitted contract; resume under plain translation policy')
        for task in self.state.tasks():
            if not may_continue(continue_work):
                return
            if task["status"] != "queued" or task.get("plain_policy_resumed"):
                continue
            campaign = campaign_policy(task['campaign'])
            if (campaign['prompt_version'] == self.config.runtime['prompt_version']
                    or campaign.get('cancel_requested') or campaign.get('status') == 'acceptance_incomplete'):
                continue
            task['failure_kind'] = 'policy_retired'
            self.finish(task, 'not_ready', 'Retired queued contract; resume saved candidate under plain translation policy')

    def human_protected(self, language, article_id):
        record = self.state.record(language, article_id)
        if any(event.get('event') in ('human_review', 'human_notice_standardized') for event in record.get('history', [])):
            return True
        pub = record.get('published')
        if not pub:
            try:
                return any(self.state.path(f'content/{language}/articles/{article_id}.{ext}').exists()
                           for ext in ('html', 'json'))
            except (ContractError, OSError):
                return True  # An unrecognized working path is never AI-owned.
        if pub['human_reviewed'] or pub.get('edit_issue'):
            return True
        try:
            return (digest(read_regular_bytes(self.state.path(pub['html_path']))) != pub['html_sha256']
                    or json_hash(self.state.read(pub['metadata_path'])) != pub['metadata_sha256'])
        except (ContractError, OSError, UnicodeError, KeyError):
            return True

    def select_issues(self, selection, languages, operation, retry_failed=False, *, claim_index=None):
        if claim_index is None:
            claim_index = manual_admission.claims(self.state)
        source = self.state.read('state/source.json')
        issues = source['issues']
        if selection in ('all','outstanding'):
            return [i['id'] for i in issues]
        if selection == 'next':
            for issue in issues:
                for article in source['articles'].values():
                    if article['issue_id'] == issue['id'] and any(
                        self.eligible(article,lang,operation,retry_failed, claim_index=claim_index)[0] for lang in languages):
                        return [issue['id']]
            return []
        aliases = {}
        for issue in issues:
            for key in (issue['id'],issue['slug'],issue['source_id']):
                if key in aliases and aliases[key] != issue['id']:
                    raise ContractError('Ambiguous source issue selector')
                aliases[key] = issue['id']
        try:
            selected = [aliases[x] for x in csv_values(selection)]
        except KeyError as exc:
            raise ContractError(f'Unknown issue selector {exc.args[0]}; see STATUS.md') from exc
        if len(selected) != len(set(selected)):
            raise ContractError('Issue aliases selected the same issue twice')
        return selected

    def eligible(self, article, language, operation, retry_failed, *, claim_index=None):
        if article.get('source_error'):
            return False, 'source_error'
        if manual_admission.covered(self.state, language, article['id'], article['translation_key'], claim_index=claim_index):
            return False, 'manual_admission_pending'
        record = self.state.record(language,article['id'])
        latest_id = record.get('latest_task')
        task = self.state.read(f'state/tasks/{latest_id}/task.json') if latest_id else None
        if task and task['status'] not in TERMINAL:
            return False,'already_processing'
        pub = record.get('published')
        if self.human_protected(language, article['id']):
            return False,'human_reviewed_or_edited_protected'
        if operation == 'review':
            if pub or (task and self.state.candidate(task)):
                return True,'review'
            return False,'no_existing_translation'
        if pub and pub['human_reviewed']:
            return False,'human_reviewed_protected'
        if pub and pub['translation_key'] == article['translation_key']:
            return False,'already_translated'
        if task and task['translation_key'] == article['translation_key'] and not retry_failed:
            return False,'already_attempted_use_review_or_explicit_retry'
        return True,'new_or_changed_source'

    def accept_request(self, request, *, restore_orphans=True):
        if restore_orphans:
            manual_admission.restore_orphans(self.state)
        if request.get('autonomous'):
            return autonomous.accept(self, request)
        if request.get('operation') == 'repair':
            return downstream.accept(self, request)
        identity = request.get('id','')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', identity):
            raise ContractError('Invalid queue request identity')
        existing = self.state.read(f'state/campaigns/{identity}.json')
        if existing is None:
            existing = manual_admission.restore_orphan(self.state, request)
        if existing:
            if existing.get('request_sha256') and existing['request_sha256'] != json_hash(request):
                raise ContractError('Campaign identity already exists with different immutable inputs')
            if self.state.read(manual_admission.path(identity)) or manual_admission.needs_resume(self.state, existing):
                return manual_admission.resume(self, existing, request)
            return existing
        operation = request.get('operation')
        if operation not in ('translate','review'):
            raise ContractError('Request operation must be translate or review')
        languages = self.config.select_languages(request.get('languages','all'))
        model = request.get('model') or self.config.runtime['default_model']
        review_model = request.get('review_model') or self.config.runtime['default_review_model']
        self.config.model(model); self.config.model(review_model)
        budget = spending.historical_budget(request)
        retry = request.get('retry_failed',False)
        dry_run = request.get('dry_run',False)
        if type(retry) is not bool or type(dry_run) is not bool:
            raise ContractError('Request dry_run and retry_failed must be booleans')
        if any(key in request for key in ('source_refresh', 'source_translation_keys', 'article_ids',
                                         'recovery_of_campaign', 'previous_task_ids')):
            raise ContractError('Retired selection fields cannot create a new translation request')
        claim_index = manual_admission.claims(self.state)
        selected = self.select_issues(request.get('issues','next'),languages,operation,retry, claim_index=claim_index)
        source_index = self.state.read('state/source.json')
        articles = sorted((a for a in source_index['articles'].values() if a['issue_id'] in selected),
                          key=lambda a:(selected.index(a['issue_id']),a['sequence'],a['id']))
        planned, skipped = [],[]
        for article in articles:
            for language in languages:
                allowed, reason = self.eligible(article,language,operation,retry, claim_index=claim_index)
                (planned if allowed else skipped).append({'article_id':article['id'],'language':language,'reason':reason})
        if len(planned) > self.config.runtime['max_tasks_per_request']:
            raise ContractError('Selection exceeds max_tasks_per_request; choose fewer issues/languages')
        campaign = {'id':identity,'request_sha256':json_hash(request),'operation':operation,'created_at':now(),'requested_by':request.get('requested_by'),
                    'source_revision':source_index['revision'],'budget_usd':budget,'reserved_usd':0.0,
                    'spending_policy': spending.POLICY_ID,
                    'reported_usage_usd':0.0,'tasks':[],'skipped':skipped,'selection':planned,'dry_run':dry_run,
                    'status':'planned' if dry_run else 'active','languages':languages,'issues':selected,
                    'model':model,'review_model':review_model,'models':copy.deepcopy(self.config.models),
                    'prompt_version':self.config.runtime['prompt_version'],
                    'structural_feedback_version':self.config.runtime.get('structural_feedback_version'),
                    'prompts':{name:self.config.prompt(name) for name in ('translation','review')},
                    'language_settings':{lang:copy.deepcopy(self.config.languages[lang]) for lang in languages},
                    'glossaries':read_json(self.config.root/'config/glossaries.json')['languages'],
                    'max_output_tokens':self.config.runtime['max_output_tokens'],
                    'review_output_tokens':self.config.review_output_limit(review_model),
                    'quality_threshold':self.config.runtime['quality_threshold']}
        from .review_contract import frozen_fields
        campaign.update(frozen_fields(self.config))
        campaign['upgrade_quality_threshold'] = self.config.runtime['upgrade_quality_threshold']
        self.state.save_campaign(campaign)
        if dry_run:
            # Selection preview is free; no tasks are reserved and no API objects are created.
            return campaign
        for item in planned:
            article_id, language = item['article_id'],item['language']
            article = source_index['articles'][article_id]
            record = self.state.record(language,article_id)
            previous = self.state.read(f'state/tasks/{record.get("latest_task")}/task.json') if record.get('latest_task') else None
            try:
                source = self.source_client.snapshot(article_id)
            except (ContractError,UnicodeError) as exc:
                campaign['skipped'].append({**item,'reason':'source_error','detail':str(exc)})
                continue
            snapshot_path = f'state/sources/{json_hash(source)}.json'
            self.state.write(snapshot_path,source)
            task_id = digest(identity + ':' + language + ':' + article_id)[:32]
            pub = record.get('published')
            task = {'id':task_id,'campaign':identity,'article_id':article_id,'issue_id':article['issue_id'],
                    'language':language,'translation_key':article['translation_key'],'source_snapshot':snapshot_path,
                    'created_at':now(),'status':'queued','stage':'review1' if operation == 'review' else 'translate',
                    'model':model,'review_model':review_model,'models':copy.deepcopy(self.config.models),
                    'protected':bool(pub and pub['human_reviewed']),
                    'base_html_sha256':pub['html_sha256'] if pub else None,
                    'base_metadata_sha256':pub['metadata_sha256'] if pub else None,
                    'translation_model_actual':pub['model'] if pub else None,
                    'translation_attempts':0,'review_attempts':0,'events':[]}
            if operation == 'review' and pub:
                task['accepted_baseline'] = self.state.publication_candidate(pub)[0]
                task['baseline_quality_score'] = pub['quality_score']
            if operation == 'review':
                candidate = self.state.publication_candidate(pub)[0] if pub else self.state.candidate(previous)
                self.state.save_candidate(task,candidate)
                if not task['translation_model_actual'] and previous:
                    task['translation_model_actual'] = previous.get('translation_model_actual')
            self.state.save_task(task)
            record['latest_task'] = task_id
            record['history'].append({'event':'requested','task':task_id,'campaign':identity,'at':task['created_at']})
            self.state.save_record(record)
            campaign['tasks'].append(task_id)
        self.state.save_campaign(campaign)
        return campaign

    def accept_queue(self, *, continue_work=None, after_accept=None):
        count = 0
        limit = self.config.runtime['max_pending_campaigns_per_tick']
        manual_admission.restore_orphans(self.state)
        paths = sorted((self.config.root/'state/queue').glob('*.json'), key=lambda p: (
                p.stem.startswith('auto-'),
                self.state.read(f'state/automatic-holds/{p.stem}.json', {}).get('last_checked_at', ''), p.name))
        paths = autonomous.fair_admission_paths(self.state, paths)
        # Historical allocation evidence is validated once and incrementally
        # extended by this serialized admission pass, rather than reparsed for
        # every article. Durable checkpoints still precede provider submission.
        with autonomous.admission_session(self):
            for path in paths:
                if not may_continue(continue_work):
                    break
                request = read_json(path)
                existing = self.state.read(f'state/campaigns/{path.stem}.json')
                if (existing is not None and not manual_admission.needs_resume(self.state, existing)
                        or self.state.read(f'state/queue-errors/{path.stem}.json') is not None):
                    continue
                if limit is not None and count >= limit:
                    break
                if request.get('id') != path.stem:
                    raise ContractError('Queue filename and identity mismatch')
                if request.get('source_refresh') or (request.get('operation') == 'repair' and not request.get('manual_authorization')):
                    continue  # Unaccepted legacy automatic requests are superseded by the shared authority.
                if request.get('autonomous') and not autonomous.enabled(self.config):
                    continue
                if request.get('autonomous'):
                    count += 1
                try:
                    campaign = self.accept_request(request, restore_orphans=False)
                except autonomous.AdmissionPaused:
                    continue  # A scheduler pause is resumable, never a permanent queue error.
                except CheckpointError:
                    raise
                except ContractError as exc:
                    self.state.write(f'state/queue-errors/{path.stem}.json',{'error':str(exc),'request':path.stem})
                    # Invalid queue entries are durable diagnostics, not a reason to stop other requests.
                    continue
                if not request.get('autonomous'):
                    count += 1
                if after_accept is not None and may_continue(continue_work):
                    after_accept(campaign)
        self.checkpoint('runtime: accept pending translation requests')

    def finish(self, task, status, reason=None):
        if task['status'] in TERMINAL:
            return  # A replay cannot rewrite a terminal task or append duplicate history.
        task['status'],task['finished_at'] = status,now()
        task.pop('batch',None)
        if reason:
            task['failure'] = reason
        self.state.save_task(task)
        decision(self.state, task, 'terminal', status, reason, task.get('findings', []))
        record = self.state.record(task['language'],task['article_id'])
        record['history'].append({'event':status,'task':task['id'],'at':task['finished_at'],'reason':reason})
        self.state.save_record(record)

    def publish(self, task):
        if 'continuation' in task:
            downstream.validate_history(self.config, self.state, {t['id']:t for t in self.state.tasks()})
        if (task.get('downstream_recovery') or task.get('autonomous')) and not downstream.current(self, task):
            return self.finish(task, 'source_error', 'English source changed during downstream recovery')
        record = self.state.record(task['language'],task['article_id'])
        pub = record.get('published')
        if task['protected'] or (pub and (pub['human_reviewed'] or pub.get('edit_issue'))):
            return self.finish(task,'proposal','AI suggestions never overwrite human-reviewed work')
        source, candidate = self.state.source(task),self.state.candidate(task)
        self.validate_candidate(task, candidate)
        if pub:
            if (digest(read_regular_bytes(self.state.path(pub['html_path']))) != task['base_html_sha256'] or
                    json_hash(self.state.read(pub['metadata_path'])) != task['base_metadata_sha256']):
                return self.finish(task,'proposal','Published content changed while this task was running')
        elif task['base_html_sha256'] is not None:
            return self.finish(task,'proposal','Previous publication changed or was removed')
        campaign = self.task_campaign(task)
        model = task['translation_model_actual']
        if not model:
            raise ContractError('Cannot publish without the actual translation model identity')
        footer = notice(campaign['language_settings'][task['language']],task['article_id'],model,
                        self.config.runtime['english_route'])
        html_path = f'content/{task["language"]}/articles/{task["article_id"]}.html'
        metadata_path = html_path[:-5] + '.json'
        if not pub and (self.state.path(html_path).exists() or self.state.path(metadata_path).exists()):
            return self.finish(task,'proposal','Untracked existing translation files were not overwritten')
        text = candidate['html'].strip() + '\n\n' + footer + '\n'
        metadata = {k:candidate[k] for k in ('title','subtitle','section')}
        if pub:
            old_candidate, _, old_text = self.state.publication_candidate(pub)
            archived = {'publication': copy.deepcopy(pub), 'html': old_text,
                        'metadata': {key: old_candidate[key] for key in ('title', 'subtitle', 'section')}}
            archive_path = (f'state/publication-history/{task["language"]}/{task["article_id"]}/'
                            f'{json_hash(archived)}.json')
            existing = self.state.read(archive_path)
            if existing is not None and existing != archived:
                raise ContractError('Accepted publication archive changed')
            self.state.write(archive_path, archived)
            record['history'].append({'event': 'publication_replaced', 'previous_task': pub['task'],
                                     'task': task['id'], 'archive': archive_path, 'at': now()})
        write_text(self.state.path(html_path),text)
        self.state.write(metadata_path,metadata)
        record['published'] = {'html_path':html_path,'metadata_path':metadata_path,
                'source_snapshot':task['source_snapshot'],'source_revision':source['revision'],
                'translation_key':task['translation_key'],'issue_id':task['issue_id'],
                'model':model,'review_model':task.get('review_model_actual'),
                'human_reviewed':False,'human_review':None,'notice_html':footer,
                'html_sha256':digest(text),'metadata_sha256':json_hash(metadata),
                'quality_score':task['quality_score'],'published_at':now(),'task':task['id']}
        self.state.save_record(record)
        self.finish(task,'complete')

    def receive(self, task, row):
        if task['status'] in TERMINAL:
            return
        stage = task['stage']
        observed = archive(self.state, task, row, self.config.runtime['max_result_bytes'])
        task['failure_kind'] = observed['outcome']
        from .requests import usage_cost
        campaign = self.state.read(f'state/campaigns/{task["campaign"]}.json')
        pricing = task['models'][task['review_model'] if stage.startswith('review') else task['model']]
        cost = usage_cost(pricing, observed.get('usage') or {})
        usage_key = task['id'] + ':' + stage
        if cost is not None and usage_key not in campaign.get('accounted_responses', {}):
            campaign.setdefault('accounted_responses', {})[usage_key] = cost
            campaign['reported_usage_usd'] = round(campaign['reported_usage_usd'] + cost, 8)
            self.state.save_campaign(campaign)
        try:
            result, provenance = parse_response(row,self.config.runtime['max_result_bytes'])
            self.state.write(f'state/tasks/{task["id"]}/results/{stage}.json',
                             {'result':result,'provenance':provenance,'received_at':now()})
            task['events'].append({'stage':stage,'model':provenance['model'],'usage':provenance['usage']})
            campaign = self.task_campaign(task)
            if campaign['operation'] == 'review' and 'accepted_baseline' not in task:
                publication = self.state.record(task['language'], task['article_id']).get('published')
                if publication:
                    task['accepted_baseline'] = self.state.publication_candidate(publication)[0]
            if stage in ('translate','correct'):
                task['translation_model_actual'] = provenance['model']
                # Already-paid historical responses may include retired extra fields.
                if isinstance(result, dict) and all(k in result for k in ('html','title','subtitle','section')):
                    result = {k:result[k] for k in ('html','title','subtitle','section')}
                self.state.save_candidate(task,result)
                try:
                    stage_budget.enforce(task, result)
                    if 'cycle_budget' in task:
                        from .cycle_budget import enforce_candidate_bound
                        try:
                            enforce_candidate_bound(result, task['cycle_budget']['max_candidate_bytes'])
                        except ContractError:
                            task['failure_kind'] = 'candidate_size_limit'
                            raise
                    self.validate_candidate(task, result)
                except ContractError as exc:
                    diagnostic_findings = None
                    if (stage == 'translate' and not task.get('downstream_recovery')
                            and campaign.get('structural_feedback_version') == '1'):
                        from .structural_feedback import correction_findings
                        diagnostic_findings = correction_findings(self.state.source(task), result, exc)
                    decision(self.state, task, stage, 'structural_rejection', str(exc), diagnostic_findings)
                    if stage == 'translate' and not task.get('downstream_recovery'):
                        if diagnostic_findings is not None:
                            task['findings'] = diagnostic_findings
                        else:
                            # Frozen legacy campaigns retain their original correction request bytes.
                            task['findings'] = [{'severity':'critical','location':'HTML/metadata contract',
                                                 'source_quote':'','translation_quote':'','suggested_fix':str(exc)}]
                        task['stage'],task['status'] = 'correct','queued'
                        task.pop('batch',None)
                        self.state.save_task(task)
                        return
                    raise
                decision(self.state, task, stage, 'structural_pass')
                task['stage'] = 'review1' if stage == 'translate' else 'review2'
            else:
                task['review_model_actual'] = provenance['model']
                task['quality_score'] = result.get('score')
                task['findings'] = result.get('findings',[])
                from .review_contract import frozen_version
                from .requests import review_threshold
                original = self.state.read(f'state/campaigns/{task["campaign"]}.json')
                response_contract = campaign if task.get('plain_policy_resumed') else original
                passed = accepted_review(result, review_threshold(campaign, task),
                                         contract_version=frozen_version(response_contract),
                                         source=self.state.source(task), candidate=self.state.candidate(task))
                if result.get('findings_complete') is False:
                    # A partial report is evidence for attention, not permission
                    # to queue another paid correction or publish a candidate.
                    task['failure_kind'] = 'incomplete_review'
                    reason = 'Review report is incomplete; all returned findings are retained for owner attention'
                    decision(self.state, task, stage, 'incomplete_review', reason, task['findings'])
                    self.finish(task, 'not_ready', reason)
                    return
                if passed:
                    decision(self.state, task, stage, 'quality_pass', findings=task['findings'])
                    self.state.save_task(task)
                    self.publish(task)
                    return
                decision(self.state, task, stage, 'quality_rejection', findings=task['findings'])
                if stage == 'review2' or task.get('downstream_recovery'):
                    task['failure_kind'] = 'quality_rejection'
                    self.finish(task,'not_ready','Final review failed; a recovery continuation must pass admission')
                    return
                task['stage'] = 'correct'
            task['status'] = 'queued'
            task.pop('batch',None)
            self.state.save_task(task)
        except (ContractError,KeyError,TypeError,UnicodeError) as exc:
            if task.get('failure_kind') == 'structured_response':
                task['failure_kind'] = 'invalid_result'
            if self.state.read(f'state/tasks/{task["id"]}/decisions/{stage}.json') is None:
                decision(self.state, task, stage, task['failure_kind'], str(exc))
            self.finish(task,'not_ready',str(exc))

    def recover(self, batch):
        manual_admission.validate_campaign(self.state, batch['campaign'])
        campaign = self.state.read(f'state/campaigns/{batch["campaign"]}.json')
        if campaign.get('cancel_requested'):
            # Cancellation may have committed before its per-batch checkpoint.
            # Reconcile the possible purchase, retaining the owner's decision.
            batch['cancel_requested'] = True
        batch['last_reconciled_at'] = now()
        try:
            matches = self.provider.find(batch['id'])
        except Exception as exc:
            batch.update(status='submission_unknown',reconciliation='lookup_failed_no_resubmission',
                         reconciliation_error_type=type(exc).__name__)
            self.state.save_batch(batch)
            return False
        batch.pop('reconciliation_error_type',None)
        matches = [m for m in matches if m.get('input_file_id') == batch.get('input_file_id')]
        if len(matches) == 1:
            batch.update(remote_id=matches[0]['id'],status='submitted',recovered_at=now())
            observe_batch(batch,matches[0],batch['recovered_at'])
            # The create may have happened long after its intent checkpoint.
            # Reconciliation establishes a conservative spacing boundary when
            # that create's result checkpoint was lost.
            submission_pacing.record(self, batch, at=batch['recovered_at'])
            self.state.save_batch(batch)
            self.checkpoint('runtime: reconcile an uncertain OpenAI batch submission')
            return True
        batch['status'] = 'submission_unknown'
        batch['reconciliation'] = 'multiple_matches' if matches else 'no_match_yet_no_resubmission'
        self.state.save_batch(batch)
        return False

    def submit(self, batch, *, continue_work=None):
        manual_admission.validate_campaign(self.state, batch['campaign'])
        if not self.provider or not may_continue(continue_work):
            return
        if batch['status'] in ('submitting','submission_unknown'):
            self.recover(batch)
            return
        if batch['status'] != 'prepared':
            return
        # A received provider rejection is different from a lost response. The
        # same durable request can resume after its deadline without another
        # input upload, task attempt, reservation or guessed remote identity.
        # This shared gate applies only to new uploads/creates; collect() keeps
        # retrieving and downloading already-submitted batches while it waits.
        backoff = self.state.read('state/provider-backoff.json', {})
        checked_at = datetime.fromisoformat(now())
        for value in (batch.get('retry_not_before'), backoff.get('retry_not_before')):
            if value is None:
                continue
            try:
                deadline = datetime.fromisoformat(value)
                if deadline.tzinfo is None:
                    raise ValueError('missing timezone')
            except (TypeError, ValueError) as exc:
                raise ContractError('Provider retry deadline is invalid; do not guess permission to submit') from exc
            if deadline > checked_at:
                return
        campaign = self.state.read(f'state/campaigns/{batch["campaign"]}.json')
        from .review_contract import frozen_version
        frozen_version(campaign)
        if self.cancel_uncreated_batch(batch):
            return
        if self.exclude_protected_prepared(batch):
            return
        campaign = self.state.read(f'state/campaigns/{batch["campaign"]}.json')
        if campaign.get('autonomous'):
            autonomous.validate_history(self.config, self.state)
            if not autonomous.enabled(self.config):
                return
        if campaign.get('downstream_recovery'):
            downstream.validate_history(self.config, self.state, {t['id']:t for t in self.state.tasks()})
            if not downstream.submission_enabled(self.config, campaign):
                return
        if campaign.get('downstream_recovery') or campaign.get('autonomous'):
            inventory = self.state.read('state/source.json', {})
            tasks = [self.state.read(f'state/tasks/{identity}/task.json') for identity in batch['tasks']]
            if any(not downstream.current(self, task, inventory=inventory) for task in tasks):
                for task in tasks:
                    self.finish(task, 'source_error', 'English source changed before downstream batch submission')
                batch['status'] = 'cancelled_before_submission'
                self.state.save_batch(batch)
                self.checkpoint('runtime: hold stale downstream work without releasing reservations')
                return
        payload = self.state.path(f'state/batches/{batch["id"]}/input.jsonl').read_bytes()
        if digest(payload) != batch['payload_sha256']:
            raise ContractError('Persisted batch payload was changed; refusing submission')
        if submission_pacing.defer(self, batch):
            return
        if self.partition_for_monthly_budget(batch, continue_work=continue_work):
            return
        if not may_continue(continue_work):
            return
        if not batch.get('input_file_id'):
            try:
                batch['input_file_id'] = self.provider.upload(payload,batch['id']+'.jsonl')
            except Exception as exc:
                batch['upload_failures'] = batch.get('upload_failures',0)+1
                batch['error_type'] = type(exc).__name__
                if batch['upload_failures'] >= 3:
                    batch['status'] = 'upload_failed'
                    for task_id in batch['tasks']:
                        task = self.state.read(f'state/tasks/{task_id}/task.json')
                        self.finish(task,'not_ready','File upload failed three times; no Batch submission was made')
                self.state.save_batch(batch)
                self.checkpoint('runtime: record a bounded file-upload failure')
                return
            self.state.save_batch(batch)
            self.checkpoint('runtime: persist OpenAI input file before creating a batch')
        if self.exclude_protected_prepared(batch):
            return  # A checkpoint may have incorporated a concurrent human edit.
        if self.cancel_uncreated_batch(batch):
            return
        if not may_continue(continue_work):
            return  # Prepared + uploaded is safe to resume without another upload.
        if submission_pacing.defer(self, batch):
            return
        if not monthly_budget.reserve(self, batch):
            self.wait_for_monthly_budget(batch, monthly_budget.batch_cost(self.state, batch))
            return
        # Do not yield between intent and its result checkpoint. A durable intent
        # without a create response must take the conservative reconciliation path.
        batch['status'],batch['submission_started_at'] = 'submitting',now()
        submission_pacing.record(self, batch, at=batch['submission_started_at'])
        self.state.save_batch(batch)
        self.checkpoint('runtime: record batch submission intent before the billable request')
        if self.exclude_protected_prepared(batch, before_create=True):
            return  # The intent push incorporated an edit; create has not been called.
        if self.cancel_uncreated_batch(batch, before_create=True):
            return
        manual_admission.validate_campaign(self.state, batch['campaign'])
        if self.config.runtime.get('monthly_budget_usd') is not None:
            checked_at = datetime.fromisoformat(now()).astimezone(timezone.utc)
            intent_at = datetime.fromisoformat(batch['submission_started_at']).astimezone(timezone.utc)
            financial = monthly_budget.snapshot(self.config, self.state, at=checked_at)
            changed_period = checked_at.strftime('%Y-%m') != intent_at.strftime('%Y-%m') or checked_at < intent_at
            if (changed_period or financial['issues']
                    or Decimal(financial['committed_usd']) > Decimal(financial['released_usd'])):
                # We are still before provider.create, so this is proven absence,
                # not resolution of an uncertain provider outcome. Preserve the
                # intent and its reservation before making it safely resumable.
                batch.setdefault('uncreated_submission_intents', []).append({
                    'submission_started_at': batch['submission_started_at'],
                    'closed_at': checked_at.isoformat(),
                    'reason': 'monthly_budget_period_changed' if changed_period else 'monthly_budget_allowance_changed'})
                batch['status'] = 'prepared'
                batch.pop('submission_started_at')
                self.state.save_batch(batch)
                self.checkpoint('runtime: defer a proven uncreated batch after its monthly allowance changed')
                return
        try:
            remote = self.provider.create(batch['input_file_id'],batch['id'],batch['campaign'])
            batch.update(remote_id=remote['id'],status='submitted')
            for field in ('retry_not_before', 'creation_rejection_code', 'provider_action_required', 'error_type'):
                batch.pop(field, None)
            observe_batch(batch,remote,now())
        except BatchCreationDeferred as exc:
            rejected_at = now()
            blocked = isinstance(exc, BatchCreationBlocked)
            prior = batch.setdefault('creation_rejections', [])
            delay = exc.retry_after_seconds
            if type(delay) not in (int, float) or not math.isfinite(delay) or delay < 0:
                # Provider account access needs external restoration; periodic
                # checks notice that restoration without a permanent local hold.
                delay = 3600 if blocked else min(3600, 60 * 2 ** min(len(prior), 6))
            # Never shorten a long Retry-After response. Saturating an otherwise
            # unrepresentable deadline also prevents an accidental immediate retry.
            try:
                retry_at = datetime.fromisoformat(rejected_at) + timedelta(seconds=max(1, delay))
            except OverflowError:
                retry_at = datetime.max.replace(tzinfo=timezone.utc)
            retry_not_before = retry_at.isoformat(timespec='microseconds')
            prior.append({'submission_started_at': batch['submission_started_at'],
                          'rejected_at': rejected_at, 'http_status': 429, 'code': exc.code,
                          'retry_not_before': retry_not_before,
                          'provider_action_required': blocked})
            batch.update(status='prepared', retry_not_before=retry_not_before,
                         creation_rejection_code=exc.code, provider_action_required=blocked)
            # The current intent ended in a definite rejection, and its exact
            # timestamp is retained above. A crash before this checkpoint keeps
            # the preceding submitting intent on the conservative recovery path.
            batch.pop('submission_started_at', None)
            batch.pop('error_type', None)
            submission_pacing.record(self, batch, at=rejected_at)
            self.state.save_batch(batch)
            self.state.write('state/provider-backoff.json', {
                'reason': 'provider_account_limit' if blocked else 'provider_rate_limit',
                'code': exc.code, 'http_status': 429, 'observed_at': rejected_at,
                'retry_not_before': retry_not_before, 'batch_id': batch['id'],
                'provider_action_required': blocked})
            self.checkpoint('runtime: retain rejected batch creation and the provider retry deadline')
            return
        except Exception as exc:
            # Do not store exception bodies: upstream exceptions may contain sensitive headers.
            batch.update(status='submission_unknown',error_type=type(exc).__name__)
        submission_pacing.record(self, batch, at=now())
        self.state.save_batch(batch)
        self.checkpoint('runtime: persist OpenAI batch identity or uncertain-submission state')

    def cancel_uncreated_batch(self, batch, *, before_create=False):
        """Honor a durable cancellation, including one imported by a checkpoint.

        The before_create path is called only by this invocation immediately
        after its intent checkpoint, before the provider has been called.
        Earlier uncertain outcomes remain on submit's reconciliation path.
        """
        campaign = self.state.read(f'state/campaigns/{batch["campaign"]}.json')
        if campaign.get('dry_run'):
            return True
        if not (campaign.get('cancel_requested') or batch.get('cancel_requested')):
            return False
        fresh = before_create and batch['status'] == 'submitting'
        if (batch.get('remote_id') or (not fresh and
                (batch['status'] != 'prepared' or batch.get('submission_started_at')))):
            raise ContractError('A potentially created batch must reconcile before cancellation')
        for identity in batch['tasks']:
            task = self.state.read(f'state/tasks/{identity}/task.json')
            if task.get('batch') == batch['id'] and task['status'] not in TERMINAL:
                self.finish(task, 'cancelled', 'Cancelled by explicit owner request')
        batch.update(status='cancelled_before_submission', cancel_requested=True)
        if fresh:
            batch['create_not_called'] = True
        self.state.save_batch(batch)
        self.checkpoint('runtime: honor persisted cancellation before creating a paid batch')
        return True

    def wait_for_monthly_budget(self, batch, cost):
        """Keep a prepared request resumable without consuming another attempt."""
        status = monthly_budget.snapshot(self.config, self.state, cost=cost)
        if not status['enabled'] or status['affordable']:
            batch.pop('monthly_budget_wait', None)
            return False
        waiting = {'required_usd': str(cost), 'next_eligible_at': status['next_eligible_at'],
                   'issues': status['issues']}
        if batch.get('monthly_budget_wait') != waiting:
            batch['monthly_budget_wait'] = waiting
            self.state.save_batch(batch)
        return True

    def partition_for_monthly_budget(self, batch, *, continue_work=None):
        """Fit existing unpaid payloads to released credit, preserving their bytes."""
        status = monthly_budget.snapshot(self.config, self.state)
        if not status['enabled']:
            return False
        if status['issues']:
            self.wait_for_monthly_budget(batch, batch['reserved_usd'])
            return True
        costs = monthly_budget.request_costs(self.state, batch)
        total = sum(costs.values(), Decimal(0))
        if total <= Decimal(status['available_usd']):
            batch.pop('monthly_budget_wait', None)
            return False
        identities, cost = [], Decimal(0)
        for identity in batch['custom_ids']:
            if cost + costs[identity] > Decimal(status['available_usd']):
                break
            identities.append(identity)
            cost += costs[identity]
        if not identities:
            self.wait_for_monthly_budget(batch, costs[batch['custom_ids'][0]])
            return True
        if (batch['status'] != 'prepared' or batch.get('remote_id')
                or batch.get('submission_started_at')):
            raise ContractError('Only a proven never-created batch may be partitioned for monthly pacing')
        payload = self.state.path(f'state/batches/{batch["id"]}/input.jsonl').read_bytes()
        if digest(payload) != batch['payload_sha256']:
            raise ContractError('Persisted batch payload changed before monthly partition')
        rows = payload.splitlines(keepends=True)
        ordered = [loads(row)['custom_id'] for row in rows]
        if ordered != batch['custom_ids']:
            raise ContractError('Monthly partition requires exact ordered request identities')
        if batch['tasks'] != [identity.rsplit(':', 1)[0] for identity in ordered]:
            raise ContractError('Monthly partition task identities disagree with its payload')
        original_tasks = {identity: self.state.read(f'state/tasks/{identity}/task.json')
                          for identity in batch['tasks']}
        if any(not task or task.get('batch') != batch['id'] or task.get('status') != 'in_batch'
               or task.get('stage') != batch['stage'] for task in original_tasks.values()):
            raise ContractError('Monthly partition cannot transfer another batch or task attempt')
        children = []
        for portion in (rows[:len(identities)], rows[len(identities):]):
            child_ids = [loads(row)['custom_id'] for row in portion]
            child_tasks = [identity.rsplit(':', 1)[0] for identity in child_ids]
            child_payload = b''.join(portion)
            child_id = uuid4().hex
            child = {key: copy.deepcopy(batch[key]) for key in ('campaign', 'stage', 'model')}
            child.update(id=child_id, status='prepared', created_at=now(), tasks=child_tasks,
                         custom_ids=child_ids, payload_sha256=digest(child_payload),
                         reserved_usd=float(sum((costs[identity] for identity in child_ids), Decimal(0))),
                         input_file_id=None, remote_id=None, budget_partition_parent=batch['id'])
            write_text(self.state.path(f'state/batches/{child_id}/input.jsonl'), child_payload.decode('utf-8'))
            self.state.save_batch(child)
            children.append(child)
            for identity in child_tasks:
                task = original_tasks[identity]
                task['batch'] = child_id
                self.state.save_task(task)
        batch.update(status='cancelled_before_submission',
                     budget_partition_children=[child['id'] for child in children])
        batch.pop('monthly_budget_wait', None)
        self.state.save_batch(batch)
        # Original payload, uploaded file identity, campaign reservation and task
        # attempt counters remain intact. These children reuse those attempts.
        self.checkpoint('runtime: partition unpaid batch within the released monthly allowance')
        self.submit(children[0], continue_work=continue_work)
        return True

    def exclude_protected_prepared(self, batch, *, before_create=False):
        """Partition an unsubmitted payload without another attempt or reservation."""
        tasks = [self.state.read(f'state/tasks/{identity}/task.json') for identity in batch['tasks']]
        protected = [task for task in tasks if self.human_protected(task['language'], task['article_id'])]
        if not protected:
            return False
        # A disjoint checkpoint rebase can incorporate an editor's content after
        # this tick's initial sync. Recognize/isolate it before deriving reports.
        self.state.sync_human_reviews(self.gitstore)
        fresh_intent = before_create and batch['status'] == 'submitting'
        if (batch.get('remote_id') or (not fresh_intent and
                (batch['status'] != 'prepared' or batch.get('submission_started_at')))):
            raise ContractError('Only a proven never-submitted batch can exclude human-controlled work')
        ids = {task['id'] for task in protected}
        remaining = [task for task in tasks if task['id'] not in ids]
        payload = self.state.path(f'state/batches/{batch["id"]}/input.jsonl').read_bytes()
        if digest(payload) != batch['payload_sha256']:
            raise ContractError('Persisted batch payload was changed; refusing partition')
        if remaining:
            child_id = uuid4().hex
            custom_ids = [task['id'] + ':' + batch['stage'] for task in remaining]
            lines = [line for line in payload.splitlines(keepends=True)
                     if loads(line)['custom_id'] in custom_ids]
            if len(lines) != len(custom_ids):
                raise ContractError('Prepared partition does not match its exact request identities')
            child_payload = b''.join(lines)
            child = {key:copy.deepcopy(batch[key]) for key in
                     ('campaign','stage','model','reserved_usd')}
            child.update(id=child_id, status='prepared', created_at=now(),
                         tasks=[task['id'] for task in remaining], custom_ids=custom_ids,
                         payload_sha256=digest(child_payload), input_file_id=None, remote_id=None,
                         reservation_reused_from=batch['id'])
            write_text(self.state.path(f'state/batches/{child_id}/input.jsonl'), child_payload.decode('utf-8'))
            self.state.save_batch(child)
            batch['replacement_batch'] = child_id
            for task in remaining:
                task['batch'] = child_id
                self.state.save_task(task)
        for task in protected:
            self.finish(task, 'cancelled', 'Human editorial authority permanently excludes further AI work')
        batch.update(status='cancelled_before_submission',
                     exclusion_reason='human_editorial_authority', excluded_task_ids=sorted(ids))
        if fresh_intent:
            batch['create_not_called'] = True
        self.state.save_batch(batch)
        self.checkpoint('runtime: exclude human-controlled work before submission without new reservations')
        return True

    def collect(self, *, continue_work=None):
        if not self.provider or not may_continue(continue_work):
            return 0
        collected = 0
        downstream.validate_history(self.config, self.state, {t['id']:t for t in self.state.tasks()})
        batches = self.state.batches()
        paced = (bool(submission_pacing.interval(self.config))
                 or self.config.runtime.get('monthly_budget_usd') is not None)
        if continue_work is not None or paced:
            # A bounded pass must not repeatedly spend its whole window on the
            # same slow prefix. A worker visit is separate from provider polling
            # and also covers paused prepared work and upload failures.
            priority = {'submitted': 0, 'cancelling': 0, 'submitting': 1, 'submission_unknown': 1}
            batches.sort(key=lambda batch: ((priority.get(batch['status'], 2) if paced else 0),
                max(batch.get(key) or '' for key in
                ('created_at', 'last_collector_visit_at', 'last_polled_at',
                 'last_reconciled_at', 'remote_observed_at')), batch['id']))
        for batch in batches:
            if not may_continue(continue_work):
                break
            if batch['status'] not in ('prepared','submitting','submission_unknown','submitted','cancelling'):
                continue
            campaign = self.state.read(f'state/campaigns/{batch["campaign"]}.json')
            if campaign.get('cancel_requested') and not batch.get('cancel_requested'):
                # Resume a cancellation interrupted after its campaign flag was
                # persisted, before polling or accepting any already-paid result.
                batch['cancel_requested'] = True
                self.state.save_batch(batch)
            if continue_work is not None:
                batch['last_collector_visit_at'] = now()
                self.state.save_batch(batch)
            if batch['status'] in ('prepared','submitting','submission_unknown'):
                self.submit(batch, continue_work=continue_work)
                continue
            if batch['status'] not in ('submitted','cancelling'):
                continue
            batch['last_polled_at'] = now()
            try:
                remote = self.provider.retrieve(batch['remote_id'])
            except Exception as exc:
                # A failed read does not prove a provider failure or authorize a resubmission.
                batch['poll_error_type'] = type(exc).__name__
                self.state.save_batch(batch)
                continue
            batch.pop('poll_error_type',None)
            observe_batch(batch,remote,batch['last_polled_at'])
            if batch['remote_status'] not in BATCH_TERMINAL:
                if batch.get('cancel_requested') and batch['remote_status'] != 'cancelling':
                    self.provider.cancel(batch['remote_id'])
                    batch['status'] = 'cancelling'
                self.state.save_batch(batch)
                continue
            rows = {}
            files = []
            try:
                for field in ('output_file_id','error_file_id'):
                    if remote.get(field):
                        files.append(self.provider.content(remote[field]))
            except Exception as exc:
                batch['collection_error_type'] = type(exc).__name__
                self.state.save_batch(batch)
                continue
            batch.pop('collection_error_type',None)
            try:
                for data in files:
                    if len(data) > 100000000:
                        raise ContractError('Batch result file exceeded the 100 MB collection safety limit')
                    for line in data.splitlines():
                        if not line.strip():
                            continue
                        try:
                            row = loads(line)
                        except ContractError as exc:
                            raise ContractError('Batch result file contains invalid JSON') from exc
                        if not isinstance(row,dict) or not isinstance(row.get('custom_id'),str):
                            raise ContractError('Batch result row is missing a valid custom ID')
                        key = row.get('custom_id')
                        if key in rows or key not in batch['custom_ids']:
                            raise ContractError('Batch results contain duplicate or unexpected custom IDs')
                        rows[key] = row
                for task_id in batch['tasks']:
                    task = self.state.read(f'state/tasks/{task_id}/task.json')
                    if task['status'] in TERMINAL:
                        continue
                    if task.get('batch') != batch['id']:
                        raise ContractError('Batch/task ownership mismatch')
                    key = task['id'] + ':' + task['stage']
                    if batch.get('cancel_requested'):
                        if key in rows and task.get('autonomous'):
                            archive(self.state, task, rows[key], self.config.runtime['max_result_bytes'])
                        self.finish(task,'cancelled','Cancelled by explicit owner request')
                    elif key not in rows:
                        reason = f'Missing batch result; remote batch ended as {batch["remote_status"]}'
                        if batch.get('remote_errors'):
                            reason += '. ' + failure_reason(batch['remote_errors'][0])
                        else:
                            reason += '. Inspect the provider batch before requesting any retry; no automatic replacement was submitted.'
                        self.finish(task,'not_ready',reason)
                    else:
                        diagnostic = request_failure(rows[key])
                        if diagnostic:
                            observed = archive(self.state, task, rows[key], self.config.runtime['max_result_bytes'])
                            task['failure_kind'] = observed['outcome']
                            task['provider_failure'] = diagnostic
                            self.finish(task,'not_ready',failure_reason(diagnostic))
                        else:
                            self.receive(task,rows[key])
                batch['status'] = 'collected'
                batch['collected_at'] = now()
                # Compatibility: completed_at has always meant LOCAL collection.
                # Provider completion is exclusively remote_completed_at (Unix seconds).
                batch['completed_at'] = batch['collected_at']
            except ContractError as exc:
                batch.update(status='results_invalid',error=str(exc))
                batch['collection_finished_at'] = now()
                for task_id in batch['tasks']:
                    task = self.state.read(f'state/tasks/{task_id}/task.json')
                    if task['status'] not in TERMINAL:
                        self.finish(task,'not_ready',str(exc))
            self.state.save_batch(batch)
            self.checkpoint('runtime: collect batch results and bounded quality decisions')
            collected += 1
        return collected

    def prepare(self, *, continue_work=None, max_batches=None, campaign_ids=None):
        if not self.provider or not may_continue(continue_work):
            return 0
        if not submission_pacing.ready(self.config, self.state):
            return 0
        budget = monthly_budget.snapshot(self.config, self.state)
        if budget['enabled']:
            if budget['issues'] or Decimal(budget['available_usd']) <= 0:
                return 0
            # Already prepared work keeps its place. Otherwise cheap new work
            # could continually spend the credit needed by an older request.
            for pending in self.state.batches():
                if pending['status'] != 'prepared':
                    continue
                owner = self.state.read(f'state/campaigns/{pending["campaign"]}.json')
                if (not owner.get('cancel_requested') and not owner.get('dry_run')
                        and (not owner.get('autonomous') or autonomous.enabled(self.config))
                        and (not owner.get('downstream_recovery')
                             or downstream.submission_enabled(self.config, owner))):
                    return 0
        limit = self.config.runtime['max_batches_per_tick'] if max_batches is None else max_batches
        task_list = self.state.tasks()
        downstream.validate_history(self.config, self.state, {t['id']:t for t in task_list})
        autonomous.validate_history(self.config, self.state)
        manual_admission.validate_history(self.state)
        if not may_continue(continue_work):
            return 0
        groups = defaultdict(list)
        for task in task_list:
            if campaign_ids is not None and task['campaign'] not in campaign_ids:
                continue
            if task['status'] == 'queued':
                chosen = task['review_model'] if task['stage'].startswith('review') else task['model']
                groups[(task['campaign'],task['stage'],chosen)].append(task)
        prepared_count = 0
        for (campaign_id,stage,model), tasks in sorted(groups.items()):
            while (tasks and (limit is None or prepared_count < limit)
                   and may_continue(continue_work)):
                if not submission_pacing.ready(self.config, self.state):
                    return prepared_count
                campaign = self.state.read(f'state/campaigns/{campaign_id}.json')
                if campaign.get('autonomous'):
                    if not campaign.get('automatic_acceptance_complete'):
                        raise ContractError('Automatic admission is incomplete; paid work is blocked')
                    if not autonomous.enabled(self.config):
                        break
                if campaign.get('downstream_recovery'):
                    if not campaign.get('downstream_acceptance_complete'):
                        raise ContractError('Downstream acceptance incomplete; allocation retained and paid work blocked')
                    if not downstream.submission_enabled(self.config, campaign):
                        break
                if campaign.get('cancel_requested'):
                    for task in tasks:
                        self.finish(task,'cancelled','Campaign cancelled by owner')
                    break
                budget = monthly_budget.snapshot(self.config, self.state)
                if budget['enabled'] and (budget['issues'] or Decimal(budget['available_usd']) <= 0):
                    return prepared_count
                available = Decimal(budget['available_usd']) if budget['enabled'] else None
                selected_cost = Decimal(0)
                budget_waiting = False
                selected, lines, costs, size = [],[],[],0
                # No checkpoint or external operation occurs while constructing
                # this payload. Reuse the coherent source inventory and frozen
                # campaign, then read them afresh for the next batch.
                source_inventory = self.state.read('state/source.json', {})
                while (tasks and len(selected) < self.config.runtime['max_batch_requests']
                       and may_continue(continue_work)):
                    task = tasks[0]
                    # Check only work this payload can actually include. Scanning
                    # every queued publication before preparing the first batch
                    # can exhaust the runner while all useful work waits.
                    if not manual_admission.admitted(self.state, task):
                        tasks.pop(0)
                        continue  # Incomplete admission cannot become billable.
                    if self.human_protected(task['language'], task['article_id']):
                        self.finish(task, 'cancelled', 'Human editorial authority permanently excludes further AI work')
                        tasks.pop(0)
                        continue
                    if task.get('autonomous') and not downstream.current(self, task, inventory=source_inventory):
                        self.finish(task, 'source_error', 'English source changed before automatic submission')
                        tasks.pop(0); continue
                    if task.get('downstream_recovery'):
                        if not downstream.current(self, task, inventory=source_inventory):
                            self.finish(task, 'source_error', 'English source changed before downstream submission')
                            tasks.pop(0); continue
                        if ((task['translation_attempts'] >= 1 and stage in ('translate', 'correct')) or
                                (task['review_attempts'] >= 1 and stage in ('review1', 'review2'))):
                            self.finish(task, 'not_ready', 'Downstream repair/review attempt limit reached')
                            tasks.pop(0); continue
                    if ((stage in ('translate','correct') and task['translation_attempts'] >= 2) or
                            (stage.startswith('review') and task['review_attempts'] >= 2)):
                        self.finish(task,'not_ready','Hard attempt limit reached')
                        tasks.pop(0)
                        continue
                    try:
                        stage_budget.enforce(task, self.state.candidate(task))
                        line,cost,input_bound = build_request(self.config,self.state,task, campaign=campaign)
                    except ContractError as exc:
                        self.finish(task,'not_ready',str(exc)); tasks.pop(0); continue
                    raw = canonical(line)+b'\n'
                    if len(raw) > self.config.runtime['max_batch_bytes']:
                        self.finish(task,'not_ready','Single request exceeds batch byte limit'); tasks.pop(0); continue
                    if size+len(raw) > self.config.runtime['max_batch_bytes']:
                        break
                    if available is not None and selected_cost + Decimal(str(cost)) > available:
                        budget_waiting = True
                        break
                    selected_cost += Decimal(str(cost))
                    selected.append(task); lines.append(raw); costs.append(cost); size += len(raw); tasks.pop(0)
                if not selected:
                    # Let credit accrue for this request instead of starving a
                    # stronger or longer translation behind cheaper new work.
                    if budget_waiting:
                        return prepared_count
                    break
                batch_id = uuid4().hex
                payload = b''.join(lines)
                batch = {'id':batch_id,'campaign':campaign_id,'stage':stage,'model':model,
                         'status':'prepared','created_at':now(),'tasks':[t['id'] for t in selected],
                         'custom_ids':[t['id']+':'+stage for t in selected],
                         'payload_sha256':digest(payload),'reserved_usd':round(sum(costs),6),
                         'input_file_id':None,'remote_id':None}
                write_text(self.state.path(f'state/batches/{batch_id}/input.jsonl'),payload.decode('utf-8'))
                self.state.save_batch(batch)
                for task in selected:
                    task['status'],task['batch'] = 'in_batch',batch_id
                    task['review_attempts' if stage.startswith('review') else 'translation_attempts'] += 1
                    self.state.save_task(task)
                campaign['reserved_usd'] = round(campaign['reserved_usd']+sum(costs),6)
                self.state.save_campaign(campaign)
                self.checkpoint('runtime: reserve task identities and record cost estimates before OpenAI submission')
                self.submit(batch, continue_work=continue_work)
                prepared_count += 1
                if budget['enabled'] and batch['status'] == 'prepared':
                    return prepared_count
        return prepared_count

    def cancel_campaign(self, identity):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',identity):
            raise ContractError('Invalid campaign ID')
        campaign = self.state.read(f'state/campaigns/{identity}.json')
        if not campaign:
            raise ContractError('Unknown campaign')
        self.state.sync_human_reviews(self.gitstore)
        campaign = self.state.read(f'state/campaigns/{identity}.json')
        if campaign.get('downstream_recovery') and not campaign.get('downstream_acceptance_complete'):
            return downstream.abort_incomplete(self, campaign)
        campaign['cancel_requested'] = True
        self.state.save_campaign(campaign)
        if self.state.read(manual_admission.path(identity)) or manual_admission.needs_resume(self.state, campaign):
            request = self.state.read(f'state/queue/{identity}.json')
            if request is not None:
                manual_admission.resume(self, campaign, request)
        self.checkpoint('runtime: persist explicit campaign cancellation')
        for batch in self.state.batches():
            if batch['campaign'] != identity or batch['status'] in ('collected','results_invalid','upload_failed'):
                continue
            batch['cancel_requested'] = True
            if batch['status'] in ('submitting','submission_unknown') and self.provider:
                self.recover(batch)
            if batch.get('remote_id') and self.provider:
                self.provider.cancel(batch['remote_id'])
                batch['status'] = 'cancelling'
            elif batch['status'] == 'prepared':
                batch['status'] = 'cancelled_before_submission'
                for task_id in batch['tasks']:
                    self.finish(self.state.read(f'state/tasks/{task_id}/task.json'),'cancelled')
            self.state.save_batch(batch)
        for task in self.state.tasks():
            if task['campaign'] == identity and task['status'] == 'queued':
                self.finish(task,'cancelled')
        self.state.derive(self.config)
        self.checkpoint('runtime: record campaign cancellation results')

    def tick(self, *, discover_source=True, discover_only=False, continue_work=None,
             record_collection=True, finalize=True):
        started_at = now()
        published_before = ({(record['language'], record['article_id']):
                             (record.get('published') or {}).get('task') for record in self.state.records()}
                            if finalize and record_collection and not discover_only else None)
        self.continue_work = continue_work
        manual_admission.restore_orphans(self.state)
        self.state.sync_human_reviews(self.gitstore)
        spending.record(self)
        if monthly_budget.ensure_policy(self):
            self.checkpoint('runtime: record the owner-approved shared monthly spending pace')
        if not discover_only and may_continue(continue_work):
            self.retire_legacy_unsubmitted(continue_work=continue_work)
            # Already-funded results progress even if the English scan fails.
            if self.collect(continue_work=continue_work):
                # Preserve settled-usage evidence in subsequent admissions, but
                # do not rescan it before and after every unchanged provider poll.
                autonomous.settle(self)
            self.retire_legacy_unsubmitted(continue_work=continue_work)
        source_available = True
        if discover_source and may_continue(continue_work):
            try:
                self.discover()
                self.state.write('state/discovery-status.json', {'observed_at': now(), 'status': 'complete'})
            except ContractError as exc:
                source_available = False
                self.state.write('state/discovery-status.json', {
                    'observed_at': now(), 'status': 'held', 'detail': str(exc)})
        elif not discover_only and may_continue(continue_work):
            try:
                self.restore_source_cache()
            except ContractError as exc:
                source_available = False
                self.state.write('state/discovery-status.json', {
                    'observed_at': now(), 'status': 'held', 'detail': str(exc)})
        for campaign in self.state.campaigns():
            if not may_continue(continue_work):
                break
            if campaign.get('autonomous') and not campaign.get('automatic_acceptance_complete') and not campaign.get('cancel_requested'):
                autonomous.stage_accepted(self, campaign)
        remaining_batches = self.config.runtime['max_batches_per_tick']

        def prepare_available(campaign=None):
            nonlocal remaining_batches
            if (discover_only or not may_continue(continue_work) or remaining_batches == 0
                    or campaign is not None and not campaign.get('tasks')):
                return
            prepared = self.prepare(continue_work=continue_work, max_batches=remaining_batches,
                                    campaign_ids={campaign['id']} if campaign is not None else None)
            if remaining_batches is not None:
                remaining_batches -= prepared

        # Existing queued stages go first. Then each admitted campaign can fill
        # provider batches immediately, before a large archive admission backlog
        # consumes this runner's whole window. A configured finite preparation
        # limit is shared across all calls; null leaves throughput to the provider.
        prepare_available()
        if (discover_source or not discover_only) and source_available and may_continue(continue_work):
            autonomous.enqueue(self, continue_work=continue_work)
        if not discover_only and source_available and may_continue(continue_work):
            self.accept_queue(continue_work=continue_work, after_accept=prepare_available)
        if finalize:
            return self.finalize(started_at=started_at, published_before=published_before,
                                 record_collection=record_collection and not discover_only)
        # A polling tick still leaves a coherent publication checkpoint. Detailed
        # reports and aggregate counters are finalized once for the whole window.
        if may_continue(continue_work):
            self.checkpoint('runtime: checkpoint collection progress')

    def finalize(self, *, started_at=None, published_before=None, record_collection=False,
                 message='runtime: update source discovery and translation publication index'):
        """Finish one durable window, keeping reporting outside its polling loop."""
        autonomous.settle(self)
        task_list = self.state.tasks()
        task_by_id = {task['id']: task for task in task_list}
        campaigns = self.state.campaigns()
        for campaign in campaigns:
            if campaign.get('downstream_recovery') and not campaign.get('downstream_acceptance_complete'):
                continue
            if campaign['dry_run']:
                continue
            tasks = [task_by_id[identity] for identity in campaign['tasks']]
            previous = {key: campaign.get(key) for key in ('admission_counts', 'status', 'task_counts')}
            admissions = manual_admission.counts(self.state, campaign)
            if manual_admission.needs_resume(self.state, campaign):
                campaign['admission_counts'] = admissions
            campaign['status'] = (
                'admission_attention' if not campaign.get('cancel_requested') and admissions.get('attention') else
                'admission_pending' if not campaign.get('cancel_requested') and any(admissions.get(s) for s in ('pending', 'ready')) else
                'finished' if all(t['status'] in TERMINAL for t in tasks) else 'active')
            campaign['task_counts'] = dict(sorted({s:sum(t['status']==s for t in tasks) for s in {t['status'] for t in tasks}}.items()))
            if any(campaign.get(key) != value for key, value in previous.items()):
                self.state.save_campaign(campaign)
        source = self.state.read('state/source.json', {'revision':None,'articles':{},'issues':[]})
        heartbeat = self.state.read('state/heartbeat.json',{})
        snapshot = {'utc_date':now()[:10],
            'source_revision':source['revision'],'articles_discovered':len(source['articles']),
            'issues_discovered':len(source['issues']),
            'pending_tasks':sum(t['status'] not in TERMINAL for t in task_list),
            'unfinished_manual_admissions':sum(sum(n for status,n in manual_admission.counts(self.state,c).items()
                if status in manual_admission.UNFINISHED) for c in campaigns if not c.get('cancel_requested'))}
        if heartbeat != snapshot:
            self.state.write('state/heartbeat.json',snapshot)
        completed_at = now()
        self.state.write('state/report-generation.json', {'generated_at': completed_at})
        # Window statistics belong to the finalizer; checkpoint freshness does not.
        if record_collection:
            self.state.write('state/last-collection.json', {
                'started_at': started_at, 'completed_at': completed_at, 'operation': 'collect',
                'newly_published': sum(bool(record.get('published')) and
                    record['published']['task'] != published_before.get((record['language'], record['article_id']))
                    for record in self.state.records())})
        # Reuse the projection that derive just validated. Capture its inputs
        # first, so any replacement during derivation invalidates the next key.
        key = self._publication_inputs.key(self.config)
        result = self.state.derive(self.config)
        self._publication_index_key = key
        self._publication_index = result
        self.checkpoint(message)
        return result
