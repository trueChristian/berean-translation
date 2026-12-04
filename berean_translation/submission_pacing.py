"""Operator-controlled spacing of paid submissions, independent of quality."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import re

from .common import ContractError, now

ENVIRONMENT_VARIABLE = 'BEREAN_BATCH_SUBMISSION_INTERVAL_SECONDS'
STATE_PATH = 'state/submission-pacing.json'


def configure(config, environment=None):
    """An Actions variable can override the checked-in operational default."""
    environment = os.environ if environment is None else environment
    value = config.runtime.get('batch_submission_interval_seconds', 0)
    override = environment.get(ENVIRONMENT_VARIABLE, '').strip()
    if override:
        if not re.fullmatch(r'[0-9]+', override):
            raise ContractError(f'{ENVIRONMENT_VARIABLE} must be a nonnegative integer')
        value = int(override)
    if type(value) is not int or value < 0:
        raise ContractError('Batch submission interval must be a nonnegative integer')
    config.runtime['batch_submission_interval_seconds'] = value


def interval(config):
    return config.runtime.get('batch_submission_interval_seconds', 0)


def _stamp(value):
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('timezone required')
        return parsed.astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ContractError('Submission pacing needs a valid timestamp with timezone') from exc


def _last_attempt(state, batches=None):
    # The state writer is serialized. Cache the historical scan for this writer
    # instance, but reread the small durable marker after every checkpoint.
    if not getattr(state, '_submission_pacing_loaded', False):
        values = []
        for batch in state.batches() if batches is None else batches:
            if batch.get('submission_started_at'):
                values.append(_stamp(batch['submission_started_at']))
            values.extend(_stamp(item['submission_started_at'])
                          for item in batch.get('creation_rejections', []))
        state._submission_pacing_last = max(values) if values else None
        state._submission_pacing_loaded = True
    marker = state.read(STATE_PATH)
    latest = state._submission_pacing_last
    if marker is not None:
        if (not isinstance(marker, dict) or set(marker) != {'version', 'batch_id', 'last_attempt_at'}
                or type(marker['version']) is not int or marker['version'] != 1
                or not isinstance(marker['batch_id'], str)
                or not re.fullmatch(r'[0-9a-f]{32}', marker['batch_id'])):
            raise ContractError('Submission pacing marker is invalid')
        recorded = _stamp(marker['last_attempt_at'])
        latest = max(latest, recorded) if latest else recorded
    return latest


def next_submission(config, state, *, batches=None):
    """Return the opening of the next interval, without writing or sleeping."""
    seconds = interval(config)
    if not seconds:
        return None
    latest = _last_attempt(state, batches)
    if latest is None:
        return None
    try:
        return latest + timedelta(seconds=seconds)
    except OverflowError as exc:
        raise ContractError('Batch submission interval exceeds the timestamp range') from exc


def ready(config, state, *, at=None, batches=None):
    deadline = next_submission(config, state, batches=batches)
    return deadline is None or _stamp(now() if at is None else at) >= deadline


def defer(engine, batch):
    """Defer only new creation; the caller handles reconciliation separately."""
    deadline = next_submission(engine.config, engine.state)
    if deadline is None or _stamp(now()) >= deadline:
        batch.pop('pacing_not_before', None)
        return False
    batch['pacing_not_before'] = deadline.isoformat()
    engine.state.save_batch(batch)
    return True


def record(engine, batch, *, at):
    """Join the caller's intent/result checkpoint; never create a new checkpoint.

    The intent covers interrupted or uncertain calls. Recording again after the
    provider returns also spaces successful and rejected attempts from their
    completion, so a slow checkpoint cannot cause an immediate second purchase.
    """
    if not interval(engine.config):
        return
    recorded = _stamp(at)
    latest = _last_attempt(engine.state)
    recorded = max(latest, recorded) if latest else recorded
    engine.state.write(STATE_PATH, {'version': 1, 'batch_id': batch['id'],
                                  'last_attempt_at': recorded.isoformat()})
    engine.state._submission_pacing_last = recorded
