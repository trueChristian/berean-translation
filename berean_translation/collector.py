"""Bounded in-run pickup for already-authorized Batch work.

The runner remains the single state writer. This grants no new spending scope,
does not replace the provider's Batch completion window or promise a cron deadline.
"""
from __future__ import annotations
import time
from .common import ContractError

MAX_WAIT_SECONDS = 900
MIN_POLL_SECONDS = 30
MAX_POLL_SECONDS = 300


def collect_window(engine, *, wait_seconds=0, poll_seconds=60, discover_source=True,
                   finalize=True, monotonic=time.monotonic, sleep=time.sleep):
    """Run once, then poll while submitted work remains and time permits.

    The wait budget includes initial inventory scans and the first tick. A positive budget
    also stops that tick from starting another unit of work at a resumable
    boundary. An in-flight unit finishes its durable checkpoints; it is never
    interrupted here. The caller must reserve additional workflow time for
    I/O, final checkpoints and validation. Zero retains a single unrestricted tick.
    Unknown submissions and upload failures use the existing safe recovery path
    on the next collector run; they do not keep this runner alive by themselves.
    Reports are finalized once after polling; intermediate checkpoints still
    synchronize the publication index. The CLI uses finalize=False to write the
    completed collection summary before that final report and checkpoint.
    """
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= MAX_WAIT_SECONDS:
        raise ContractError(f'Collector wait must be 0..{MAX_WAIT_SECONDS} seconds')
    if type(poll_seconds) is not int or not MIN_POLL_SECONDS <= poll_seconds <= MAX_POLL_SECONDS:
        raise ContractError(f'Collector poll interval must be {MIN_POLL_SECONDS}..{MAX_POLL_SECONDS} seconds')
    if type(discover_source) is not bool:
        raise ContractError('Source discovery selection must be boolean')
    if type(finalize) is not bool:
        raise ContractError('Collector finalization selection must be boolean')
    deadline = monotonic() + wait_seconds
    continue_work = (lambda: monotonic() < deadline) if wait_seconds else None
    from .state import State
    actual_state = isinstance(engine.state, State)
    before_batches = {b['id']: (b['status'], b.get('remote_id')) for b in engine.state.batches()} if actual_state else {}
    before_tasks = {t['id'] for t in engine.state.tasks()} if actual_state else set()
    before_publications = {(r['language'], r['article_id']): r.get('published', {}).get('task')
                           for r in engine.state.records() if r.get('published')} if actual_state else {}
    if continue_work is None:
        engine.tick(record_collection=False, finalize=False,
                    **({} if discover_source else {'discover_source': False}))
    else:
        engine.tick(discover_source=discover_source, continue_work=continue_work,
                    record_collection=False, finalize=False)
    ticks = 1
    while True:
        pending = sum(batch['status'] in ('submitted', 'cancelling')
                      for batch in engine.state.batches())
        if not engine.provider:
            reason = 'provider_unavailable'
            break
        if continue_work is not None and not continue_work():
            reason = 'wait_budget_exhausted'
            break
        if not pending:
            reason = 'no_submitted_batches'
            break
        # Do not sleep past the deadline or start a tick at the deadline.
        if monotonic() + poll_seconds >= deadline:
            reason = 'wait_budget_exhausted'
            break
        sleep(poll_seconds)
        if monotonic() >= deadline:
            reason = 'wait_budget_exhausted'
            break
        # Reuse the coherent source snapshot read once at the start of this run.
        engine.tick(discover_source=False, continue_work=continue_work,
                    record_collection=False, finalize=False)
        ticks += 1
    statistics = {}
    if actual_state:
        after = engine.state.batches()
        statistics = {
            'batches_collected': sum(b['status'] == 'collected' and
                                     before_batches.get(b['id'], (None, None))[0] != 'collected' for b in after),
            'batches_submitted': sum(bool(b.get('remote_id')) and
                                     not before_batches.get(b['id'], (None, None))[1] for b in after),
            'tasks_created': sum(t['id'] not in before_tasks for t in engine.state.tasks()),
            'translations_published': sum(r.get('published') is not None and
                r['published'].get('task') != before_publications.get((r['language'], r['article_id']))
                for r in engine.state.records())}
    if finalize:
        engine.finalize()
    return {'ticks': ticks, 'stop_reason': reason, 'submitted_batches': pending,
            'discover_source': discover_source, **statistics,
            'wait_budget_seconds': wait_seconds, 'poll_interval_seconds': poll_seconds}
