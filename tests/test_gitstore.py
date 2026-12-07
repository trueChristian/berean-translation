"""Real local Git repositories exercise non-force checkpoint conflict handling."""
from __future__ import annotations
import contextlib
import io
import subprocess
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch
from berean_translation.common import ContractError, digest, json_hash
from berean_translation.gitstore import GitStore


class GitStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.remote = self.root/'remote.git'; self.worker = self.root/'worker'; self.other = self.root/'other'
        self.run_git(self.root,'init','--bare',str(self.remote))
        self.run_git(self.root,'init','-b','main',str(self.worker))
        self.configure(self.worker)
        (self.worker/'README.md').write_text('fixture')
        self.commit(self.worker,'initial')
        self.run_git(self.worker,'remote','add','origin',str(self.remote))
        self.run_git(self.worker,'push','-u','origin','main')
        self.run_git(self.remote,'symbolic-ref','HEAD','refs/heads/main')
        self.run_git(self.root,'clone',str(self.remote),str(self.other)); self.configure(self.other)
        self.store = GitStore(self.worker,publish=True)
        self.sleep = self.enterContext(patch('berean_translation.gitstore.time.sleep'))
        self.diagnostics = io.StringIO()
        self.enterContext(contextlib.redirect_stderr(self.diagnostics))

    def run_git(self,root,*args):
        return subprocess.run(['git','-C',str(root),*args],check=True,capture_output=True,text=True).stdout.strip()

    def configure(self,root):
        self.run_git(root,'config','user.name','Fixture reviewer')
        self.run_git(root,'config','user.email','reviewer@example.test')

    def commit(self,root,message):
        self.run_git(root,'add','-A'); self.run_git(root,'commit','-m',message)

    def stage_runtime_change(self):
        (self.worker/'state').mkdir(exist_ok=True)
        (self.worker/'state/source.json').write_text('{"worker":true}')
        return self.run_git(self.remote, 'rev-parse', 'main')

    def reject(self, args, detail='remote: HTTP 503 Service Unavailable'):
        return subprocess.CompletedProcess(args, 1, stdout='', stderr=detail)

    def assert_non_force_pushes(self, commands):
        pushes = [args for args in commands if args[0] == 'push']
        self.assertTrue(pushes)
        self.assertTrue(all(args == ('push', 'origin', 'HEAD:refs/heads/main') for args in pushes))

    def test_first_checkpoint_handles_absent_content_directory(self):
        (self.worker/'state').mkdir(); (self.worker/'state/source.json').write_text('{}')
        self.store.checkpoint('test checkpoint')
        remote = self.run_git(self.remote,'show','main:state/source.json')
        self.assertEqual(remote,'{}')

    def test_isolated_untracked_file_is_not_added_to_the_checkpoint(self):
        (self.worker/'state').mkdir()
        (self.worker/'content').mkdir()
        extra = self.worker/'content/editor-copy.html'
        extra.write_text('Unrecognized working file')
        (self.worker/'state/content-isolation.json').write_text(json.dumps({
            'format_version':'1', 'files': {'content/editor-copy.html': {'kind':'file'}}}))
        self.store.checkpoint('record isolation without publishing the working file')
        files = self.run_git(self.remote, 'ls-tree', '-r', '--name-only', 'main').splitlines()
        self.assertIn('state/content-isolation.json', files)
        self.assertNotIn('content/editor-copy.html', files)
        self.assertEqual(extra.read_text(), 'Unrecognized working file')

    def test_pre_staged_isolated_file_is_preserved_for_owner_attention(self):
        (self.worker/'state').mkdir()
        (self.worker/'content').mkdir()
        (self.worker/'content/editor-copy.html').write_text('Staged by an editor')
        (self.worker/'state/content-isolation.json').write_text(json.dumps({
            'format_version':'1', 'files': {'content/editor-copy.html': {'kind':'file'}}}))
        self.run_git(self.worker, 'add', 'content/editor-copy.html')
        before = self.run_git(self.worker, 'diff', '--cached')
        with self.assertRaisesRegex(ContractError, 'already staged'):
            self.store.checkpoint('must not include unrelated staging')
        self.assertEqual(self.run_git(self.worker, 'diff', '--cached'), before)
        self.assertNotIn('content/editor-copy.html', self.run_git(self.remote, 'ls-tree', '-r', '--name-only', 'main'))

    def test_late_unknown_file_cannot_widen_staging_after_empty_inventory(self):
        (self.worker/'state').mkdir()
        (self.worker/'content').mkdir()
        (self.worker/'state/content-isolation.json').write_text('{"format_version":"1","files":{}}')
        late = self.worker/'content/late-editor-copy.html'
        late.write_text('Appeared after synchronization')
        self.store.checkpoint('only accepted content paths may be staged')
        files = self.run_git(self.remote, 'ls-tree', '-r', '--name-only', 'main').splitlines()
        self.assertNotIn('content/late-editor-copy.html', files)
        self.assertEqual(late.read_text(), 'Appeared after synchronization')

    def test_checkpoint_stages_accepted_content_and_ignores_a_late_extra(self):
        record = self.worker/'state/records/afr/a.json'
        record.parent.mkdir(parents=True)
        html = 'content/afr/articles/a.html'
        metadata = 'content/afr/articles/a.json'
        record.write_text(json.dumps({'published':{'html_path':html, 'metadata_path':metadata,
            'html_sha256':digest('Accepted content'), 'metadata_sha256':json_hash({})}}))
        (self.worker/html).parent.mkdir(parents=True)
        (self.worker/html).write_text('Accepted content')
        (self.worker/metadata).write_text('{}')
        original_git = self.store.git
        def concurrent_file(*args, **kwargs):
            if args[:2] == ('add', '-A'):
                (self.worker/'content/late-copy.html').write_text('Late unrecognized file')
            return original_git(*args, **kwargs)
        self.store.git = concurrent_file
        self.store.checkpoint('publish only the accepted content')
        self.assertEqual(self.run_git(self.remote, 'show', 'main:' + html), 'Accepted content')
        files = self.run_git(self.remote, 'ls-tree', '-r', '--name-only', 'main').splitlines()
        self.assertIn(metadata, files)
        self.assertNotIn('content/late-copy.html', files)

    def test_isolated_accepted_directory_or_fifo_never_enters_the_checkpoint(self):
        record = self.worker/'state/records/afr/a.json'
        record.parent.mkdir(parents=True)
        relative = 'content/afr/articles/a.html'
        html = self.worker/relative
        html.parent.mkdir(parents=True)
        html.write_text('Accepted body')
        metadata = 'content/afr/articles/a.json'
        (self.worker/metadata).write_text('{}')
        value = {'published':{'html_path':relative, 'metadata_path':metadata,
                 'html_sha256':digest('Accepted body'), 'metadata_sha256':json_hash({})}}
        record.write_text(json.dumps(value))
        self.commit(self.worker, 'accepted publication')
        self.run_git(self.worker, 'push')
        html.unlink(); html.mkdir()
        (html/'unknown.html').write_text('Do not publish this child')
        value['published']['edit_issue'] = {'reason':'Nonregular working file'}
        record.write_text(json.dumps(value))
        self.store.checkpoint('retain accepted body while recording directory isolation')
        self.assertEqual(self.run_git(self.remote, 'show', 'main:' + relative), 'Accepted body')
        self.assertNotIn('unknown.html', self.run_git(self.remote, 'ls-tree', '-r', '--name-only', 'main'))
        (html/'unknown.html').unlink(); html.rmdir(); os.mkfifo(html)
        (self.worker/'state/progress.json').write_text('{"other_work":"continues"}')
        self.store.checkpoint('independent progress while FIFO stays isolated')
        self.assertEqual(self.run_git(self.remote, 'show', 'main:' + relative), 'Accepted body')
        self.assertIn('state/progress.json', self.run_git(self.remote, 'ls-tree', '-r', '--name-only', 'main'))

    def test_concurrent_queue_addition_is_preserved(self):
        (self.other/'state/queue').mkdir(parents=True)
        (self.other/'state/queue/request.json').write_text('{}')
        self.commit(self.other,'enqueue'); self.run_git(self.other,'push')
        (self.worker/'state').mkdir(); (self.worker/'state/source.json').write_text('{}')
        self.store.checkpoint('worker state')
        files = self.run_git(self.remote,'ls-tree','-r','--name-only','main').splitlines()
        self.assertIn('state/queue/request.json',files)
        self.assertIn('state/source.json',files)

    def test_concurrent_checkpoint_without_runner_git_identity(self):
        # Hosted checkout does not configure user.name/email. Rebasing must use
        # the same explicit bot identity as the original checkpoint commit.
        self.run_git(self.worker, 'config', '--unset', 'user.name')
        self.run_git(self.worker, 'config', '--unset', 'user.email')
        self.run_git(self.worker, 'config', 'user.useConfigOnly', 'true')
        self.test_concurrent_queue_addition_is_preserved()
        committer = self.run_git(self.remote, 'log', '-1', '--format=%cn <%ce>', 'main')
        self.assertEqual(committer, 'github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>')

    def test_same_file_conflict_is_never_silently_rebased(self):
        (self.other/'state').mkdir(); (self.other/'state/source.json').write_text('{"human":true}')
        self.commit(self.other,'human edit'); self.run_git(self.other,'push')
        (self.worker/'state').mkdir(); (self.worker/'state/source.json').write_text('{"bot":true}')
        with self.assertRaisesRegex(ContractError,'same managed files'):
            self.store.checkpoint('worker conflict')
        self.assertEqual(self.run_git(self.remote,'show','main:state/source.json'),'{"human":true}')

    def test_runtime_code_change_requires_a_fresh_worker(self):
        (self.other/'config').mkdir(); (self.other/'config/runtime.json').write_text('{}')
        self.commit(self.other,'new configuration'); self.run_git(self.other,'push')
        (self.worker/'state').mkdir(); (self.worker/'state/source.json').write_text('{}')
        with self.assertRaisesRegex(ContractError,'fresh checkout'):
            self.store.checkpoint('old worker state')

    def test_transient_unchanged_remote_retries_the_identical_checkpoint(self):
        self.stage_runtime_change()
        original_git = self.store.git
        heads, commands = [], []

        def transient(*args, **kwargs):
            commands.append(args)
            if args[0] == 'push':
                heads.append(self.run_git(self.worker, 'rev-parse', 'HEAD'))
                if len(heads) == 1:
                    return self.reject(args)
            return original_git(*args, **kwargs)

        self.store.git = transient
        self.store.checkpoint('runtime: retain prepared input before submission')
        self.assertEqual(len(heads), 2)
        self.assertEqual(heads[0], heads[1])
        self.assertEqual(self.run_git(self.remote, 'rev-parse', 'main'), heads[0])
        self.assertEqual(self.run_git(self.remote, 'rev-list', '--count', 'main'), '2')
        self.assertEqual(self.sleep.call_args_list, [call(10)])
        self.assertIn('HTTP 503 Service Unavailable', self.diagnostics.getvalue())
        self.assertIn('runtime: retain prepared input before submission', self.diagnostics.getvalue())
        self.assertIn(heads[0], self.diagnostics.getvalue())
        self.assert_non_force_pushes(commands)

    def test_lost_push_acknowledgement_is_confirmed_without_another_push(self):
        self.stage_runtime_change()
        original_git = self.store.git
        commands = []

        def lost_acknowledgement(*args, **kwargs):
            commands.append(args)
            result = original_git(*args, **kwargs)
            if args[0] == 'push':
                self.assertEqual(result.returncode, 0)
                return self.reject(args, 'fatal: the remote disconnected after receiving the pack')
            return result

        self.store.git = lost_acknowledgement
        self.store.checkpoint('runtime: retain provider identity')
        self.assertEqual(sum(args[0] == 'push' for args in commands), 1)
        self.assertEqual(self.run_git(self.worker, 'rev-parse', 'HEAD'),
                         self.run_git(self.remote, 'rev-parse', 'main'))
        self.sleep.assert_not_called()
        self.assert_non_force_pushes(commands)

    def test_failed_fetch_never_confirms_a_stale_tracking_ref(self):
        self.stage_runtime_change()
        original_git = self.store.git
        pushes = 0
        commands = []

        def disconnected(*args, **kwargs):
            nonlocal pushes
            commands.append(args)
            if args[0] == 'push':
                pushes += 1
                if pushes == 1:
                    # A cached tracking ref is not evidence of the server's
                    # actual state when the following fetch cannot complete.
                    head = self.run_git(self.worker, 'rev-parse', 'HEAD')
                    self.run_git(self.worker, 'update-ref', 'refs/remotes/origin/main', head)
                    return self.reject(args)
            if args[0] == 'fetch' and pushes == 1:
                return self.reject(args, 'fatal: Could not resolve host: fixture.invalid')
            if args == ('rev-parse', 'origin/main') and pushes == 1:
                self.fail('A failed fetch must not use the cached tracking ref')
            return original_git(*args, **kwargs)

        self.store.git = disconnected
        self.store.checkpoint('runtime: retain checkpoint through a transport outage')
        self.assertEqual(pushes, 2)
        self.assertEqual(self.run_git(self.worker, 'rev-parse', 'HEAD'),
                         self.run_git(self.remote, 'rev-parse', 'main'))
        self.assertIn('Could not resolve host', self.diagnostics.getvalue())
        self.assertEqual(self.sleep.call_args_list, [call(10)])
        self.assert_non_force_pushes(commands)

    def test_persistent_push_rejection_retains_commit_and_sanitized_actual_reason(self):
        remote_before = self.stage_runtime_change()
        original_git = self.store.git
        commands = []
        secrets = ('fixture-env-token', 'fixture-api-key', 'fixture-password', 'url-pass@word',
                   'query-token', 'query-api-key', 'query-signature', 'encoded-basic-secret',
                   'bearer-secret', 'standalone-basic-secret', 'github_pat_fixture_token')
        detail = ('remote: GH013: repository rule rejected this update\r\n'
                  'fatal: request to https://user:url-pass@word@fixture.invalid/repo?access_token=query-token'
                  '&api_key=query-api-key&X-Amz-Signature=query-signature failed\n'
                  'Authorization: Basic encoded-basic-secret\n'
                  'Proxy-Authorization: Bearer bearer-secret\n'
                  'debug Basic standalone-basic-secret\n'
                  'fixture-\x1b[31menv-token\x1b[0m fixture-api-key fixture-password github_pat_fixture_token\n'
                  '\x1b[31mServer diagnostic\x1b[0m\x00' + 'x' * 3000 +
                  '\nfatal: final server rejection detail')

        def rejected(*args, **kwargs):
            commands.append(args)
            if args[0] == 'push':
                return subprocess.CompletedProcess(args, 1, stdout='hook declined the update', stderr=detail)
            return original_git(*args, **kwargs)

        self.store.git = rejected
        with patch.dict(os.environ, {'GH_TOKEN': secrets[0], 'OPENAI_API_KEY': secrets[1],
                                     'FIXTURE_PASSWORD': secrets[2]}), \
                self.assertRaises(ContractError) as raised:
            self.store.checkpoint('runtime: checkpoint fixture-env-token')
        message = str(raised.exception)
        combined = message + self.diagnostics.getvalue()
        for secret in secrets:
            self.assertNotIn(secret, combined)
        self.assertIn('GH013: repository rule rejected this update', message)
        self.assertIn('fatal: final server rejection detail', message)
        self.assertIn('hook declined the update', message)
        self.assertNotIn('word@fixture.invalid', combined)
        self.assertIn('failed after 4 attempts', message)
        self.assertIn('runtime: checkpoint [REDACTED]', message)
        self.assertIn('[truncated]', message)
        self.assertNotIn('\n', message)
        self.assertNotRegex(message, r'[\x00-\x1f\x7f-\x9f]')
        self.assertLess(len(message), 2400)
        self.assertLess(max(map(len, self.diagnostics.getvalue().splitlines())), 2400)
        head = self.run_git(self.worker, 'rev-parse', 'HEAD')
        self.assertIn(head, message)
        self.assertEqual(self.run_git(self.remote, 'rev-parse', 'main'), remote_before)
        self.assertNotEqual(head, remote_before)
        self.assertEqual(self.run_git(self.worker, 'rev-list', '--count', 'HEAD'), '2')
        self.assertEqual(sum(args[0] == 'push' for args in commands), 4)
        self.assertEqual(self.sleep.call_args_list, [call(10), call(20), call(40)])
        self.assert_non_force_pushes(commands)

    def test_exhausted_fetch_failures_retain_both_transport_diagnostics(self):
        remote_before = self.stage_runtime_change()
        original_git = self.store.git
        commands = []

        def offline(*args, **kwargs):
            commands.append(args)
            if args[0] == 'push':
                return self.reject(args, 'remote: HTTP 502 Bad Gateway')
            if args[0] == 'fetch':
                return self.reject(args, 'fatal: unable to reach fixture.invalid')
            if args == ('rev-parse', 'origin/main'):
                self.fail('Unconfirmed remote refs must not guide recovery')
            return original_git(*args, **kwargs)

        self.store.git = offline
        with self.assertRaises(ContractError) as raised:
            self.store.checkpoint('runtime: preserve failed checkpoint')
        message = str(raised.exception)
        self.assertIn('HTTP 502 Bad Gateway', message)
        self.assertIn('unable to reach fixture.invalid', message)
        self.assertIn('git fetch exited 1', message)
        self.assertEqual(sum(args[0] == 'push' for args in commands), 4)
        self.assertEqual(sum(args[0] == 'fetch' for args in commands), 4)
        self.assertEqual(self.run_git(self.remote, 'rev-parse', 'main'), remote_before)
        self.assertNotEqual(self.run_git(self.worker, 'rev-parse', 'HEAD'), remote_before)
        self.assert_non_force_pushes(commands)

    def test_disjoint_enqueue_arriving_between_retries_is_preserved(self):
        self.stage_runtime_change()
        original_git = self.store.git
        commands = []

        def transient(*args, **kwargs):
            commands.append(args)
            if args[0] == 'push' and sum(item[0] == 'push' for item in commands) == 1:
                return self.reject(args)
            return original_git(*args, **kwargs)

        def enqueue_during_retry(delay):
            if self.sleep.call_count == 1:
                (self.other/'state/queue').mkdir(parents=True)
                (self.other/'state/queue/new-request.json').write_text('{}')
                self.commit(self.other, 'enqueue while checkpoint is waiting')
                self.run_git(self.other, 'push')

        self.store.git = transient
        self.sleep.side_effect = enqueue_during_retry
        self.store.checkpoint('runtime: preserve disjoint enqueue')
        self.assertEqual(sum(args[0] == 'push' for args in commands), 3)
        self.assertEqual(self.run_git(self.remote, 'show', 'main:state/queue/new-request.json'), '{}')
        self.assertEqual(self.run_git(self.remote, 'show', 'main:state/source.json'), '{"worker":true}')
        self.assert_non_force_pushes(commands)

    def assert_concurrent_change_stops_retry(self, relative, reason):
        self.stage_runtime_change()
        original_git = self.store.git
        commands = []

        def transient(*args, **kwargs):
            commands.append(args)
            if args[0] == 'push' and sum(item[0] == 'push' for item in commands) == 1:
                return self.reject(args)
            return original_git(*args, **kwargs)

        def edit_during_retry(delay):
            path = self.other/relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"human":true}')
            self.commit(self.other, 'concurrent owner change')
            self.run_git(self.other, 'push')

        self.store.git = transient
        self.sleep.side_effect = edit_during_retry
        with self.assertRaisesRegex(ContractError, reason):
            self.store.checkpoint('runtime: old worker must stop')
        self.assertEqual(sum(args[0] == 'push' for args in commands), 2)
        self.assertEqual(self.run_git(self.remote, 'show', 'main:' + relative), '{"human":true}')
        self.assert_non_force_pushes(commands)

    def test_same_file_change_between_retries_still_stops_publication(self):
        self.assert_concurrent_change_stops_retry('state/source.json', 'same managed files')

    def test_runtime_change_between_retries_still_requires_fresh_worker(self):
        self.assert_concurrent_change_stops_retry('config/runtime.json', 'fresh checkout')

    def test_divergent_remote_history_is_not_overwritten(self):
        self.stage_runtime_change()
        divergent = self.run_git(self.remote, '-c', 'user.name=fixture', '-c',
            'user.email=fixture@example.test', 'commit-tree', 'main^{tree}', '-m',
            'independent owner history')
        self.run_git(self.remote, 'update-ref', 'refs/heads/main', divergent)
        original_git = self.store.git
        commands = []

        def tracked(*args, **kwargs):
            commands.append(args)
            return original_git(*args, **kwargs)

        self.store.git = tracked
        with self.assertRaisesRegex(ContractError, 'history diverged'):
            self.store.checkpoint('runtime: retain checkpoint on divergent main')
        self.assertEqual(self.run_git(self.remote, 'rev-parse', 'main'), divergent)
        self.assertEqual(sum(args[0] == 'push' for args in commands), 1)
        self.assertEqual((self.worker/'state/source.json').read_text(), '{"worker":true}')
        self.sleep.assert_not_called()
        self.assert_non_force_pushes(commands)

    def test_no_new_diff_does_not_publish_existing_local_history(self):
        remote_before = self.stage_runtime_change()
        self.commit(self.worker, 'unpublished history requires separate review')
        original_git = self.store.git

        def refuse_push(*args, **kwargs):
            if args[0] == 'push':
                self.fail('An empty checkpoint must not publish arbitrary existing local history')
            return original_git(*args, **kwargs)

        self.store.git = refuse_push
        self.store.checkpoint('runtime: no new state to checkpoint')
        self.assertEqual(self.run_git(self.remote, 'rev-parse', 'main'), remote_before)
        self.assertNotEqual(self.run_git(self.worker, 'rev-parse', 'HEAD'), remote_before)

    def test_runtime_change_after_lost_ack_requires_fresh_worker_before_fast_forward(self):
        self.stage_runtime_change()
        original_git = self.store.git
        commands, checkpoint_heads = [], []

        def lost_ack_with_new_configuration(*args, **kwargs):
            commands.append(args)
            result = original_git(*args, **kwargs)
            if args[0] == 'push':
                self.assertEqual(result.returncode, 0)
                checkpoint_heads.append(self.run_git(self.worker, 'rev-parse', 'HEAD'))
                self.run_git(self.other, 'pull', '--ff-only')
                (self.other/'config').mkdir()
                (self.other/'config/runtime.json').write_text('{"owner_changed_runtime":true}')
                self.commit(self.other, 'change runtime after checkpoint reached origin')
                self.run_git(self.other, 'push')
                return self.reject(args, 'fatal: lost acknowledgement after push')
            return result

        self.store.git = lost_ack_with_new_configuration
        with self.assertRaisesRegex(ContractError, 'fresh checkout'):
            self.store.checkpoint('runtime: checkpoint before owner configuration update')
        self.assertEqual(sum(args[0] == 'push' for args in commands), 1)
        self.assertEqual(self.run_git(self.worker, 'rev-parse', 'HEAD'), checkpoint_heads[0])
        self.assertFalse((self.worker/'config/runtime.json').exists())
        self.assertEqual(self.run_git(self.remote, 'show', 'main:config/runtime.json'),
                         '{"owner_changed_runtime":true}')
        self.assertEqual(self.run_git(self.remote, 'show', 'main:state/source.json'), '{"worker":true}')
        self.assert_non_force_pushes(commands)

    def test_lost_ack_followed_by_disjoint_enqueue_fast_forwards_without_repush(self):
        self.stage_runtime_change()
        original_git = self.store.git
        commands = []

        def lost_ack_with_enqueue(*args, **kwargs):
            commands.append(args)
            result = original_git(*args, **kwargs)
            if args[0] == 'push':
                self.assertEqual(result.returncode, 0)
                self.run_git(self.other, 'pull', '--ff-only')
                (self.other/'state/queue').mkdir()
                (self.other/'state/queue/new-request.json').write_text('{}')
                self.commit(self.other, 'enqueue after checkpoint reached origin')
                self.run_git(self.other, 'push')
                return self.reject(args, 'fatal: lost acknowledgement after push')
            return result

        self.store.git = lost_ack_with_enqueue
        self.store.checkpoint('runtime: checkpoint before disjoint enqueue')
        self.assertEqual(sum(args[0] == 'push' for args in commands), 1)
        self.assertEqual(self.run_git(self.worker, 'rev-parse', 'HEAD'),
                         self.run_git(self.remote, 'rev-parse', 'main'))
        self.assertEqual((self.worker/'state/queue/new-request.json').read_text(), '{}')
        self.assert_non_force_pushes(commands)

    def test_non_main_checkpoint_is_refused(self):
        self.run_git(self.worker,'switch','-c','feature')
        (self.worker/'state').mkdir(); (self.worker/'state/source.json').write_text('{}')
        with self.assertRaises(ContractError): self.store.checkpoint('must not publish')

    def test_human_review_attribution_comes_from_git_history(self):
        value = self.store.human_edit_evidence('README.md')
        self.assertEqual(value['author'],'Fixture reviewer')
        self.assertEqual(len(value['commit']),40)


if __name__ == '__main__': unittest.main()
