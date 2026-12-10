"""Calendar-month spending pace, using durable evidence rather than a dashboard.

Only new purchases are gated. Collection, reconciliation and publication remain
the caller's responsibility even when accounting is incomplete or exhausted.
An uncertain charge retains its conservative reservation; it is never zeroed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import re

from .common import ContractError, canonical, digest, json_hash, loads, money, now, read_json, read_regular_bytes
from .publication_cache import file_signature
from .requests import reserve_cost, usage_cost

MICRO = Decimal('0.000001')
ZERO = Decimal(0)
TERMINAL = {'completed', 'failed', 'expired', 'cancelled'}
POLICY = {
    'version': 1,
    'authorization': 'owner-2026-12-10-monthly-paced-spending',
    'applies_to': 'all-new-batch-creations',
    'limit_setting': 'monthly_budget_usd',
    'release': 'continuous-proportion-of-UTC-calendar-month',
    'uncertain_usage': 'retain-conservative-reservation',
}
POLICY_PATH = 'state/policies/monthly-paced-spending.json'


def limit(config):
    """Absent/null retains the historical disabled setting, never a zero cap."""
    value = config.runtime.get('monthly_budget_usd')
    if value is None:
        return None
    try:
        result = money(value)
    except (ContractError, TypeError) as exc:
        raise ContractError('Monthly budget must be null or a positive USD amount') from exc
    if result <= 0:
        raise ContractError('Monthly budget must be null or a positive USD amount')
    return result


def _stamp(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None:
            raise ValueError('timezone required')
        return result.astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ContractError('Monthly budget needs a valid timestamp with timezone') from exc


def _usd(value, rounding=ROUND_CEILING):
    return format(value.quantize(MICRO, rounding=rounding), '.6f')


def _month(at):
    start = datetime(at.year, at.month, 1, tzinfo=timezone.utc)
    end = (datetime(at.year + 1, 1, 1, tzinfo=timezone.utc) if at.month == 12 else
           datetime(at.year, at.month + 1, 1, tzinfo=timezone.utc))
    return start, end


def _micros(delta):
    return ((delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds)


def _paid(batch):
    if batch.get('remote_id'):
        return True
    if batch.get('create_not_called') is True:
        return False
    return bool(batch.get('submission_started_at')) or batch.get('status') in (
        'submitting', 'submission_unknown', 'submitted', 'cancelling', 'collected', 'results_invalid')


def _terminal_at(batch):
    if batch.get('remote_status') not in TERMINAL:
        return None
    stamps = []
    for key in ('remote_completed_at', 'remote_failed_at', 'remote_expired_at', 'remote_cancelled_at'):
        value = batch.get(key)
        if value is not None:
            if type(value) is not int or value < 0:
                raise ContractError('Invalid provider terminal timestamp')
            try:
                stamps.append(datetime.fromtimestamp(value, timezone.utc))
            except (ValueError, OverflowError, OSError) as exc:
                raise ContractError('Invalid provider terminal timestamp') from exc
    if stamps:
        return max(stamps)
    # Older collectors predate the explicit provider-clock fields. A recorded
    # terminal status plus completed collection is an upper bound on execution,
    # not a claim that the local timestamp was the provider's billing timestamp.
    if batch.get('status') == 'collected':
        value = batch.get('collected_at') or batch.get('completed_at')
        if value is not None:
            return _stamp(value)
    return None


def _started_at(batch):
    stamps = []
    if batch.get('submission_started_at'):
        stamps.append(_stamp(batch['submission_started_at']))
    value = batch.get('remote_created_at')
    if value is not None:
        if type(value) is not int or value < 0:
            raise ContractError('Invalid provider creation timestamp')
        try:
            stamps.append(datetime.fromtimestamp(value, timezone.utc))
        except (ValueError, OverflowError, OSError) as exc:
            raise ContractError('Invalid provider creation timestamp') from exc
    if stamps:
        return min(stamps)
    # Legacy creation intent may be absent. Preparation is an earlier bound,
    # never a reason to assume that a remote charge did not happen.
    return _stamp(batch['created_at']) if batch.get('created_at') else None


class _Evidence:
    """Reuse unchanged JSON/payload reads, observing atomic writes and rebases."""
    def __init__(self, state):
        self.state = state
        self.files = {}
        self.payloads = {}
        self.assessed = {}

    def read(self, relative, *, raw=False, inventory_path=None):
        path = self.state.path(relative) if inventory_path is None else inventory_path
        signature = file_signature(path)
        key = (relative, raw)
        previous = self.files.get(key)
        if previous is not None and previous[0] == signature:
            return previous[1]
        value = (read_regular_bytes(path) if raw else read_json(path)) if signature is not None else None
        self.files[key] = (signature, value)
        return value

    def batches(self):
        return [self.read(path.relative_to(self.state.root).as_posix(), inventory_path=path)
                for path in sorted((self.state.root / 'state/batches').glob('*/batch.json'))]

    def requests(self, batch):
        """Reconstruct each exact request's bound from its frozen model prices."""
        identities, stage = batch.get('tasks'), batch.get('stage')
        if (not isinstance(identities, list) or not identities
                or any(not isinstance(identity, str) for identity in identities)
                or len(set(identities)) != len(identities)
                or stage not in ('translate', 'correct', 'review1', 'review2')
                or batch.get('custom_ids') != [identity + ':' + stage for identity in identities]):
            raise ContractError('Batch request identities do not match its exact task/stage inventory')
        paths = [f'state/campaigns/{batch["campaign"]}.json',
                 f'state/batches/{batch["id"]}/input.jsonl',
                 *[f'state/tasks/{identity}/task.json' for identity in identities]]
        signatures = tuple(file_signature(self.state.path(path)) for path in paths)
        binding = {key: batch.get(key) for key in ('id', 'campaign', 'model', 'stage', 'tasks',
                                                  'custom_ids', 'payload_sha256', 'reserved_usd')}
        key = (json_hash(binding), signatures)
        cached = self.payloads.get(batch['id'])
        if cached is not None and cached[0] == key:
            return cached[1]
        campaign = self.read(paths[0])
        payload = self.read(paths[1], raw=True)
        if not isinstance(campaign, dict) or campaign.get('id') != batch['campaign']:
            raise ContractError('Frozen campaign cost provenance is missing')
        if not isinstance(payload, bytes) or digest(payload) != batch.get('payload_sha256'):
            raise ContractError('Immutable batch payload is missing or its hash changed')
        models = campaign.get('models')
        model = models.get(batch.get('model')) if isinstance(models, dict) else None
        if not isinstance(model, dict) or not isinstance(model.get('api_model'), str):
            raise ContractError('Frozen model cost provenance is missing')
        for field in ('input_batch_usd_per_million', 'output_batch_usd_per_million',
                      'cached_input_batch_usd_per_million', 'cache_write_batch_usd_per_million'):
            if field in model:
                value = Decimal(str(model[field]))
                if not value.is_finite() or value < 0:
                    raise ContractError('Frozen model prices are invalid')
        rows = [loads(line) for line in payload.splitlines() if line.strip()]
        if (len(rows) != len(identities) or any(not isinstance(row, dict) for row in rows)
                or [row.get('custom_id') for row in rows] != batch['custom_ids']):
            raise ContractError('Immutable payload does not contain the exact batch requests')
        costs = {}
        for identity, row, path in zip(identities, rows, paths[2:]):
            task = self.read(path)
            if (not isinstance(task, dict) or task.get('id') != identity
                    or task.get('campaign') != batch['campaign']
                    or not isinstance(task.get('models'), dict)
                    or task['models'].get(batch['model']) != model
                    or task.get('review_model' if stage.startswith('review') else 'model') != batch['model']):
                raise ContractError('Task and frozen batch model provenance disagree')
            body = row.get('body')
            if (row.get('method') != 'POST' or row.get('url') != '/v1/chat/completions'
                    or not isinstance(body, dict) or body.get('model') != model['api_model']
                    or type(body.get('max_completion_tokens')) is not int
                    or body['max_completion_tokens'] <= 0):
                raise ContractError('Request model or token-bound provenance is invalid')
            costs[row['custom_id']] = money(reserve_cost(
                model, len(canonical(body)) + 4096, body['max_completion_tokens']))
        # A protected-work partition may reuse a larger parent reservation.
        # It must never claim a smaller bound than its actual frozen payload.
        if sum(costs.values(), ZERO) > money(batch.get('reserved_usd')):
            raise ContractError('Prepared cost reservation understates its exact request bounds')
        value = (costs, model)
        self.payloads[batch['id']] = (key, value)
        return value

    def amounts(self, batch):
        # Collected inputs and attempts are immutable and already validated by
        # the runtime. Rechecking every historical attempt on each purchase
        # would starve collection. A changed batch record (including transition
        # to collected) invalidates this writer-local proof; a fresh State always
        # bootstraps from disk. Candidate request_costs still checks signatures.
        key = json_hash(batch)
        cached = self.assessed.get(batch['id'])
        if cached is not None and cached[0] == key:
            return cached[1]
        costs, model = self.requests(batch)
        priced, reserved = ZERO, ZERO
        can_settle = batch.get('status') == 'collected' and batch.get('remote_status') in TERMINAL
        for identity, bound in costs.items():
            amount = None
            if can_settle:
                task, stage = identity.rsplit(':', 1)
                attempt = self.read(f'state/tasks/{task}/attempts/{stage}.json')
                response = attempt.get('response') if isinstance(attempt, dict) else None
                if (isinstance(response, dict) and attempt.get('stage') == stage
                        and response.get('model') == model['api_model']):
                    amount = usage_cost(model, response.get('usage'))
            if amount is None:
                reserved += bound
            else:
                number = Decimal(str(amount))
                if not number.is_finite() or number < 0:
                    raise ContractError('Reported priced usage is invalid')
                if number > bound:
                    raise ContractError('Reported usage exceeds its conservative request reservation')
                priced += number
        result = (priced, reserved, sum(costs.values(), ZERO))
        self.assessed[batch['id']] = (key, result)
        return result


def _evidence(state):
    if not hasattr(state, '_monthly_budget_evidence'):
        state._monthly_budget_evidence = _Evidence(state)
    return state._monthly_budget_evidence


def request_costs(state, batch):
    """Return exact per-custom-ID upper bounds without changing historical bytes."""
    try:
        costs, _ = _evidence(state).requests(batch)
    except ContractError:
        raise
    except (OSError, KeyError, TypeError, AttributeError, ValueError, InvalidOperation, OverflowError) as exc:
        raise ContractError('Exact request cost evidence is incomplete or invalid') from exc
    return dict(costs)


def batch_cost(state, batch):
    return sum(request_costs(state, batch).values(), ZERO)


def _reservation(batch, expected):
    amount = money(batch.get('reserved_usd'))
    if amount < expected:
        raise ContractError('Paid request bounds exceed their preserved reservation')
    for record in batch.get('monthly_budget_reservations', []):
        if (not isinstance(record, dict) or type(record.get('version')) is not int or record['version'] != 1
                or record.get('policy') != POLICY['authorization']
                or record.get('payload_sha256') != batch.get('payload_sha256')
                or record.get('period') != _stamp(record.get('reserved_at')).strftime('%Y-%m')
                or money(record.get('amount_usd')) != expected):
            raise ContractError('Monthly reservation evidence is invalid')
    return amount


def snapshot(config, state, *, at=None, batches=None, cost=0, exclude_batch=None):
    """Read the current UTC allowance and conservative outstanding exposure.

    A cross-month batch is counted in each month it overlaps. Old terminal
    work with a proven end is excluded; unresolved older liabilities carry.
    ``exclude_batch`` cannot remove a potentially paid batch from accounting.
    Unknown cost evidence blocks new purchases through ``issues`` rather than
    raising and preventing the caller from collecting already-paid results.
    """
    cap = limit(config)
    if cap is None:
        return {'enabled': False, 'affordable': True, 'available_usd': None,
                'next_eligible_at': None, 'issues': []}
    requested = money(cost)
    checked = _stamp(now() if at is None else at)
    start, end = _month(checked)
    elapsed, duration = _micros(checked - start), _micros(end - start)
    released = (cap * Decimal(elapsed) / Decimal(duration)).quantize(MICRO, rounding=ROUND_FLOOR)
    evidence = _evidence(state)
    priced, reserved, carry = ZERO, ZERO, ZERO
    issues, unknown, seen = [], [], set()
    try:
        inventory = evidence.batches() if batches is None else batches
    except (ContractError, OSError, ValueError) as exc:
        inventory = []
        issues.append({'batch_id': None, 'detail': 'Batch inventory is unreadable: ' + type(exc).__name__})
    for batch in inventory:
        identity = batch.get('id') if isinstance(batch, dict) else None
        try:
            if not isinstance(batch, dict) or not isinstance(identity, str) or identity in seen:
                raise ContractError('Batch inventory contains an invalid or duplicate identity')
            seen.add(identity)
            if not _paid(batch):
                continue
            terminal = _terminal_at(batch)
            began = _started_at(batch)
            if began is not None and (began > checked or terminal is not None and terminal < began):
                raise ContractError('Batch accounting timestamps contradict the current clock')
            if terminal is not None and terminal < start:
                continue
            actual, pending, bound = evidence.amounts(batch)
            _reservation(batch, bound)
            priced += actual
            reserved += pending
            if pending:
                unknown.append(identity)
            if terminal is None or terminal >= end:
                carry += actual + pending
        except (ContractError, OSError, KeyError, TypeError, AttributeError, ValueError, InvalidOperation, OverflowError) as exc:
            issues.append({'batch_id': identity, 'detail': str(exc) if isinstance(exc, ContractError)
                           else 'Incomplete cost evidence: ' + type(exc).__name__})
    committed = (priced + reserved).quantize(MICRO, rounding=ROUND_CEILING)
    available = max(ZERO, released - committed) if not issues else ZERO
    remaining = max(ZERO, cap - committed) if not issues else ZERO
    allowed = not issues and max(requested, MICRO) <= available
    next_at = None
    if not issues:
        needed = committed + max(requested, MICRO)
        if needed <= released:
            next_at = checked
        elif needed < cap:
            offset = int((needed * Decimal(duration) / cap).to_integral_value(rounding=ROUND_CEILING))
            next_at = start + timedelta(microseconds=offset)
        elif carry + max(requested, MICRO) < cap:
            _, following_end = _month(end)
            offset = int(((carry + max(requested, MICRO)) * Decimal(_micros(following_end-end)) / cap)
                         .to_integral_value(rounding=ROUND_CEILING))
            next_at = end + timedelta(microseconds=offset)
    return {'enabled': True, 'period': start.strftime('%Y-%m'),
            'period_start': start.isoformat(), 'period_end': end.isoformat(),
            'monthly_limit_usd': _usd(cap), 'released_usd': _usd(released),
            'priced_usage_usd': _usd(priced), 'reserved_usd': _usd(reserved),
            'committed_usd': _usd(committed), 'available_usd': _usd(available, ROUND_FLOOR),
            'remaining_usd': _usd(remaining, ROUND_FLOOR), 'affordable': allowed,
            'next_eligible_at': next_at.isoformat() if next_at is not None else None,
            'unknown_batch_ids': unknown, 'issues': issues}


def affordable(config, state, cost, *, at=None, batches=None, exclude_batch=None):
    return snapshot(config, state, at=at, batches=batches, cost=cost,
                    exclude_batch=exclude_batch)['affordable']


def ensure_policy(engine):
    """Save the authorization for the caller's next durable checkpoint."""
    if limit(engine.config) is None:
        return False
    existing = engine.state.read(POLICY_PATH)
    if existing is not None:
        if existing != POLICY:
            raise ContractError('Monthly spending policy audit record changed')
        return False
    engine.state.write(POLICY_PATH, POLICY)
    return True


def reserve(engine, batch, *, at=None):
    """Append an allowance reservation while prepared, before caller intent.

    The caller must persist its submitting state and checkpoint before create.
    Definite rejections remain historical reservations but are not live charges;
    the next attempt must pass the allowance check again. Never checkpoint here.
    """
    if limit(engine.config) is None:
        return True
    if batch.get('status') != 'prepared' or _paid(batch):
        raise ContractError('Only a proven unsubmitted prepared batch can reserve spending')
    prior = engine.state.read(f'state/batches/{batch["id"]}/batch.json')
    if prior is not None and _paid(prior):
        return False
    amount = batch_cost(engine.state, batch)
    checked = _stamp(now() if at is None else at)
    if not affordable(engine.config, engine.state, amount, at=checked, exclude_batch=batch['id']):
        return False
    if not isinstance(batch.get('payload_sha256'), str) or not re.fullmatch(r'[0-9a-f]{64}', batch['payload_sha256']):
        raise ContractError('Monthly reservation requires the exact prepared payload hash')
    record = {'version': 1, 'policy': POLICY['authorization'],
              'period': checked.strftime('%Y-%m'), 'reserved_at': checked.isoformat(),
              'amount_usd': _usd(amount), 'payload_sha256': batch['payload_sha256']}
    previous = batch.setdefault('monthly_budget_reservations', [])
    if record not in previous:
        previous.append(record)
    ensure_policy(engine)
    engine.state.save_batch(batch)
    return True
