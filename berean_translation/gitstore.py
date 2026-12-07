"""Durable checkpoints with conservative, non-force Git publication.

A worker owns the state paths. Enqueuers add unique immutable queue files and may
advance main concurrently; only disjoint remote edits can be rebased automatically.
"""
from __future__ import annotations
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from .common import ContractError, loads, digest, json_hash, read_regular_bytes

MANAGED = ('state', 'content', 'index.json', 'STATUS.md', 'RECOVERY.json')
BOT_IDENTITY = ('-c', 'user.name=github-actions[bot]', '-c',
                'user.email=41898282+github-actions[bot]@users.noreply.github.com')
PUSH_ATTEMPTS = 4
# Leave recovery time after a rejected push instead of adding another burst.
# The final retry crosses a minute while remaining within the runner headroom.
PUSH_RETRY_DELAYS = (10, 20, 40)


def _diagnostic_text(value: str, limit: int = 1800) -> str:
    """Keep actionable Git errors on one line without exposing credentials."""
    text = str(value or '')
    # Remove formatting before matching credentials, including values split by
    # color escapes. Redacting first would reveal the reassembled value below.
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text)
    credentials = {value for name, value in os.environ.items() if value and
                   re.search(r'TOKEN|PASSWORD|PASSWD|SECRET|CREDENTIAL|API_?KEY|AUTHORIZATION', name, re.I)}
    for credential in sorted(credentials, key=len, reverse=True):
        text = text.replace(credential, '[REDACTED]')
    text = re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^\s/?#]+@', r'\1[REDACTED]@', text)
    text = re.sub(r'(?im)\b((?:proxy-)?authorization)\s*[:=]\s*[^\r\n]*', r'\1: [REDACTED]', text)
    text = re.sub(r'(?i)\b(?:basic|bearer)\s+[^\s,\'"\]]+', '[REDACTED]', text)
    text = re.sub(r'(?i)([?&](?:[^=\s&#]*(?:token|auth|password|passwd|secret|credential|signature)'
                  r'[^=\s&#]*|api[_-]?key|key)=)[^&#\s\'"\]]+', r'\1[REDACTED]', text)
    text = re.sub(r'\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b', '[REDACTED]', text)
    text = re.sub(r'[\x00-\x1f\x7f-\x9f]', ' ', text)
    text = ' '.join(text.split())
    if len(text) <= limit:
        return text
    # Git's final fatal/rejection line often follows lengthy progress output.
    marker = ' [truncated] '
    kept = (limit - len(marker)) // 2
    return text[:kept] + marker + text[-kept:]


def _git_diagnostic(operation: str, result: subprocess.CompletedProcess) -> str:
    output = '\n'.join(value for value in (result.stderr, result.stdout) if value)
    detail = _diagnostic_text(output) or 'Git returned no diagnostic output'
    return f'git {operation} exited {result.returncode}: {detail}'


def _checkpoint_failure(message: str, head: str, reason: str, *diagnostics) -> ContractError:
    context = f'Checkpoint "{_diagnostic_text(message, 240)}" at local commit {_diagnostic_text(head, 64)}'
    detail = '; '.join(_git_diagnostic(operation, result) for operation, result in diagnostics)
    return ContractError(f'{reason} {context}. {detail}')


def _runtime_changed(paths) -> bool:
    return any(path.startswith(('berean_translation/', 'config/', 'prompts/', '.github/'))
               or path in ('requirements.txt', 'pyproject.toml') for path in paths)


class NoHumanEditEvidence(ContractError):
    """An explicit uncommitted, absent-history or bot-attributed path outcome."""


class GitStore:
    def __init__(self, root: Path, publish: bool = False):
        self.root, self.publish = root, publish

    def git(self, *args: str, check: bool = True, input: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(['git','-C',str(self.root),*args], check=check, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, input=input)

    def checkpoint(self, message: str) -> None:
        if not self.publish:
            return
        branch = self.git('branch','--show-current').stdout.strip()
        if branch != 'main':
            raise ContractError('Production checkpoints may write only the checked-out main branch')
        from .state import State
        state = State(self.root)
        publications = {pub[field]: (pub, field) for record in state.records()
                        if (pub := record.get('published'))
                        for field in ('html_path', 'metadata_path')}
        accepted = set(publications)
        paths = [p for p in MANAGED if p != 'content' and
                 ((self.root/p).exists() or self.git('ls-files','--',p).stdout.strip())]
        staged = set(self.git('diff', '--cached', '--name-only', '-z').stdout.split('\0')) - {''}
        def allowed(path):
            return path in accepted or any(path == p or path.startswith(p + '/')
                                           for p in MANAGED if p != 'content')
        if any(not allowed(path) for path in staged):
            raise ContractError('An isolated or unmanaged file is already staged; retain staging for owner attention')
        if paths:
            self.git('add', '-A', '--pathspec-from-file=-', '--pathspec-file-nul',
                     input=''.join(':(literal)' + path + '\0' for path in paths))
        # A pathspec may recurse if a file becomes a directory. Stage exact,
        # hash-verified regular-file blobs instead, only for changed accepted
        # content. Unknown files cannot widen this allowlist during a checkpoint.
        dirty = set(self.git('ls-files', '--modified', '--deleted', '-z', '--', 'content').stdout.split('\0')) - {''}
        dirty |= staged & accepted
        dirty |= set(self.git('ls-files', '--others', '--exclude-standard', '-z', '--', 'content').stdout.split('\0')) - {''}
        tracked = set(self.git('ls-files', '-z', '--', 'content').stdout.split('\0')) - {''}
        updates = []
        for path in sorted(accepted):
            publication, field = publications[path]
            if path not in dirty:
                if path not in tracked and not os.path.lexists(self.root/path) and not publication.get('edit_issue'):
                    raise ContractError('Accepted publication vanished before its checkpoint')
                continue
            if publication.get('edit_issue'):
                if path in staged:
                    raise ContractError('An isolated accepted working file is already staged; preserve staging for owner attention')
                continue  # Retain the committed accepted blob; never add a technical replacement.
            data = read_regular_bytes(state.path(path))
            actual = digest(data) if field == 'html_path' else json_hash(loads(data))
            expected = publication['html_sha256' if field == 'html_path' else 'metadata_sha256']
            if actual != expected:
                raise ContractError('Accepted publication changed during its checkpoint')
            sha = self.git('hash-object', '-w', '--stdin', input=data.decode('utf-8')).stdout.strip()
            updates.append('100644 ' + sha + '\t' + path + '\0')
        if updates:
            self.git('update-index', '-z', '--index-info', input=''.join(updates))
        if not self.git('diff','--cached','--name-only').stdout.strip():
            return
        self.git(*BOT_IDENTITY, 'commit', '-m', message)
        own = set(self.git('diff-tree','--no-commit-id','--name-only','-r','HEAD').stdout.splitlines())
        parent = self.git('rev-parse','HEAD^').stdout.strip()
        for attempt in range(PUSH_ATTEMPTS):
            head = self.git('rev-parse','HEAD').stdout.strip()
            pushed = self.git('push','origin','HEAD:refs/heads/main', check=False)
            if pushed.returncode == 0:
                return
            print(str(_checkpoint_failure(message, head,
                f'Checkpoint push attempt {attempt + 1}/{PUSH_ATTEMPTS} failed.',
                ('push', pushed))), file=sys.stderr, flush=True)
            fetched = self.git('fetch','origin','main', check=False)
            diagnostics = [('push', pushed)]
            if fetched.returncode:
                # origin/main is stale after a failed fetch. Retrying the same
                # non-force push is safe; an unseen advance can only reject it.
                diagnostics.append(('fetch', fetched))
                reason = 'Could not refresh remote main after the failed checkpoint push.'
                print(_git_diagnostic('fetch', fetched), file=sys.stderr, flush=True)
            else:
                remote = self.git('rev-parse','origin/main').stdout.strip()
                if remote == head:
                    return  # The push succeeded but its acknowledgement was lost.
                if self.git('merge-base','--is-ancestor',head,remote,check=False).returncode == 0:
                    theirs = set(self.git('diff','--name-only',head,remote).stdout.splitlines())
                    if _runtime_changed(theirs):
                        raise _checkpoint_failure(message, head,
                            'Runtime code/configuration changed concurrently; resume on a fresh checkout.',
                            *diagnostics)
                    self.git('merge','--ff-only','origin/main')
                    return
                if remote == parent:
                    # A server rejection or interrupted transport can leave the
                    # remote unchanged. Retry this exact commit, without another
                    # checkpoint or any provider side effect.
                    reason = 'Remote main is unchanged after the failed checkpoint push.'
                else:
                    if self.git('merge-base','--is-ancestor',parent,remote,check=False).returncode:
                        raise _checkpoint_failure(message, head,
                            'Remote main history diverged; refusing to overwrite it.', *diagnostics)
                    theirs = set(self.git('diff','--name-only',parent,remote).stdout.splitlines())
                    if own & theirs:
                        raise _checkpoint_failure(message, head,
                            'Concurrent edits touched the same managed files; refusing automatic overwrite.',
                            *diagnostics)
                    if _runtime_changed(theirs):
                        raise _checkpoint_failure(message, head,
                            'Runtime code/configuration changed concurrently; resume on a fresh checkout.',
                            *diagnostics)
                    result = self.git(*BOT_IDENTITY, 'rebase', '--onto', remote, parent, check=False)
                    if result.returncode:
                        self.git('rebase','--abort',check=False)
                        raise _checkpoint_failure(message, head,
                            'Checkpoint rebase conflict; no force push was attempted.',
                            *diagnostics, ('rebase', result))
                    parent = remote
                    reason = 'Remote main advanced; the disjoint checkpoint was rebased safely.'
            if attempt + 1 == PUSH_ATTEMPTS:
                head = self.git('rev-parse','HEAD').stdout.strip()
                raise _checkpoint_failure(message, head,
                    f'{reason} Checkpoint publication failed after {PUSH_ATTEMPTS} attempts; '
                    'local state is retained and no further provider side effect may proceed.', *diagnostics)
            delay = PUSH_RETRY_DELAYS[attempt]
            print(f'Retrying the non-force checkpoint push in {delay}s.', file=sys.stderr, flush=True)
            time.sleep(delay)

    def require_published_checkpoint(self) -> None:
        """Read-only confirmation for terminal abort retries with no new diff.

        A failed push can leave an already-created local commit. Ordinary
        checkpoint() has no staged change to retry in that case; never report a
        terminal abort as durable unless origin contains that exact commit.
        """
        if not self.publish:
            return
        self.git('fetch', 'origin', 'main')
        head = self.git('rev-parse', 'HEAD').stdout.strip()
        remote = self.git('rev-parse', 'origin/main').stdout.strip()
        if self.git('merge-base', '--is-ancestor', head, remote, check=False).returncode:
            raise ContractError('Terminal abort checkpoint is still local, not published on origin/main. '
                                'Run cancel for the same campaign from a fresh main checkout; '
                                'retain the failed checkout for audit. No allocation was released.')

    def human_edit_evidence(self, relative: str, *, all_history: bool = False) -> dict:
        status = self.git('status', '--porcelain', '--untracked-files=all', '--', relative).stdout
        if status.strip():
            # A first-publication intent may prove our own untracked bytes. It
            # never proves authority over a tracked dirty/staged/deleted path.
            if any(not line.startswith('?? ') for line in status.splitlines()):
                raise ContractError('Human review edits must be committed before synchronization')
            if not all_history:
                raise NoHumanEditEvidence('Human review edits must be committed before synchronization')
        args = ('log',) + (() if all_history else ('-1',))
        result = self.git(*args, '--format=%H%n%an%n%ae%n%cI', '--', relative).stdout.splitlines()
        if not result:
            raise NoHumanEditEvidence('No committed path history establishes human ownership')
        if len(result) % 4:
            raise ContractError('Git human attribution history is incomplete')
        for offset in range(0, len(result), 4):
            item = result[offset:offset + 4]
            if '[bot]' not in (item[1] + item[2]).lower():
                return dict(zip(('commit','author','email','time'), item))
        raise NoHumanEditEvidence('Removing the notice must be committed by a human repository collaborator')

    def publication_at_commit(self, publication: dict, commit: str) -> dict:
        if not re.fullmatch(r'[0-9a-f]{40}', commit):
            raise ContractError('Invalid human publication commit')
        try:
            return {'html':self.git('show', f'{commit}:{publication["html_path"]}').stdout,
                    'metadata':loads(self.git('show', f'{commit}:{publication["metadata_path"]}').stdout)}
        except subprocess.CalledProcessError as exc:
            raise ContractError('Recorded human publication is unavailable in Git history') from exc

    def matching_publication(self, publication: dict, history=()) -> dict:
        result = {}
        for field, key, expected in (('html_path','html',publication['html_sha256']),
                                      ('metadata_path','metadata',publication['metadata_sha256'])):
            commits = self.git('log', '--format=%H', '--', publication[field]).stdout.splitlines()
            for commit in commits:
                value = self.git('show', f'{commit}:{publication[field]}', check=False)
                if value.returncode:
                    continue
                try:
                    payload = value.stdout if key == 'html' else loads(value.stdout)
                    actual = digest(payload) if key == 'html' else json_hash(payload)
                except ContractError:
                    continue
                if actual == expected:
                    result[key] = payload
                    break
            if key not in result:
                raise ContractError('Hash-verified accepted publication is unavailable in Git history')
        return result
