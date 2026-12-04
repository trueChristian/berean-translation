"""Official OpenAI SDK adapter. Batch creation is NEVER transparently retried."""
from __future__ import annotations
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import os
from typing import Protocol
from .common import ContractError


class BatchCreationDeferred(Exception):
    """A received transient HTTP 429 definitively rejected this create call.

    The collector can retry the same durable submission after the provider's
    delay. This carries only allowlisted fields, never response bodies, headers,
    credentials or an SDK exception message.
    """
    def __init__(self, retry_after_seconds: float | None, code: str = 'rate_limit_exceeded'):
        super().__init__('Batch creation was rate limited; wait before retrying the saved request')
        self.retry_after_seconds = retry_after_seconds
        self.code = code


class BatchCreationBlocked(BatchCreationDeferred):
    """A confirmed 429 account limit rejected creation until access is restored."""


ACCOUNT_LIMIT_CODES = {'insufficient_quota', 'credit_balance_exhausted',
                       'organization_spend_limit_exceeded', 'project_spend_limit_exceeded',
                       'api_key_spend_limit_exceeded', 'organization_usage_limit_exceeded'}


def _retry_after(headers, *, at=None):
    """Parse both standard Retry-After forms without shortening long delays."""
    delays = []
    for header, divisor in (('retry-after-ms', 1000), ('retry-after', 1)):
        raw = headers.get(header)
        if raw is None:
            raw = headers.get('Retry-After-Ms' if divisor == 1000 else 'Retry-After')
        if raw is None:
            continue
        try:
            delay = float(raw) / divisor
            if math.isfinite(delay) and delay >= 0:
                delays.append(delay)
                continue
        except (TypeError, ValueError, OverflowError):
            pass
        if header == 'retry-after':
            try:
                timestamp = parsedate_to_datetime(str(raw))
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                delays.append(max(0.0, (timestamp - (at or datetime.now(timezone.utc))).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                pass
    return max(delays) if delays else None


def confirmed_rate_limit(error, *, at=None):
    """Recognize a known transient API rejection, never a timeout or quota cap.

    APIStatusError exposes the received response and status_code. Checking both
    keeps a connection failure with no HTTP response on the reconciliation path.
    A 429 can also be a billing/spend restriction, so the error code must describe
    a transient rate limit before the collector is allowed to retry creation.
    """
    response = getattr(error, 'response', None)
    if getattr(error, 'status_code', None) != 429 or getattr(response, 'status_code', None) != 429:
        return None
    body = getattr(error, 'body', None)
    detail = body.get('error', body) if isinstance(body, dict) else {}
    detail = detail if isinstance(detail, dict) else {}
    code = getattr(error, 'code', None) or detail.get('code')
    kind = getattr(error, 'type', None) or detail.get('type')
    if code not in ('rate_limit_exceeded', 'slow_down'):
        if code is not None or kind != 'rate_limit_error':
            return None
        code = 'rate_limit_exceeded'
    headers = getattr(response, 'headers', {})
    delay = _retry_after(headers, at=at) if hasattr(headers, 'get') else None
    return BatchCreationDeferred(delay, code)


def confirmed_account_limit(error, *, at=None):
    """Keep a definite provider-account rejection distinct from unknown creation."""
    response = getattr(error, 'response', None)
    if getattr(error, 'status_code', None) != 429 or getattr(response, 'status_code', None) != 429:
        return None
    body = getattr(error, 'body', None)
    detail = body.get('error', body) if isinstance(body, dict) else {}
    detail = detail if isinstance(detail, dict) else {}
    code = getattr(error, 'code', None) or detail.get('code')
    if code not in ACCOUNT_LIMIT_CODES:
        return None
    headers = getattr(response, 'headers', {})
    delay = _retry_after(headers, at=at) if hasattr(headers, 'get') else None
    return BatchCreationBlocked(delay, code)


class BatchProvider(Protocol):
    def upload(self, payload: bytes, name: str) -> str: ...
    def create(self, input_file_id: str, key: str, campaign: str) -> dict: ...
    def retrieve(self, batch_id: str) -> dict: ...
    def find(self, key: str) -> list[dict]: ...
    def content(self, file_id: str) -> bytes: ...
    def cancel(self, batch_id: str) -> dict: ...


class OpenAIProvider:
    def __init__(self, api_key: str | None = None, client=None):
        if client is None:
            key = api_key or os.environ.get('OPENAI_API_KEY')
            if not key:
                raise ContractError('Add the OPENAI_API_KEY repository Actions secret')
            from openai import OpenAI
            client = OpenAI(api_key=key, timeout=90.0, max_retries=0,
                            base_url='https://api.openai.com/v1')
        self.client = client

    @staticmethod
    def data(value) -> dict:
        return value.model_dump(mode='json') if hasattr(value,'model_dump') else dict(value)

    def upload(self, payload: bytes, name: str) -> str:
        result = self.client.files.create(file=(name,payload,'application/jsonl'),purpose='batch')
        return result.id

    def create(self, input_file_id: str, key: str, campaign: str) -> dict:
        try:
            result = self.client.batches.create(input_file_id=input_file_id,
                         endpoint='/v1/chat/completions', completion_window='24h',
                         metadata={'application':'berean-translation','submission_key':key,'campaign':campaign})
        except Exception as exc:
            rejected = confirmed_rate_limit(exc) or confirmed_account_limit(exc)
            if rejected is not None:
                raise rejected from None
            raise
        return self.data(result)

    def retrieve(self, batch_id: str) -> dict:
        return self.data(self.client.batches.retrieve(batch_id))

    def find(self, key: str) -> list[dict]:
        # SDK auto-pagination: absence is NOT permission to resubmit an uncertain create.
        matches = []
        for result in self.client.batches.list(limit=100):
            item = self.data(result)
            if (item.get('metadata') or {}).get('submission_key') == key:
                matches.append(item)
        return matches

    def content(self, file_id: str) -> bytes:
        response = self.client.files.content(file_id)
        return response.content

    def cancel(self, batch_id: str) -> dict:
        return self.data(self.client.batches.cancel(batch_id))
