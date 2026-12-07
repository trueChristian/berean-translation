"""Offline selection boundaries retain exact work and paid admission checks."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from berean_translation import autonomous, manual_admission
from berean_translation.common import ContractError
from support import A, B, setup


class AutomaticSelectionBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.config, self.state, self.source, self.provider,
         self.git, self.engine) = setup(self.root)
        self.config.languages = {'afr': self.config.languages['afr']}
        self.config.runtime['autonomous_translation'].update(
            enabled=True, page_size=None, max_active_tasks=None)
        self.config.runtime['automatic_new_translation'] = True
        self.engine.discover()

    def test_enqueue_does_not_rescan_history_before_admission(self):
        with patch.object(autonomous, 'ledger', side_effect=AssertionError('early history scan')):
            identities = autonomous.enqueue(self.engine)
        self.assertEqual(len(identities), 1)
        request = self.state.read(f'state/queue/{identities[0]}.json')
        self.assertEqual({(item['language'], item['article_id'])
                          for item in autonomous.request_selections(request)},
                         {('afr', A), ('afr', B)})
        self.assertEqual(self.state.tasks(), [])
        self.assertEqual(self.provider.create_calls, 0)
        with patch.object(autonomous, 'ledger', wraps=autonomous.ledger) as validate:
            autonomous.accept(self.engine, request)
        self.assertEqual(validate.call_count, 1)
        self.assertEqual(len(self.state.tasks()), 2)

    def test_corrupt_authority_still_blocks_admission_before_tasks_or_paid_work(self):
        identity = autonomous.enqueue(self.engine)[0]
        request_path = self.state.path(f'state/queue/{identity}.json')
        original_request = request_path.read_bytes()
        request = self.state.read(f'state/queue/{identity}.json')
        authority = self.state.read(autonomous.AUTHORITY_PATH)
        authority['sha256'] = '0' * 64
        self.state.write(autonomous.AUTHORITY_PATH, authority)
        with self.assertRaisesRegex(ContractError, 'authority or historical allocation'):
            autonomous.accept(self.engine, request)
        self.assertEqual(request_path.read_bytes(), original_request)
        self.assertEqual(self.state.tasks(), [])
        self.assertEqual(self.state.campaigns(), [])
        self.assertEqual(self.state.batches(), [])
        self.assertEqual(self.provider.upload_calls, 0)
        self.assertEqual(self.provider.create_calls, 0)

    def test_expired_window_does_not_start_an_archive_selection(self):
        with patch.object(autonomous, 'selection', side_effect=AssertionError('expired scan')):
            self.assertEqual(autonomous.enqueue(self.engine, continue_work=lambda: False), [])
        self.assertFalse(list((self.root / 'state/queue').glob('*.json')))
        self.assertIsNone(self.state.read(autonomous.AUTHORITY_PATH))
        self.assertEqual(self.provider.create_calls, 0)

    def test_expiry_during_inventory_defers_selection_without_losing_work(self):
        available = True
        original = manual_admission.claims

        def finish_inventory(*args, **kwargs):
            nonlocal available
            result = original(*args, **kwargs)
            available = False
            return result

        with patch.object(manual_admission, 'claims', side_effect=finish_inventory), \
                patch.object(autonomous, 'selection', side_effect=AssertionError('expired scan')):
            self.assertEqual(autonomous.enqueue(self.engine, continue_work=lambda: available), [])
        self.assertEqual(self.state.tasks(), [])
        identities = autonomous.enqueue(self.engine)
        request = self.state.read(f'state/queue/{identities[0]}.json')
        self.assertEqual({item['article_id'] for item in autonomous.request_selections(request)}, {A, B})
        self.assertEqual(self.provider.create_calls, 0)

    def test_selected_pairs_are_checkpointed_when_window_expires_before_queue_write(self):
        available = True
        original = autonomous.selection

        def finish_selection(engine, language, article, *args, **kwargs):
            nonlocal available
            result = original(engine, language, article, *args, **kwargs)
            if article['id'] == B:
                available = False
            return result

        with patch.object(autonomous, 'selection', side_effect=finish_selection):
            identities = autonomous.enqueue(self.engine, continue_work=lambda: available)
        self.assertFalse(available)
        self.assertEqual(len(identities), 1)
        path = self.state.path(f'state/queue/{identities[0]}.json')
        original_request = path.read_bytes()
        self.assertIn('runtime: enqueue exact archive work before admission and paid requests', self.git.checkpoints)
        self.assertEqual(autonomous.enqueue(self.engine), [])
        self.assertEqual(path.read_bytes(), original_request)
        self.assertEqual(self.state.tasks(), [])
        self.assertEqual(self.provider.create_calls, 0)


if __name__ == '__main__':
    unittest.main()
