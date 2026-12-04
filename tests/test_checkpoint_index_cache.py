"""Publication changes refresh the index without rescanning for provider work."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from berean_translation.common import ContractError, read_json
from berean_translation.engine import Engine
from berean_translation.state import State
from support import A, B, drive, queue, setup


class CheckpointIndexCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config, self.state, self.upstream, self.provider, self.git, self.engine = setup(self.root)
        self.engine.discover()

    def watch_projection(self):
        projection = Mock(wraps=self.engine.state.projection)
        self.engine.state.projection = projection
        return projection

    def test_provider_and_unpublished_work_reuse_index_and_restore_stale_file(self):
        projection = self.watch_projection()
        self.engine.checkpoint('initial publication snapshot')
        expected = self.state.read('index.json')
        self.state.write('state/batches/poll.json', {'remote_status': 'in_progress'})
        self.state.save_record({'language': 'afr', 'article_id': B,
                                'published': None, 'history': [{'event': 'requested'}]})
        self.engine.checkpoint('provider and new unpublished task')
        self.state.write('index.json', {'stale': True})
        self.engine.checkpoint('restore the cached publication index')
        self.assertEqual(projection.call_count, 1)
        self.assertEqual(self.state.read('index.json'), expected)
        self.assertEqual(len(self.git.checkpoints), 3)

    def test_source_language_and_repository_changes_refresh_index(self):
        projection = self.watch_projection()
        self.engine.checkpoint('initial snapshot')
        self.upstream.change_source()
        self.engine.discover()
        self.engine.checkpoint('changed English')
        self.assertEqual(self.state.read('index.json')['observed_source_revision'], self.upstream.revision)
        self.config.languages['afr']['tag'] = 'af-NA'
        self.engine.checkpoint('changed language configuration')
        self.config.runtime['source_repository'] = 'fixture/english'
        self.engine.checkpoint('changed repository configuration')
        self.assertEqual(self.state.read('index.json')['source_repository'], 'fixture/english')
        self.assertEqual(projection.call_count, 4)

    def test_publication_metadata_change_refreshes_index(self):
        queue(self.state)
        drive(self.engine, self.provider)
        self.engine = Engine(self.config, self.upstream.client, self.provider, self.git)
        projection = self.watch_projection()
        self.engine.checkpoint('read accepted archive')
        record = self.state.record('afr', A)
        record['published']['model'] = 'recorded-model-change'
        self.state.save_record(record)
        self.engine.checkpoint('refresh changed publication metadata')
        self.engine.checkpoint('unchanged provider bookkeeping')
        entry = next(item for item in self.state.read('index.json')['articles'] if item['id'] == A)
        self.assertEqual(entry['translation_model'], 'recorded-model-change')
        self.assertEqual(projection.call_count, 2)

    def test_failed_projection_blocks_checkpoint_and_retries_uncached(self):
        projection = self.engine.state.projection
        watched = Mock(side_effect=[ContractError('Invalid publication'), projection(self.config)])
        self.engine.state.projection = watched
        with self.assertRaisesRegex(ContractError, 'Invalid publication'):
            self.engine.checkpoint('must not become durable')
        self.assertEqual(self.git.checkpoints, [])
        self.engine.checkpoint('retry after publication repair')
        self.assertEqual(watched.call_count, 2)
        self.assertEqual(self.git.checkpoints, ['retry after publication repair'])

    def test_unchanged_checkpoints_do_not_decode_source_or_record_files_again(self):
        queue(self.state)
        drive(self.engine, self.provider)
        self.engine = Engine(self.config, self.upstream.client, self.provider, self.git)
        projection = self.watch_projection()
        self.engine.checkpoint('initial accepted archive scan')
        with patch('berean_translation.publication_cache.read_json', wraps=read_json) as read:
            self.engine.checkpoint('unchanged provider bookkeeping')
            self.assertEqual(read.call_count, 0)
            record = self.state.record('afr', A)
            record['history'].append({'event':'provider_poll'})
            State(self.root).save_record(record)
            self.engine.checkpoint('history change from another State instance')
            self.assertEqual([call.args[0] for call in read.call_args_list],
                             [self.state.path(f'state/records/afr/{A}.json')])
            self.engine.checkpoint('unchanged after the history update')
            self.assertEqual(read.call_count, 1)
        self.assertEqual(projection.call_count, 1)

    def test_external_atomic_replacement_is_detected_with_unchanged_size_and_mtime(self):
        queue(self.state)
        drive(self.engine, self.provider)
        self.engine = Engine(self.config, self.upstream.client, self.provider, self.git)
        projection = self.watch_projection()
        self.engine.checkpoint('initial snapshot before external replacement')
        path = self.state.path(f'state/records/afr/{A}.json')
        before = path.stat()
        external = State(self.root)
        record = external.record('afr', A)
        replacement_model = 'x' * len(record['published']['model'])
        self.assertNotEqual(record['published']['model'], replacement_model)
        record['published']['model'] = replacement_model
        external.save_record(record)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(path.stat().st_size, before.st_size)
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.engine.checkpoint('accepted record replaced by another writer')
        self.assertEqual(projection.call_count, 2)
        entry = next(item for item in self.state.read('index.json')['articles'] if item['id'] == A)
        self.assertEqual(entry['translation_model'], replacement_model)

    def test_external_record_deletion_and_restoration_refresh_publication_index(self):
        queue(self.state)
        drive(self.engine, self.provider)
        self.engine = Engine(self.config, self.upstream.client, self.provider, self.git)
        projection = self.watch_projection()
        self.engine.checkpoint('initial archive')
        record = self.state.record('afr', A)
        self.state.path(f'state/records/afr/{A}.json').unlink()
        self.engine.checkpoint('external removal of a publication record')
        self.assertNotIn(A, [item['id'] for item in self.state.read('index.json')['articles']])
        State(self.root).save_record(record)
        self.engine.checkpoint('external restoration of a publication record')
        self.assertIn(A, [item['id'] for item in self.state.read('index.json')['articles']])
        self.assertEqual(projection.call_count, 3)

    def test_deleting_an_unpublished_record_does_not_rescan_accepted_content(self):
        self.state.save_record({'language':'afr', 'article_id':A, 'published':None, 'history':[]})
        projection = self.watch_projection()
        self.engine.checkpoint('initial unpublished work')
        self.state.path(f'state/records/afr/{A}.json').unlink()
        self.engine.checkpoint('removed unpublished work')
        self.assertEqual(projection.call_count, 1)

    def test_external_source_replacement_invalidates_without_instance_write_tracking(self):
        projection = self.watch_projection()
        self.engine.checkpoint('initial source catalogue')
        external = State(self.root)
        source = external.read('state/source.json')
        source['revision'] = 'external-source-revision'
        external.write('state/source.json', source)
        self.engine.checkpoint('source catalogue replaced by Git checkout')
        self.assertEqual(self.state.read('index.json')['observed_source_revision'], 'external-source-revision')
        self.assertEqual(projection.call_count, 2)

    def test_record_change_imported_during_checkpoint_is_seen_on_the_next_checkpoint(self):
        queue(self.state)
        drive(self.engine, self.provider)
        self.engine = Engine(self.config, self.upstream.client, self.provider, self.git)
        projection = self.watch_projection()
        self.engine.checkpoint('initial archive')
        checkpoint = self.git.checkpoint

        def rebase(message):
            checkpoint(message)
            external = State(self.root)
            record = external.record('afr', A)
            record['published']['model'] = 'rebased-model'
            external.save_record(record)

        self.git.checkpoint = rebase
        self.engine.checkpoint('Git imports a disjoint remote record')
        self.git.checkpoint = checkpoint
        self.engine.checkpoint('next checkpoint after rebase')
        entry = next(item for item in self.state.read('index.json')['articles'] if item['id'] == A)
        self.assertEqual(entry['translation_model'], 'rebased-model')
        self.assertEqual(projection.call_count, 2)


if __name__ == '__main__':
    unittest.main()
