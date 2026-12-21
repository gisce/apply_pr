# -*- coding: utf-8 -*-
from __future__ import absolute_import, unicode_literals

import errno
import hashlib
import logging
import os
import re
import select
import signal
import subprocess
import threading
import time
from collections import defaultdict, namedtuple
from difflib import SequenceMatcher
from itertools import islice

import six
from fabric import colors
from giscemultitools.githubutils.objects import GHAPIRequester, GitHubAPIError
from requests.exceptions import HTTPError, RequestException, Timeout
from tqdm import tqdm

from apply_pr.console import as_text, console_message
from apply_pr.patch_utils import git_path, mail_patch_sha, parse_file_patches


logger = logging.getLogger(__name__)

MAX_PATCH_BYTES = 2 * 1024 * 1024
MAX_DIAGNOSTIC_BYTES = 64 * 1024
MAX_AM_PATHS = 128
MAX_AM_PATH_BYTES = 16 * 1024
MAX_FILE_BYTES = 256 * 1024
MAX_FILE_LINES = 4000
MAX_FILES = 5
MAX_HUNKS = 15
MAX_HISTORY = 6
MAX_CANDIDATES = 8
MAX_SNAPSHOTS = 3
MAX_REQUESTS = 36
MAX_SECONDS = 35
CAPTURE_SECONDS = 10
_clock = getattr(time, 'monotonic', time.time)
_SHA = re.compile(r'^[0-9a-f]{40}$')
_PATCH_FAILED = re.compile(r'^error: patch failed: (.+):(\d+)\s*$', re.MULTILINE)
_PATH_FAILED = re.compile(
    r'^(?:error: (.+): (?:patch does not apply|does not exist in index|'
    r'No such file or directory|already exists in (?:working directory|index))'
    r'|CONFLICT \((?:content|modify/delete|rename/delete|add/add)\): (.+))\s*$',
    re.MULTILINE,
)
_API_ERRORS = (GitHubAPIError, RequestException, LookupError)
Evidence = namedtuple('Evidence', 'sha path hunk lines kind confidence')
Candidate = namedtuple('Candidate', 'number title url state shas hunks evidence confidence reason')
Snapshot = namedtuple('Snapshot', 'head sha refs files')
DiffRefs = namedtuple('DiffRefs', 'base head merge')
ConflictFile = namedtuple('ConflictFile', 'patch hunks target renamed')
Mismatch = namedtuple('Mismatch', 'kind start end target_start target_end')


class BudgetExhausted(Exception):
    pass


class UnreliableAnalysis(Exception):
    pass


class CaptureDeadline(object):
    """Share one execution deadline across all probes for a deployment."""

    def __init__(self):
        self.deadline = None

    @staticmethod
    def clock():
        # POSIX times() gives elapsed time on Python 2, where monotonic is absent.
        if hasattr(time, 'monotonic'):
            return time.monotonic()
        if os.name == 'posix':
            return os.times()[4]
        raise UnreliableAnalysis('diagnostic timeout support is unavailable')

    def remaining(self):
        now = self.clock()
        if self.deadline is None:
            self.deadline = now + CAPTURE_SECONDS
        seconds = self.deadline - now
        if seconds <= 0:
            raise UnreliableAnalysis('diagnostic capture timed out')
        return seconds


def _is_sha(value):
    return isinstance(value, six.string_types) and _SHA.match(value)


def _path_match(path):
    if path.startswith('"'):
        return git_path(path.encode('utf-8'))
    return path


def failed_hunks(output):
    """Git reports old hunk offsets, never destination line numbers."""
    offsets = defaultdict(set)
    for path, number in _PATCH_FAILED.findall(output):
        offsets[_path_match(path)].add(int(number))
    for path, merge in _PATH_FAILED.findall(output):
        if merge:
            # Three-way am messages include the path in phrases like
            # 'Merge conflict in <path>' or '<path> deleted in HEAD ...'.
            if merge.startswith('Merge conflict in '):
                path = merge[len('Merge conflict in '):]
            else:
                path = re.split(r' (?:deleted in|renamed to) ', merge, 1)[0]
        if not path.startswith(('cannot ', 'could not ', 'unable to ')):
            offsets[_path_match(path)]
    return offsets


def _blob_matches(blob_id, data):
    return (blob_id and data is not None and
            hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest().encode('ascii')
            .startswith(blob_id))


def _lines(data):
    """Split only on Git's LF separator and preserve every byte."""
    if len(data) > MAX_FILE_BYTES or data.count(b'\n') > MAX_FILE_LINES:
        raise UnreliableAnalysis('file size limit reached')
    if b'\0' in data:
        raise UnreliableAnalysis('binary file')
    lines = data.split(b'\n')
    return [line + b'\n' for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def _occurrences(haystack, needle):
    if not needle:
        return []
    size = len(needle)
    return [index for index, line in enumerate(haystack)
            if line == needle[0] and haystack[index:index + size] == needle]


def _safe_components(path):
    return (path and not path.startswith('/') and '\0' not in path and
            all(part.lower() not in ('', '.', '..', '.git') for part in path.split('/')))


def _am_paths(data):
    """Bound the entire argument list before checking any path over SSH."""
    paths = set()
    size = 0
    for patch in parse_file_patches(data):
        if patch.old_path is None and patch.new_path is None:
            raise UnreliableAnalysis('could not identify all patch paths')
        for path in (patch.old_path, patch.new_path):
            if path is None or path in paths:
                continue
            if not _safe_components(path):
                raise UnreliableAnalysis('unsafe checkout path')
            paths.add(path)
            size += len(path.encode('utf-8')) + 1
            if len(paths) > MAX_AM_PATHS or size > MAX_AM_PATH_BYTES:
                raise UnreliableAnalysis('patch path limit reached')
    if not paths:
        raise UnreliableAnalysis('could not identify the patch paths')
    return sorted(paths)


class Checkout(object):
    """Read-only Git and file operations using a local or SSH command runner."""

    _git = ['env', 'LC_ALL=C', 'GIT_OPTIONAL_LOCKS=0', 'GIT_NO_LAZY_FETCH=1', 'git']

    def __init__(self, execute):
        self._execute = execute
        self.deadline = CaptureDeadline()

    def execute(self, args, limit=MAX_DIAGNOSTIC_BYTES):
        return self._execute(args, limit, self.deadline.remaining)

    def git(self, *args):
        return self.execute(self._git + list(args))

    def head(self):
        code, output = self.git('rev-parse', '--verify', 'HEAD')
        value = as_text(output).strip()
        if code or not _is_sha(value):
            raise UnreliableAnalysis('could not capture the target HEAD')
        return value

    def read(self, path, limit, worktree=False, prefix=None):
        """Check size on the host, optionally returning only the first bytes."""
        if not path:
            return None
        if worktree and not _safe_components(path):
            raise UnreliableAnalysis('unsafe checkout path')
        # Check parents as well as the file, so a symlink cannot take a
        # diagnostic read outside the checkout.
        count = limit + 1 if prefix is None else min(prefix, limit)
        code, data = self.execute([
            'sh', '-c',
            'p=$1; if [ "$3" = worktree ]; then '
            'while [ "$p" != "${p%/*}" ]; do '
            '[ ! -L "$p" ] || exit 4; p=${p%/*}; done; fi; '
            '[ ! -L "$1" ] || exit 4; '
            'if [ ! -f "$1" ]; then [ ! -e "$1" ] && exit 3; exit 4; fi; '
            # Reject oversized files on the checkout. Keep head as a second
            # bound in case a file grows between the size check and the read.
            'size=$(wc -c < "$1") || exit 4; [ "$size" -le "$2" ] || exit 5; '
            'head -c "$4" -- "$1"',
            'sastre-read', path, str(limit), 'worktree' if worktree else '', str(count),
        ], limit=count)
        if code == 3:
            return None
        if code == 5 or len(data) > limit:
            raise UnreliableAnalysis('file size limit reached')
        if code:
            raise UnreliableAnalysis('could not read a regular target file')
        return data

    def am_patch(self):
        """Read the current mail header and the actual mailinfo-decoded diff."""
        code, directory = self.git('rev-parse', '--git-path', 'rebase-apply')
        if code:
            raise UnreliableAnalysis('the git am state is unavailable')
        directory = directory.rstrip(b'\n').decode('utf-8')
        number = self.read(os.path.join(directory, 'next'), 32)
        sha = None
        mail_path = None
        if number:
            mail_path = os.path.join(directory, '{:04d}'.format(int(number)))
            # Only "From <40-hex SHA> " is needed from the numbered mail.
            header = self.read(mail_path, MAX_PATCH_BYTES, prefix=46)
            sha = mail_patch_sha(header) if header else None
        if not sha:
            original = self.read(os.path.join(directory, 'original-commit'), 80)
            sha = as_text(original).strip() if original else None
        path = os.path.join(directory, 'patch')
        data = self.read(path, MAX_PATCH_BYTES)
        if data is None and mail_path:
            path = mail_path
            data = self.read(path, MAX_PATCH_BYTES)
        return sha, path, data

    def blob(self, ref, path):
        if not _safe_components(path):
            raise UnreliableAnalysis('unsafe checkout path')
        spec = '{}:{}'.format(ref, path)
        code, entry = self.git('--literal-pathspecs', 'ls-tree', '-z', ref, '--', path)
        if code:
            raise UnreliableAnalysis('could not read the target tree')
        if not entry:
            return None
        if not entry.startswith((b'100644 blob ', b'100755 blob ')):
            raise UnreliableAnalysis('target path is not a regular file')
        code, size = self.git('cat-file', '-s', spec)
        if code or int(size) > MAX_FILE_BYTES:
            raise UnreliableAnalysis('could not read the target blob within the size limit')
        code, data = self.execute(self._git + ['cat-file', 'blob', spec], limit=MAX_FILE_BYTES)
        if code:
            raise UnreliableAnalysis('could not read the target blob')
        return data

    def _worktree_files(self, paths):
        """Check exact names, including ignored files, without listing directories."""
        # Walk from the root so even a symlink in a parent is never followed.
        # Return one byte per path and reject anything other than a regular
        # file or a missing entry before passing pathspecs to Git.
        code, flags = self.execute([
            'sh', '-c',
            'for path do '
            'parent=.; rest=$path; '
            'while [ "$rest" != "${rest#*/}" ]; do '
            'parent=$parent/${rest%%/*}; rest=${rest#*/}; '
            '[ ! -L "$parent" ] || exit 4; '
            '[ -e "$parent" ] || break; '
            '[ -d "$parent" ] && [ -x "$parent" ] || exit 4; done; '
            '[ ! -L "$path" ] || exit 4; '
            'if [ -f "$path" ]; then printf 1; '
            'elif [ -e "$path" ]; then exit 4; '
            # A failed -e test can also mean EACCES, ENAMETOOLONG, etc.
            # Only accept a confirmed missing entry. -d never lists children.
            'else error=$(LC_ALL=C ls -d -- "$path" 2>&1) && exit 4; '
            'case "$error" in *": No such file or directory") printf 0;; '
            '*) exit 4;; esac; fi; done',
            'sastre-paths',
        ] + paths, limit=len(paths))
        if code or len(flags) != len(paths) or flags.strip(b'01'):
            raise UnreliableAnalysis('could not verify all patch paths in the worktree')
        return {path for path, flag in zip(paths, flags.decode('ascii')) if flag == '1'}

    def am_unmerged_paths(self, data):
        """Check only the patch paths, leaving unmerged entries for HEAD analysis."""
        paths = _am_paths(data)
        present = self._worktree_files(paths)
        code, entries = self.git('--literal-pathspecs', 'ls-files', '-v', '-z', '--', *paths)
        if code or (entries and not entries.endswith(b'\0')):
            raise UnreliableAnalysis('could not check the git am index')
        tracked, unmerged = set(), set()
        for entry in entries.split(b'\0')[:-1]:
            # -v marks unmerged stages M, normal entries H, skip-worktree S
            # and assume-unchanged entries with lower-case letters.
            tag, _, raw = entry.partition(b' ')
            path = raw.decode('utf-8')
            if path not in paths or tag not in (b'H', b'M'):
                raise UnreliableAnalysis('could not verify all patch paths in the index')
            (tracked if tag == b'H' else unmerged).add(path)
        mismatch = 'the worktree does not match the index for a patched path'
        if present - unmerged != tracked:
            raise UnreliableAnalysis(mismatch)
        if tracked:
            # Unlike apply --index --check, this cannot restore missing files.
            code, output = self.git('--literal-pathspecs', 'diff', '--quiet', '--no-ext-diff',
                                    '--', *sorted(tracked))
            if code == 1:
                raise UnreliableAnalysis(mismatch)
            if code or output:
                raise UnreliableAnalysis('could not compare the worktree with the index')
        return unmerged

    def check(self, path, cached=False):
        args = ['apply', '--check', '--verbose', '--reject']
        if cached:
            args.append('--cached')
        return self.git(*(args + ['--', path]))

    def reverse_check(self, path, cached=False):
        args = ['apply', '--reverse', '--check']
        if cached:
            args.append('--cached')
        code, _ = self.execute(
            ['sh', '-c', 'exec "$@" >/dev/null 2>&1', 'sastre-reverse'] +
            self._git + args + ['--', path]
        )
        return code == 0

    def has_blob_at_other_path(self, head, patch):
        if not patch.old_blob or not re.match(br'^[0-9a-f]{7,40}$', patch.old_blob):
            return False
        code, entry = self.git('--literal-pathspecs', 'ls-tree', '-z', head, '--', patch.old_path)
        if code or entry:
            return False
        # Only return a boolean over SSH. ls-tree's object IDs have fixed
        # columns regardless of whitespace or quoting in the paths.
        code, data = self.execute([
            'sh', '-c', 'GIT_NO_LAZY_FETCH=1 git ls-tree -r "$1" | '
            'awk -v blob="$2" \'$1 ~ /^100/ && index($3, blob) == 1 {print "yes"; exit}\'',
            'sastre-tree', head, patch.old_blob.decode('ascii'),
        ])
        return not code and data.strip() == b'yes'


def local_checkout(path):
    def execute(args, limit, remaining):
        if not hasattr(os, 'setsid') or not hasattr(os, 'killpg'):
            raise UnreliableAnalysis('diagnostic timeout support is unavailable')
        session = {'preexec_fn': os.setsid} if six.PY2 else {'start_new_session': True}
        remaining()
        # Change directory inside the child session so even a stalled checkout
        # filesystem can be abandoned without waiting for Popen's startup.
        process = subprocess.Popen(
            ['/bin/sh', '-c', 'CDPATH= cd -- "$1" && shift && exec "$@" </dev/null',
             'sastre-capture', path] + args,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **session
        )
        chunks = []
        unread = limit + 1
        fd = process.stdout.fileno()
        try:
            while unread:
                try:
                    ready, _, _ = select.select([fd], [], [], remaining())
                    if not ready:
                        raise UnreliableAnalysis('diagnostic capture timed out')
                    chunk = os.read(fd, min(unread, 65536))
                except (select.error, OSError) as error:
                    if error.args[0] != errno.EINTR:
                        raise
                    continue
                if not chunk:
                    break
                chunks.append(chunk)
                unread -= len(chunk)
            if not unread:
                raise UnreliableAnalysis('diagnostic output limit reached')
            while process.poll() is None:
                time.sleep(min(0.001, remaining()))
            remaining()
            return process.returncode, b''.join(chunks)
        finally:
            if process.returncode is None:
                # The child may have left descendants holding its output open.
                # Never block on waitpid after killing the process group.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError as error:
                    if error.errno != errno.ESRCH:
                        logger.debug('Could not terminate diagnostic process group', exc_info=True)
                if process.poll() is None:
                    reaper = threading.Thread(target=process.wait)
                    reaper.daemon = True
                    reaper.start()
            process.stdout.close()

    return Checkout(execute)


def _select_files(patches, failures, notices):
    files = 0
    hunks_seen = 0
    for patch in patches:
        path = patch.old_path or patch.new_path
        if path not in failures and patch.new_path not in failures:
            continue
        if not patch.regular or not patch.hunks:
            notices.add('some conflicts involve binary, symbolic link or metadata-only changes')
            continue
        if files >= MAX_FILES or hunks_seen >= MAX_HUNKS:
            notices.add('file or hunk limit reached')
            break
        offsets = failures.get(path) or failures.get(patch.new_path)
        hunks = [hunk for hunk in patch.hunks if not offsets or hunk.start in offsets]
        if len(hunks) > MAX_HUNKS - hunks_seen:
            notices.add('hunk limit reached')
        hunks = hunks[:MAX_HUNKS - hunks_seen]
        if hunks:
            files += 1
            hunks_seen += len(hunks)
            yield patch, hunks


class ConflictSuggestions(object):
    """Capture conflict inputs before cleanup, then diagnose from Sastre."""

    def __init__(self, owner, repository, number):
        self.owner = owner
        self.repository = repository
        self.number = number
        self.pull_refs = None
        self.diff_refs = None
        self.own_commits = None
        self.snapshots = []
        self.notices = set()
        self.observations = set()
        self.conflict = False
        self.capture_deadline = CaptureDeadline()

    def record_pull(self, pull):
        try:
            self.pull_refs = DiffRefs(pull['base']['sha'], pull['head']['sha'],
                                     pull.get('merge_commit_sha') if pull.get('merged') else None)
        except (KeyError, TypeError):
            self.pull_refs = None

    def capture_am(self, checkout, output):
        self._capture(checkout, output, am=True)

    def before_reject(self, checkout, path):
        """Only --reject can change files before returning an apply error."""
        notices = set()
        try:
            checkout.deadline = self.capture_deadline
            # Check the size on the host before running Git. Only transfer
            # the diff when the probe actually reports a conflict.
            if checkout.read(path, MAX_PATCH_BYTES, prefix=0) is None:
                raise UnreliableAnalysis('the failing diff is unavailable')
            # --check --reject can exit zero while reporting rejected hunks.
            _, checked = checkout.check(path)
            failures = failed_hunks(as_text(checked))
            if failures:
                data = checkout.read(path, MAX_PATCH_BYTES)
                if not data:
                    raise UnreliableAnalysis('the failing diff is unavailable')
                head = checkout.head()
                files = self._target_files(checkout, data, failures, head, notices)
                return Snapshot(head, None, self.diff_refs, files), notices
        except Exception as error:
            notices.add(_error_reason(error))
        return None, notices

    def capture_diff(self, checkout, output, path, before_reject=None):
        if before_reject is None:
            self._capture(checkout, output, path=path)
            return
        try:
            failures = failed_hunks(output)
            snapshot, notices = before_reject
            if failures or snapshot or notices:
                self.conflict = True
                self.notices.update(notices)
                if snapshot and snapshot.files:
                    # The original failure can be localized. The LC_ALL=C
                    # probe is the only one run on the unmodified checkout.
                    if not failures:
                        self.snapshots.append(snapshot)
                        return
                    # Intersect the actual failures with the read-only probe.
                    files = []
                    for item in snapshot.files:
                        if item.patch.old_path in failures or item.patch.new_path in failures:
                            offsets = failures.get(item.patch.old_path) or failures.get(item.patch.new_path)
                            hunks = [h for h in item.hunks if not offsets or h.start in offsets]
                            if hunks:
                                files.append(item._replace(hunks=hunks))
                    if files:
                        self.snapshots.append(snapshot._replace(files=files))
                        return
                self.notices.add('the target state before git apply --reject is unavailable')
        except Exception as error:
            self.conflict = True
            self.notices.add(_error_reason(error))

    def _target_files(self, checkout, data, failures, head, notices, am=False):
        files = []
        for patch, hunks in _select_files(parse_file_patches(data), failures, notices):
            try:
                path = patch.old_path or patch.new_path
                # am uses the index. Its HEAD includes preceding successful
                # commits, while the worktree can already have merge markers.
                if am:
                    target = checkout.blob(head, path)
                else:
                    target = checkout.read(path, MAX_FILE_BYTES, worktree=True)
                renamed = (target is None and patch.old_path and
                           checkout.has_blob_at_other_path(head, patch))
                files.append(ConflictFile(patch, hunks, target, renamed))
            except UnreliableAnalysis as error:
                notices.add(as_text(error))
        return files

    def _capture(self, checkout, output, am=False, path=None):
        try:
            checkout.deadline = self.capture_deadline
            failures = failed_hunks(output)
            if len(self.snapshots) >= MAX_SNAPSHOTS:
                self.notices.add('conflict snapshot limit reached')
                return
            sha = None
            if am:
                sha, path, data = checkout.am_patch()
            else:
                data = checkout.read(path, MAX_PATCH_BYTES)
            if not data:
                if not failures:
                    return
                raise UnreliableAnalysis('the failing patch is unavailable')
            # Unmerged entries have no stage zero for --cached to check.
            # Use their paths and the pre-merge HEAD, never conflict markers.
            unmerged = checkout.am_unmerged_paths(data) if am else None
            if unmerged:
                failures = {name: set() for name in unmerged}
            elif not failures or 'CONFLICT (' not in output:
                if checkout.reverse_check(path, cached=am):
                    self.conflict = True
                    self.observations.add('the reverse check indicates that the patch is already applied')
                    return
                _, checked = checkout.check(path, cached=am)
                checked_failures = failed_hunks(as_text(checked))
                for filename, offsets in checked_failures.items():
                    failures[filename].update(offsets)
            if not failures:
                return
            self.conflict = True
            head = checkout.head()
            files = self._target_files(checkout, data, failures, head, self.notices, am)
            if not files:
                self.notices.add('no supported failing hunks could be captured')
            self.snapshots.append(Snapshot(head, sha, None if am else self.diff_refs, files))
        except Exception as error:
            self.conflict = True
            self.notices.add(_error_reason(error))

    def report(self):
        if not self.conflict:
            return
        try:
            _write('Analyzing pull request dependencies...', colors.yellow)
            candidates = []
            if any(snapshot.files for snapshot in self.snapshots):
                budget = RequestBudget()
                if not os.environ.get('GITHUB_TOKEN'):
                    raise UnreliableAnalysis('GitHub authentication is unavailable')
                github = BudgetedRequester(self.owner, self.repository, budget)
                analyzer = Analyzer(github, self.number, self.notices, budget=budget,
                                    own_commits=self.own_commits, observations=self.observations)
                candidates = analyzer.analyze(self.snapshots)
            present(candidates, self.notices, self.observations)
        except Exception as error:
            # Report diagnostics independently of the original deployment outcome.
            try:
                _write('Dependency analysis incomplete: {}'.format(_error_reason(error)), colors.yellow)
            except Exception:
                logger.debug('Could not display the conflict analysis', exc_info=True)


class RequestBudget(object):
    def __init__(self):
        self.deadline = _clock() + MAX_SECONDS
        self.requests = 0

    def check(self):
        if _clock() >= self.deadline:
            raise BudgetExhausted('time limit reached')

    def request(self):
        self.check()
        if self.requests >= MAX_REQUESTS:
            raise BudgetExhausted('GitHub request limit reached')
        self.requests += 1


class BudgetedRequester(GHAPIRequester):
    """Cap HTTP requests even when a giscemultitools call follows pagination."""

    def __init__(self, owner, repository, budget):
        super(BudgetedRequester, self).__init__(owner, repository)
        self.budget = budget

    def _request(self, *args, **kwargs):
        self.budget.request()
        return super(BudgetedRequester, self)._request(*args, **kwargs)

    def _graphql_request(self, *args, **kwargs):
        self.budget.request()
        return super(BudgetedRequester, self)._graphql_request(*args, **kwargs)


def _error_reason(error):
    # Avoid printing arbitrary API bodies or command/environment details.
    if isinstance(error, (BudgetExhausted, UnreliableAnalysis)):
        return as_text(error)
    if isinstance(error, Timeout):
        return 'GitHub request timed out'
    if isinstance(error, HTTPError) and error.response is not None:
        status = error.response.status_code
        if status == 429 or error.response.headers.get('X-RateLimit-Remaining') == '0':
            return 'GitHub rate limit reached'
        return 'GitHub returned HTTP {}'.format(status)
    if isinstance(error, _API_ERRORS):
        return 'GitHub request failed ({})'.format(type(error).__name__)
    return 'could not complete the analysis ({})'.format(type(error).__name__)


def _mismatches(alignment, hunk):
    start = hunk.start - 1
    end = start + len(hunk.old)
    for kind, i, j, m, n in alignment:
        if kind == 'insert' and start < i < end:
            yield Mismatch(kind, i, j, m, n)
        elif kind in ('delete', 'replace') and i < end and start < j:
            yield Mismatch(kind, i, j, m, n)


def _history_explains(before, after, expected, target, mismatch):
    """Match both sides of an edit between the same unchanged anchors."""
    i, j, m, n = mismatch[1:]
    if max(j - i, n - m) > 80:
        return False
    left = expected[i - 1:i] if i else []
    right = expected[j:j + 1]
    if not (left or right):
        return False
    old = left + target[m:n] + right
    new = left + expected[i:j] + right
    if ((left and target[m - 1:m] != left) or (right and target[n:n + 1] != right)
            or old == new):
        return False
    return (len(_occurrences(before, old)) == 1 and
            len(_occurrences(target, old)) == 1 and
            not _occurrences(after, old) and len(_occurrences(after, new)) == 1)


def _hunk_span(hunk):
    return hunk.start, hunk.start + max(0, len(hunk.old) - 1)


class Analyzer(object):
    def __init__(self, github, number, notices, budget=None, own_commits=None, observations=None):
        self.github = github
        self.number = int(number)
        self.notices = notices
        self.budget = budget or RequestBudget()
        self.observations = observations if observations is not None else set()
        self.own_commits = own_commits
        self.blame_cache = {}
        self.file_content_cache = {}
        self.commit_cache = {}
        self.pull_requests_cache = {}
        self.merge_base_cache = {}
        self.history_cache = {}
        self.own_commits_error = None
        self.matches = {}

    def _memo(self, cache, key, fetch, *args):
        if key not in cache:
            self.budget.check()
            try:
                cache[key] = fetch(*args)
            except _API_ERRORS as error:
                cache[key] = error
        value = cache[key]
        if isinstance(value, _API_ERRORS):
            raise value
        return value

    def _file(self, ref, path, allow_missing=False):
        try:
            return self._memo(self.file_content_cache, (ref, path),
                              self.github.get_file_content, ref, path)
        except HTTPError as error:
            if allow_missing and error.response is not None and error.response.status_code == 404:
                return None
            raise

    def _parents(self, sha):
        if not _is_sha(sha):
            raise UnreliableAnalysis('the original commit SHA is unavailable')
        commit = self._memo(self.commit_cache, sha, self.github.get_commit, sha)
        return self._parent_shas(commit)

    @staticmethod
    def _parent_shas(commit):
        parents = [parent['sha'] for parent in commit['parents']]
        if len(parents) > 4 or not all(_is_sha(parent) for parent in parents):
            raise UnreliableAnalysis('could not establish the commit parents within the limit')
        return parents

    def _refs(self, snapshot):
        if snapshot.sha:
            return self._parents(snapshot.sha), None
        if not snapshot.refs:
            raise UnreliableAnalysis('could not reliably determine the patch preimage revision')
        base, head, merge = snapshot.refs
        if merge:
            parents = self._parents(merge)
            if not parents:
                raise UnreliableAnalysis('could not determine the pre-merge base')
            # The first parent is the base-side predecessor for a GitHub merge
            # or squash. The PR head remains the original source revision.
            base = parents[0]
        if not (_is_sha(base) and _is_sha(head)):
            raise UnreliableAnalysis('could not reliably determine the patch preimage revision')
        ref = self._memo(self.merge_base_cache, (base, head),
                         self.github.get_merge_base, base, head)
        if not _is_sha(ref):
            raise UnreliableAnalysis('could not establish the diff merge base')
        return [ref], head

    def _expected(self, refs, head, patch, hunks):
        # The PR diff endpoint uses mutable refs. Validate both blob IDs against
        # the recorded revisions before trusting attribution for this file.
        if head:
            postimage = self._file(head, patch.new_path) if patch.new_path else None
            if (patch.new_path and not _blob_matches(patch.new_blob, postimage) or
                    not patch.new_path and self._file(head, patch.old_path, allow_missing=True) is not None):
                raise UnreliableAnalysis('downloaded diff does not match the recorded head')
        matches = []
        for ref in refs:
            data = self._file(ref, patch.old_path, allow_missing=len(refs) > 1)
            if data is None:
                continue
            if patch.old_blob and not _blob_matches(patch.old_blob, data):
                continue
            lines = _lines(data)
            if all(lines[h.start - 1:h.start - 1 + len(h.old)] == h.old for h in hunks):
                matches.append((ref, lines))
        if len(matches) != 1:
            raise UnreliableAnalysis('could not validate a unique patch preimage')
        return matches[0]

    def _history(self, path, ref):
        key = ref, path
        if key not in self.history_cache:
            self.budget.check()
            history = self.github.iter_file_commits(path, ref)
            try:
                commits = []
                for commit in islice(history, MAX_HISTORY):
                    self.budget.check()
                    commits.append(commit)
                self.history_cache[key] = commits
            except _API_ERRORS as error:
                self.history_cache[key] = error
        history = self.history_cache[key]
        if isinstance(history, _API_ERRORS):
            raise history
        return history

    def _collect(self, evidence):
        if self.own_commits_error is not None:
            raise self.own_commits_error
        if self.own_commits is None:
            self.budget.check()
            # This API may reject truncated PR histories. Unknown membership
            # cannot safely be treated as evidence for another PR.
            try:
                commits = self.github.get_commits_from_pr(self.number)
                self.own_commits = set(commit['sha'] for commit in commits)
                if not all(_is_sha(sha) for sha in self.own_commits):
                    raise GitHubAPIError('Invalid original pull request commit list')
            except _API_ERRORS as error:
                self.own_commits_error = error
                raise
        if evidence.sha in self.own_commits:
            return
        pulls = self._memo(self.pull_requests_cache, evidence.sha,
                           self.github.get_pulls_from_sha, evidence.sha)
        if any(int(pull['number']) == self.number for pull in pulls):
            return
        for pull in pulls:
            if not all(key in pull for key in ('merged_at', 'state', 'title', 'html_url')):
                self.notices.add('GitHub returned an incomplete pull request')
                continue
            state = 'merged' if pull['merged_at'] else pull['state']
            if state not in ('merged', 'open'):
                continue
            number = int(pull['number'])
            if number not in self.matches:
                self.matches[number] = (pull, state, set())
            self.matches[number][2].add(evidence)

    def _verify_edits(self, sha, parents, path, expected, target, edits):
        """Blame identifies the author of the expected text. Require the
        target text to match the corresponding block in a parent as well.
        """
        if not parents:
            return set()
        after = self._file(sha, path, allow_missing=True)
        if after is None:
            return set()
        after = _lines(after)
        verified = set()
        for parent in parents:
            before = self._file(parent, path, allow_missing=True)
            if before is None:
                continue
            before = _lines(before)
            for span, difference in sorted(edits - verified):
                if _history_explains(before, after, expected, target, difference):
                    self._collect(Evidence(sha, path, span, (), difference.kind, 'MEDIUM'))
                    verified.add((span, difference))
            if verified == edits:
                break
        return verified

    def _blame(self, ref, path, hunks, expected, target, mismatches):
        lines = defaultdict(set)
        for hunk, differences in zip(hunks, mismatches):
            for difference in differences:
                if difference.kind not in ('delete', 'replace'):
                    continue
                start = max(hunk.start - 1, difference.start)
                end = min(hunk.start - 1 + len(hunk.old), difference.end)
                for i in range(start, end):
                    if expected[i].strip():
                        lines[i + 1].add((_hunk_span(hunk), difference))
        if not lines:
            return set()
        blame = self._memo(self.blame_cache, (ref, path), self.github.get_blame, ref, path)
        missing = defaultdict(set)
        replacements = defaultdict(set)
        for item in blame:
            sha = item['sha']
            if not _is_sha(sha):
                raise UnreliableAnalysis('GitHub returned an invalid blame commit')
            start = max(1, item['start_line'])
            end = min(len(expected), item['end_line'])
            for line in range(start, end + 1):
                for span, difference in lines.pop(line, ()):
                    if difference.kind == 'delete':
                        missing[sha, span].add(line)
                    else:
                        replacements[sha].add((span, difference))
        if lines:
            self.notices.add('GitHub blame did not cover all conflicting lines')
        for (sha, span), owned in sorted(missing.items()):
            self._collect(Evidence(sha, path, span, tuple(sorted(owned)), 'missing-lines', 'HIGH'))
        verified = set()
        for sha, edits in sorted(replacements.items()):
            pending = edits - verified
            if pending:
                verified.update(self._verify_edits(
                    sha, self._parents(sha), path, expected, target, pending,
                ))
        return verified

    def _from_history(self, ref, path, hunks, expected, target, edits, renamed):
        commits = self._history(path, ref)
        for commit in commits:
            sha = commit['sha']
            if not _is_sha(sha):
                raise UnreliableAnalysis('GitHub returned an invalid history commit')
            parents = (self._parent_shas(commit) if 'parents' in commit else self._parents(sha))
            if target is not None:
                self._verify_edits(sha, parents, path, expected, target, edits)
                continue
            after = self._file(sha, path, allow_missing=True)
            if after is None:
                continue
            if not all(self._file(parent, path, allow_missing=True) is None for parent in parents):
                continue
            after = _lines(after)
            for hunk in hunks:
                same_block = len(_occurrences(after, hunk.old)) == 1
                confidence = 'HIGH' if same_block and not renamed else 'MEDIUM'
                kind = 'missing-path' if same_block else 'path-introduction'
                self._collect(Evidence(sha, path, _hunk_span(hunk), (), kind, confidence))
        if len(commits) == MAX_HISTORY:
            self.notices.add('file history limited to {} commits per path'.format(MAX_HISTORY))

    def _file_evidence(self, refs, head, item):
        path = item.patch.old_path
        if not path:
            # Git is trying to create a path that already exists.
            self.observations.add('a new patch path already exists on the target')
            return
        if not item.patch.new_path and item.target is None:
            self.observations.add('a path the patch deletes is already absent')
            return
        target = _lines(item.target) if item.target is not None else None
        hunks = item.hunks
        if target is not None:
            remaining = []
            for hunk in hunks:
                if (hunk.new and hunk.new != hunk.old and len(_occurrences(target, hunk.new)) == 1
                        and not _occurrences(target, hunk.old)):
                    self.observations.add('some hunks appear to be applied already')
                else:
                    remaining.append(hunk)
            hunks = remaining
        if not hunks:
            return
        ref, expected = self._expected(refs, head, item.patch, hunks)
        if target is None:
            if item.renamed:
                self.observations.add('a missing path has a matching blob at another target path')
            self._from_history(ref, path, hunks, expected, target, [], item.renamed)
            return
        alignment = SequenceMatcher(None, expected, target).get_opcodes()
        # A hunk with an exact match elsewhere presents no missing-line
        # evidence, even if Git could not place it after another hunk.
        mismatches = [list(_mismatches(alignment, hunk)) if not _occurrences(target, hunk.old)
                      else [] for hunk in hunks]
        edits = {(_hunk_span(hunk), diff) for hunk, group in zip(hunks, mismatches)
                 for diff in group if diff.kind != 'delete'}
        try:
            edits -= self._blame(ref, path, hunks, expected, target, mismatches)
        except _API_ERRORS as error:
            self._record_api_error(error)
        if edits:
            self._from_history(ref, path, hunks, expected, target, edits, item.renamed)

    def _record_api_error(self, error):
        if isinstance(error, Timeout) or (
                isinstance(error, HTTPError) and error.response is not None and
                error.response.status_code in (401, 403, 429)):
            raise BudgetExhausted(_error_reason(error))
        self.notices.add(_error_reason(error))

    def analyze(self, snapshots):
        try:
            for snapshot in snapshots:
                if not snapshot.files:
                    continue
                try:
                    refs, head = self._refs(snapshot)
                    for item in snapshot.files:
                        self.budget.check()
                        try:
                            self._file_evidence(refs, head, item)
                        except UnreliableAnalysis as error:
                            self.notices.add(as_text(error))
                        except _API_ERRORS as error:
                            self._record_api_error(error)
                        except (TypeError, KeyError, ValueError):
                            self.notices.add('GitHub returned incomplete revision or attribution data')
                except UnreliableAnalysis as error:
                    self.notices.add(as_text(error))
                except _API_ERRORS as error:
                    self._record_api_error(error)
                except (TypeError, KeyError, ValueError):
                    self.notices.add('GitHub returned incomplete revision metadata')
            self.budget.check()
        except BudgetExhausted as error:
            self.notices.add(as_text(error))
        return self._rank()

    def _rank(self):
        candidates = []
        for number, (pull, state, evidence) in self.matches.items():
            ordered = tuple(sorted(evidence))
            confidence = 'HIGH' if any(item.confidence == 'HIGH' for item in ordered) else 'MEDIUM'
            hunks = tuple(sorted(set((item.path, item.hunk) for item in ordered)))
            missing = set((item.path, line) for item in ordered for line in item.lines)
            if missing:
                reason = 'Introduces {} missing preimage line(s).'.format(len(missing))
            elif any(item.kind == 'missing-path' for item in ordered):
                reason = 'Introduces the required content at a missing path.'
            elif any(item.kind == 'path-introduction' for item in ordered):
                reason = 'Introduces a path required by the patch.'
            else:
                reason = 'Changes an obsolete or conflicting block to the expected content.'
            candidate = Candidate(number, pull.get('title', ''), pull.get('html_url', ''),
                                  state, tuple(sorted(set(item.sha for item in ordered))),
                                  hunks, ordered, confidence, reason)
            candidates.append((candidate, len(missing)))
        candidates.sort(key=lambda pair: (
            pair[0].confidence != 'HIGH', -pair[1], -len(pair[0].hunks),
            pair[0].state != 'merged', pair[0].number,
        ))
        if len(candidates) > MAX_CANDIDATES:
            self.notices.add('suggestion limit reached')
        return [candidate for candidate, _ in candidates[:MAX_CANDIDATES]]


def _write(message, color=None):
    message = re.sub(r'[\x00-\x1f\x7f-\x9f]', lambda m: '\\x{:02x}'.format(ord(m.group())), message)
    tqdm.write(console_message(color(message) if color else message))


def present(candidates, notices, observations):
    if candidates:
        _write('Possible missing dependencies:', colors.yellow)
        for candidate in candidates:
            _write('#{} - {} ({})'.format(candidate.number, candidate.title, candidate.state))
            _write(candidate.url)
            _write('Confidence: {}'.format(candidate.confidence))
            for path, (start, end) in candidate.hunks:
                _write('File: {}:{}-{}'.format(path, start, end))
            _write('Reason: {}'.format(candidate.reason))
            _write('Commits: {}'.format(', '.join(sha[:12] for sha in candidate.shas)))
        _write('No additional pull requests have been applied.')
    if notices:
        _write('Dependency analysis incomplete: {}.'.format(', '.join(sorted(notices))), colors.yellow)
    elif not candidates:
        _write('No reliable pull request dependencies found.')
    for observation in sorted(observations):
        _write(observation[0].upper() + observation[1:] + '.')
