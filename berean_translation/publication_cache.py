"""Track checkpoint publication inputs without rereading unchanged history.

This is a filesystem observation cache, never a replacement for publication
validation. Atomic State writes and changes imported by Git are observed through
file identity and timestamps, including writes from another State instance.
"""
from __future__ import annotations

from .common import json_hash, read_json


def file_signature(path):
    try:
        value = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
            value.st_mtime_ns, value.st_ctime_ns)


class PublicationIndexInputs:
    def __init__(self, state):
        self.state = state
        self._records = {}
        self._publication_revision = 0
        self._source_signature = None
        self._source_key = None

    def key(self, config):
        """Return a new key only when an input to the public index changes."""
        records = {}
        changed = False
        for path in sorted((self.state.root / 'state/records').glob('*/*.json')):
            signature = file_signature(path)
            previous = self._records.get(path)
            if previous is not None and previous[0] == signature:
                publication = previous[1]
            else:
                record = read_json(path)
                publication = (json_hash((record['language'], record['article_id'], record['published']))
                               if record.get('published') else None)
            records[path] = (signature, publication)
            if publication != (previous[1] if previous is not None else None):
                changed = True
        if any(publication is not None for path, (_, publication) in self._records.items()
               if path not in records):
            changed = True

        source_path = self.state.path('state/source.json')
        source_signature = file_signature(source_path)
        source_key = self._source_key
        if source_key is None or source_signature != self._source_signature:
            source_key = json_hash(read_json(source_path))
        configuration_key = json_hash({
            'source_repository': config.runtime['source_repository'],
            'languages': config.languages,
        })
        # Only retain a complete observation. A failed read must be retried on
        # the next checkpoint, just as a failed full projection must be retried.
        self._records = records
        self._source_signature, self._source_key = source_signature, source_key
        if changed:
            self._publication_revision += 1
        return self._publication_revision, source_key, configuration_key
