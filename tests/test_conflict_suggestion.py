# -*- coding: utf-8 -*-
from __future__ import absolute_import, unicode_literals

import io
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from collections import Counter
from contextlib import contextmanager

from click.testing import CliRunner
from requests import Response
from requests.exceptions import HTTPError, Timeout
from six.moves import shlex_quote

from apply_pr import cli, conflict_suggestion as suggestions, fabfile, local
from apply_pr.patch_utils import filter_patch_paths, parse_file_patches
from apply_pr.console import as_text


PATH = "rates d'été.py"
OTHER = 'second file.py'
BASE = 'start\nanchor\nreturn 1\nfinish\n'
DEP_1 = 'start\nanchor\nprepare one\nreturn 1\nfinish\n'
DEP_2 = 'start\nanchor\nprepare one\nprepare two\nreturn 1\nfinish\n'
SHA = re.compile(br'^([0-9a-f]{40}) \d+ (\d+)(?: \d+)?$', re.MULTILINE)
CAPTURE_TIMEOUT = 'diagnostic capture timed out'


@contextmanager
def replace(module, **attrs):
    previous = {key: getattr(module, key) for key in attrs}
    for key, value in attrs.items():
        setattr(module, key, value)
    try:
        yield
    finally:
        for key, value in previous.items():
            setattr(module, key, value)


def git(path, *args):
    return subprocess.check_output(['git'] + list(args), cwd=path, stderr=subprocess.STDOUT)


def commit(path, message):
    git(path, 'add', '-A')
    git(path, 'commit', '-qm', message)
    return git(path, 'rev-parse', 'HEAD').strip().decode('ascii')


def write(path, name, data):
    path = os.path.join(path, name)
    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        os.makedirs(folder)
    with io.open(path, 'wb') as stream:
        stream.write(data.encode('utf-8') if not isinstance(data, bytes) else data)


def read(path, name):
    with io.open(os.path.join(path, name), 'rb') as stream:
        return stream.read()


def pull(number, merged=True, closed=False):
    return {'number': number, 'title': 'Prepare import', 'html_url': 'https://github.com/gisce/erp/pull/{}'.format(number),
            'state': 'closed' if merged or closed else 'open', 'merged_at': '2026-01-01' if merged else None}


class FakeRequester(object):
    """Serve the public GHAPIRequester contract from a test Git repository."""

    def __init__(self, path):
        self.path = path
        self.associations = {}
        self.calls = Counter()
        self.history_consumed = 0
        self.error = None
        self.original_commits = []
        self.before_query = lambda: None

    def _record(self, method, *args):
        self.before_query()
        self.calls[(method,) + args] += 1

    def get_commit(self, ref):
        self._record('commit', ref)
        if self.error:
            raise self.error
        parents = git(self.path, 'show', '-s', '--format=%P', ref).split()
        return {'parents': [{'sha': parent.decode('ascii')} for parent in parents]}

    def get_merge_base(self, base, head):
        self._record('base', base, head)
        return git(self.path, 'merge-base', base, head).strip().decode('ascii')

    def get_file_content(self, ref, path):
        self._record('file', ref, path)
        try:
            return git(self.path, 'show', '{}:{}'.format(ref, path))
        except subprocess.CalledProcessError:
            response = Response()
            response.status_code = 404
            raise HTTPError(response=response)

    def get_blame(self, ref, path):
        self._record('blame', ref, path)
        if self.error:
            raise self.error
        data = git(self.path, 'blame', '--line-porcelain', ref, '--', path)
        return [{'start_line': int(line), 'end_line': int(line), 'sha': sha.decode('ascii')}
                for sha, line in SHA.findall(data)]

    def get_pulls_from_sha(self, sha):
        self._record('pulls', sha)
        return self.associations.get(sha, [])

    def get_commits_from_pr(self, number):
        self._record('pr', number)
        return [{'sha': sha} for sha in self.original_commits]

    def iter_file_commits(self, path, ref):
        self._record('history', ref, path)
        for line in git(self.path, 'log', '--format=%H %P', ref, '--', path).splitlines():
            self.history_consumed += 1
            sha, parents = line.decode('ascii').split(' ', 1)
            yield {'sha': sha, 'parents': [{'sha': p} for p in parents.split()]}


class GitFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='sastre-conflict-test-')
        self.addCleanup(shutil.rmtree, self.tmp)
        self.upstream = os.path.join(self.tmp, 'upstream')
        self.target = os.path.join(self.tmp, 'erp')
        for path in (self.upstream, self.target):
            os.mkdir(path)
            git(path, 'init', '-q')
            git(path, 'config', 'user.email', 'test@example.com')
            git(path, 'config', 'user.name', 'Test')
        write(self.upstream, PATH, BASE)
        write(self.upstream, OTHER, BASE)
        write(self.upstream, '.gitignore', 'patches/\n')
        self.root = commit(self.upstream, 'Base')
        git(self.target, 'fetch', '-q', self.upstream, self.root)
        git(self.target, 'checkout', '-qb', 'rolling', self.root)
        self.github = FakeRequester(self.upstream)
        self.notices = set()
        self.snapshots = []
        self.statuses = []
        self.remote_commands = []
        transport = replace(fabfile, _run_diagnostic=self._diagnostic_command)
        transport.__enter__()
        self.addCleanup(transport.__exit__, None, None, None)

    def _diagnostic_command(self, pipeline, sudo_user, wire_limit, remaining):
        command = fabfile._timed_remote_command('sh -c ' + shlex_quote(pipeline), remaining)
        result = self._sudo(command)
        return result.return_code, result.encode('utf-8')

    def changes(self, version, name, path=PATH):
        write(self.upstream, path, version)
        return commit(self.upstream, name)

    def stack(self):
        dep1 = self.changes(DEP_1, 'Preparation one')
        dep2 = self.changes(DEP_2, 'Preparation two')
        self.github.associations.update({dep1: [pull(10500)], dep2: [pull(10500)]})
        return dep1, dep2

    def finish_patch(self, version=DEP_2):
        return self.changes(version.replace('return 1', 'return 2'), 'Original PR')

    def diff(self, base, head, context=3):
        return git(self.upstream, 'diff', '-U{}'.format(context), base, head)

    def analyze_diff(self, base, head, diff=None):
        data = diff if diff is not None else self.diff(base, head)
        write(self.tmp, 'fail.diff', data)
        path = os.path.join(self.tmp, 'fail.diff')
        _, message = suggestions.local_checkout(self.target).check(path)
        self.assertTrue(suggestions.failed_hunks(as_text(message)), message)
        conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
        conflict.diff_refs = suggestions.DiffRefs(base, head, None)
        conflict.capture_diff(suggestions.local_checkout(self.target), as_text(message), path)
        return self.analyze(conflict)

    def analyze(self, conflict):
        self.snapshots = conflict.snapshots
        analyzer = suggestions.Analyzer(self.github, conflict.number, conflict.notices,
                                        own_commits=conflict.own_commits,
                                        observations=conflict.observations)
        self.notices = conflict.notices
        self.observations = conflict.observations
        return analyzer.analyze(conflict.snapshots)

    def capture_report(self, conflict):
        self.candidates = self.analyze(conflict)
        suggestions.present(self.candidates, conflict.notices, conflict.observations)

    def test_missing_context_deduplicates_commits_and_ignores_shifted_positions(self):
        dep1, dep2 = self.stack()
        head = self.finish_patch()
        write(self.target, PATH, 'local heading\nanother heading\n' + BASE)
        commit(self.target, 'Shift local lines')
        self.github.original_commits = [head]
        before = git(self.target, 'status', '--porcelain'), read(self.target, PATH)
        candidates = self.analyze_diff(dep2, head)
        self.assertEqual([], list(self.notices))
        self.assertEqual([10500], [pr.number for pr in candidates])
        candidate = candidates[0]
        self.assertEqual({dep1, dep2}, set(candidate.shas))
        self.assertEqual('HIGH', candidate.confidence)
        self.assertEqual({3, 4}, {line for item in candidate.evidence for line in item.lines})
        self.assertEqual(1, self.github.calls[('base', dep2, head)])
        self.assertEqual(1, self.github.calls[('blame', dep2, PATH)])
        self.assertTrue(all(count == 1 for count in self.github.calls.values()))
        self.assertEqual(before, (git(self.target, 'status', '--porcelain'), read(self.target, PATH)))

    def test_multiple_hunks_and_files_are_grouped(self):
        lines = ['row {}\n'.format(i) for i in range(40)]
        base = ''.join(lines)
        write(self.upstream, PATH, base)
        write(self.upstream, OTHER, base)
        commit(self.upstream, 'Long inputs')
        write(self.target, PATH, base)
        write(self.target, OTHER, base)
        commit(self.target, 'Same content under a different SHA')
        expected = base.replace('row 5\n', 'missing x\nrow 5\n').replace('row 35\n', 'missing y\nrow 35\n')
        write(self.upstream, PATH, expected)
        write(self.upstream, OTHER, expected)
        dep = commit(self.upstream, 'New context')
        updated = expected.replace('row 5\n', 'new 5\n').replace('row 35\n', 'new 35\n')
        write(self.upstream, PATH, updated)
        write(self.upstream, OTHER, updated)
        head = commit(self.upstream, 'Two edits in two files')
        self.github.associations[dep] = [pull(10500)]
        candidate, = self.analyze_diff(dep, head, self.diff(dep, head, context=1))
        self.assertEqual(4, len(candidate.hunks))
        self.assertEqual({PATH, OTHER}, {item.path for item in candidate.evidence})
        self.assertEqual(1, self.github.calls[('pulls', dep)])

    def test_content_already_deployed_under_different_sha_cannot_be_a_candidate(self):
        dep1, dep2 = self.stack()
        head = self.finish_patch()
        write(self.target, PATH, DEP_1)
        local_commit = commit(self.target, 'Cherry-pick with rewritten message')
        self.assertNotEqual(dep1, local_commit)
        candidate, = self.analyze_diff(dep2, head)
        self.assertEqual((dep2,), candidate.shas)
        self.assertNotIn(('pulls', dep1), self.github.calls)

    def test_missing_file_has_creation_evidence_and_recognizes_same_blob_at_another_path(self):
        data = BASE.replace('start', 'unique new configuration')
        created = self.changes(data, 'Create configuration', path='new.py')
        head = self.changes(data.replace('return 1', 'return 2'), 'Edit config', path='new.py')
        self.github.associations[created] = [pull(20500)]
        candidate, = self.analyze_diff(created, head)
        self.assertEqual('HIGH', candidate.confidence)
        self.assertEqual('missing-path', candidate.evidence[0].kind)
        write(self.target, 'other name.py', data)
        commit(self.target, 'Use equivalent file at another path')
        candidate, = self.analyze_diff(created, head)
        self.assertEqual('MEDIUM', candidate.confidence)
        self.assertTrue(any('matching blob' in issue for issue in self.observations))

    def test_deletion_in_history_explains_extra_lines_in_client_block(self):
        obsolete = 'start\nanchor\nobsolete step\nreturn 1\nfinish\n'
        before = self.changes(obsolete, 'Former config')
        deletion = self.changes(BASE, 'Remove obsolete step')
        head = self.finish_patch(BASE)
        write(self.target, PATH, obsolete)
        commit(self.target, 'Deployed old config via squash')
        self.github.associations[deletion] = [pull(21000)]
        candidate, = self.analyze_diff(deletion, head)
        self.assertEqual('MEDIUM', candidate.confidence)
        self.assertEqual('insert', candidate.evidence[0].kind)
        self.assertEqual(1, self.github.calls[('file', before, PATH)])
        self.assertNotIn(('blame', deletion, PATH), self.github.calls)

    def test_unrelated_client_replacement_and_no_pull_association(self):
        _, dep = self.stack()
        head = self.finish_patch()
        write(self.target, PATH, DEP_2.replace('return 1', 'client-specific value'))
        commit(self.target, 'Incompatible client customization')
        self.assertEqual([], self.analyze_diff(dep, head))
        self.assertEqual(set(), self.notices)
        self.assertFalse(any(key[0] == 'pulls' for key in self.github.calls))
        write(self.target, PATH, BASE)
        commit(self.target, 'Remove deployed dependency')
        self.github.associations.clear()
        self.assertEqual([], self.analyze_diff(dep, head))
        self.assertIn(('pulls', dep), self.github.calls)
        self.assertEqual(set(), self.notices)

    def test_blame_verifies_replacement_older_than_recent_file_history(self):
        expected = BASE.replace('return 1', 'return 10')
        dependency = self.changes(expected, 'Update return value')
        self.github.associations[dependency] = [pull(10500)]
        for number in range(suggestions.MAX_HISTORY + 2):
            version = expected + 'comment {}\n'.format(number)
            ref = self.changes(version, 'Unrelated edit')
        head = self.changes(version.replace('return 10', 'return 20'), 'Original PR')

        candidate, = self.analyze_diff(ref, head, self.diff(ref, head, context=1))
        self.assertEqual(10500, candidate.number)
        self.assertEqual((dependency,), candidate.shas)
        self.assertEqual('replace', candidate.evidence[0].kind)
        self.assertEqual('MEDIUM', candidate.confidence)
        self.assertEqual(1, self.github.calls[('blame', ref, PATH)])
        self.assertEqual(1, self.github.calls[('commit', dependency)])
        self.assertEqual(1, self.github.calls[('file', self.root, PATH)])
        self.assertEqual(1, self.github.calls[('file', dependency, PATH)])
        self.assertEqual(0, self.github.history_consumed)
        self.assertTrue(all(count == 1 for count in self.github.calls.values()))

        write(self.target, PATH, BASE.replace('return 1', 'custom return'))
        self.github.calls.clear()
        self.assertEqual([], self.analyze_diff(ref, head, self.diff(ref, head, context=1)))
        self.assertNotIn(('pulls', dependency), self.github.calls)

    def test_excludes_original_commit_and_closed_pull_and_marks_open(self):
        dep1, dep2 = self.stack()
        head = self.finish_patch()
        self.github.original_commits = [head, dep1]
        self.github.associations[dep1] = [pull(10600), pull(10499)]
        self.github.associations[dep2] = [pull(10502, False), pull(10501, False, closed=True)]
        candidate, = self.analyze_diff(dep2, head)
        self.assertEqual((10502, 'open'), (candidate.number, candidate.state))
        self.assertNotIn(('pulls', dep1), self.github.calls)

    def test_disagreeing_download_revision_and_rate_limit_are_incomplete(self):
        _, dep2 = self.stack()
        head = self.finish_patch()
        changed = self.changes(DEP_2.replace('return 1', 'return 3'), 'Force pushed replacement')
        self.assertEqual([], self.analyze_diff(dep2, changed, self.diff(dep2, head)))
        self.assertTrue(any('recorded head' in issue for issue in self.notices))
        self.assertFalse(any(key[0] == 'blame' for key in self.github.calls))
        response = Response()
        response.status_code = 403
        response.headers['X-RateLimit-Remaining'] = '0'
        self.github.error = HTTPError(response=response)
        self.assertEqual([], self.analyze_diff(dep2, head))
        self.assertIn('GitHub rate limit reached', self.notices)

    def test_partial_diff_export_pins_comparison_refs_without_diagnostic_queries(self):
        _, base = self.stack()
        head = self.finish_patch()
        calls = []

        class ExportResponse(object):
            status_code = 200
            text = self.diff(base, head).decode('utf-8')

            def __init__(self, data):
                self.data = data

            def json(self):
                return self.data

        def get(url, headers):
            calls.append((url, headers['Accept']))
            if url.endswith('/pulls/10600'):
                return ExportResponse({'head': {'sha': head}})
            return ExportResponse({'base_commit': {'sha': base}, 'status': 'ahead'})

        conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
        work = os.path.join(self.tmp, 'export')
        os.mkdir(work)
        with local._working_directory(work), replace(
                fabfile, github_config=lambda: {'token': 'fixture'}, local=lambda command: os.makedirs('deploy/patches')
        ), replace(fabfile.requests, get=get):
            fabfile.export_diff_from_github('10600', from_commit=base[:10], suggestions=conflict)
        self.assertEqual(suggestions.DiffRefs(base, head, None), conflict.diff_refs)
        self.assertEqual(3, len(calls))
        self.assertEqual('application/vnd.github+json', calls[0][1])
        self.assertFalse(self.github.calls)
        path = os.path.join(work, 'deploy', 'patches', '10600.diff')
        checkout = suggestions.local_checkout(self.target)
        _, output = checkout.check(path)
        conflict.capture_diff(checkout, as_text(output), path)
        self.assertEqual([10500], [candidate.number for candidate in self.analyze(conflict)])

    def test_merged_pull_uses_the_pre_merge_base_instead_of_the_current_base(self):
        _, dep = self.stack()
        head = self.finish_patch()
        git(self.upstream, 'checkout', '-qb', 'base-side', dep)
        write(self.upstream, 'unrelated', 'A base branch change\n')
        base_side = commit(self.upstream, 'Advance base')
        git(self.upstream, 'merge', '--no-edit', head)
        merge = git(self.upstream, 'rev-parse', 'HEAD').strip().decode('ascii')
        write(self.tmp, 'merged.diff', self.diff(dep, head))
        path = os.path.join(self.tmp, 'merged.diff')
        checkout = suggestions.local_checkout(self.target)
        _, output = checkout.check(path)
        conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
        conflict.diff_refs = suggestions.DiffRefs(merge, head, merge)
        conflict.capture_diff(checkout, as_text(output), path)
        self.assertEqual([10500], [candidate.number for candidate in self.analyze(conflict)])
        self.assertIn(('base', base_side, head), self.github.calls)
        self.assertNotIn(('base', merge, head), self.github.calls)

    def test_already_applied_diff_is_recognized_by_a_read_only_reverse_check(self):
        _, dep = self.stack()
        head = self.finish_patch()
        write(self.target, PATH, DEP_2.replace('return 1', 'return 2'))
        deployed = commit(self.target, 'Patch already deployed')
        self.assertEqual([], self.analyze_diff(dep, head))
        self.assertTrue(any('already applied' in item for item in self.observations))
        self.assertEqual(deployed, self.target_head())
        self.assertFalse(self.github.calls)

    def test_history_stops_at_limit_without_requesting_one_more_entry(self):
        for number in range(suggestions.MAX_HISTORY + 2):
            version = BASE + 'comment {}\n'.format(number)
            ref = self.changes(version, 'Unrelated edits')
        head = self.finish_patch(version)
        write(self.target, PATH, version.replace('return 1', 'client value'))
        commit(self.target, 'Different client implementation')
        self.assertEqual([], self.analyze_diff(ref, head))
        self.assertEqual(suggestions.MAX_HISTORY, self.github.history_consumed)
        self.assertTrue(any('history limited' in n for n in self.notices))

    def test_git_quoted_path_filter_and_binary_line_content(self):
        write(self.upstream, PATH, b'start\n\xff\v\r\nfinish')
        ref = commit(self.upstream, 'Non UTF-8 file')
        write(self.upstream, PATH, b'start\n\xff\v\r\nchanged')
        head = commit(self.upstream, 'Edit no newline')
        patch, = list(parse_file_patches(self.diff(ref, head)))
        self.assertEqual(PATH, patch.old_path)
        self.assertEqual([b'start\n', b'\xff\v\r\n', b'finish'], patch.hunks[0].old)
        self.assertEqual((3,), patch.hunks[0].removed)
        self.assertEqual(b'', filter_patch_paths(self.diff(ref, head), "d'été"))

    def test_path_filter_preserves_non_utf8_git_paths_without_diagnostics(self):
        name = b'invalid-\377.txt'
        write(self.upstream.encode('utf-8'), name, b'keep\n')
        self.addCleanup(os.unlink, os.path.join(self.upstream.encode('utf-8'), name))
        write(self.upstream, 'ignored.txt', 'ignore\n')
        head = commit(self.upstream, 'Mixed filenames')
        args = ('-c', 'core.quotePath=true', 'diff', self.root, head)
        diff = git(self.upstream, *args)
        expected = git(self.upstream, *(args + ('--', name)))
        self.assertIn(b'invalid-\\377.txt', expected)
        self.assertIn(b'ignored.txt', diff)
        for data in (diff, diff.decode('ascii')):
            result = filter_patch_paths(data, r'^ignored[.]txt$')
            self.assertIsInstance(result, type(data))
            self.assertEqual(expected, result if isinstance(result, bytes) else result.encode('ascii'))
        self.series = [head]
        self.assertTrue(self._local(auto_exit=True, skip_directory_pattern=r'^ignored[.]txt$'))
        target = self.target.encode('utf-8')
        self.addCleanup(os.unlink, os.path.join(target, name))
        self.assertEqual(b'keep\n', read(target, name))
        self.assertFalse(os.path.exists(os.path.join(self.target, 'ignored.txt')))
        self.assertFalse(self.github.calls)

    def mark_to_deploy(self, number, suggestions=None, **kwargs):
        if suggestions:
            suggestions.record_pull({'base': {'sha': self.base}, 'head': {'sha': self.head}})
        return 17

    def mark_deploy_status(self, deploy_id, state='success', **kwargs):
        self.statuses.append((state, kwargs))

    def export_patches_from_github(self, pr, from_commit=None, skip_directory_pattern=None,
                                   suggestions=None, **kwargs):
        if suggestions:
            suggestions.own_commits = set(self.series)
        self.write_patches(os.path.join('deploy', 'patches', pr), from_commit, skip_directory_pattern)

    def write_patches(self, prefix, from_commit=None, skip_directory_pattern=None):
        for number, sha in enumerate(self.series, 1):
            if from_commit and sha != from_commit:
                continue
            from_commit = None
            patch = git(self.upstream, 'format-patch', '-1', '--stdout', sha)
            patch = filter_patch_paths(patch, skip_directory_pattern)
            if b'diff --git ' in patch:
                write(prefix, '%04d-change.patch' % number, patch)

    def export_diff_from_github(self, pr, suggestions=None, **kwargs):
        if suggestions:
            suggestions.diff_refs = suggestions.pull_refs
        write('deploy/patches', pr + '.diff', self.diff(self.base, self.head))
        return None, None

    def _local(self, **kwargs):
        return local.apply_pr(self, '10600', src=self.tmp, **kwargs)

    def _sastre(self, fn, **kwargs):
        previous = os.environ.get('GITHUB_TOKEN')
        os.environ['GITHUB_TOKEN'] = 'test-fixture-token'
        try:
            with replace(suggestions, BudgetedRequester=lambda *args: self.github,
                         present=lambda candidates, *args: setattr(self, 'candidates', candidates)):
                return fn(**kwargs)
        finally:
            if previous is None:
                del os.environ['GITHUB_TOKEN']
            else:
                os.environ['GITHUB_TOKEN'] = previous

    def test_flag_disabled_and_successful_apply_do_no_diagnostic_work(self):
        _, self.base = self.stack()
        self.head = self.finish_patch()
        self.series = [self.head]
        with replace(local, local_checkout=lambda path: self.fail('unexpected diagnostic Git call')):
            self.assertFalse(self._local(auto_exit=True))
            self.assertEqual(['pending', 'error'], [state for state, _ in self.statuses])
            write(self.target, PATH, DEP_2)
            commit(self.target, 'Already deployed dependency')
            self.assertTrue(self._sastre(self._local, auto_exit=True, conflict_suggestion=True))
        self.assertEqual(['pending', 'error', 'pending', 'success'],
                         [state for state, _ in self.statuses])
        self.assertFalse(self.github.calls)

    def test_git_am_captures_current_mail_and_head_after_two_successful_commits(self):
        _, dep2 = self.stack()
        previous = []
        for number in range(2):
            previous.append(self.changes('a change\n', 'Previous change {}'.format(number),
                                         path='earlier-{}'.format(number)))
        failure = self.finish_patch()
        self.series = previous + [failure]
        self.github.before_query = lambda: self.assertEqual(self.root, self.target_head())
        with replace(suggestions.ConflictSuggestions, report=lambda conflict: self.capture_report(conflict)):
            self.assertFalse(self._local(auto_exit=True, conflict_suggestion=True))
        self.assertEqual(self.root, self.target_head())
        snapshot, = self.snapshots
        self.assertEqual(failure, snapshot.sha)
        self.assertNotEqual(self.root, snapshot.head)
        self.assertFalse(os.path.exists(os.path.join(self.target, '.git', 'rebase-apply')))
        self.assertFalse(os.path.exists(os.path.join(self.target, 'earlier-1')))
        self.assertEqual({10500}, {candidate.number for candidate in self.candidates})
        self.assertEqual(['pending', 'error'], [state for state, _ in self.statuses])
        self.assertIn('patch failed', self.statuses[-1][1]['description'])

    def test_old_git_fallback_and_skip_pattern_use_only_the_selected_patch(self):
        _, dep = self.stack()
        first = self.changes('not selected\n', 'First exported change', path='first')
        write(self.upstream, 'skip/aux', 'not in the exported patch\n')
        selected = self.finish_patch()
        self.series = [first, selected]
        old_git = suggestions.Checkout.git

        def without_raw(checkout, *args):
            if args == ('am', '--show-current-patch=raw'):
                return 129, b'unknown option'
            return old_git(checkout, *args)

        with replace(suggestions.Checkout, git=without_raw), replace(
                suggestions.ConflictSuggestions, report=lambda conflict: self.capture_report(conflict)):
            self.assertFalse(self._local(auto_exit=True, conflict_suggestion=True, from_commit=selected,
                                         from_number=99, skip_directory_pattern=r'^skip/'))
        snapshot, = self.snapshots
        self.assertEqual(selected, snapshot.sha)
        self.assertEqual(self.root, snapshot.head)
        self.assertEqual([PATH], [item.patch.old_path for item in snapshot.files])
        self.assertEqual({10500}, {candidate.number for candidate in self.candidates})

    def test_manual_git_am_preserves_session_and_skips_on_empty_index(self):
        _, self.base = self.stack()
        self.head = self.finish_patch()
        self.series = [self.head]
        calls = []

        def prompt(message):
            calls.append(message)
            self.assertTrue(os.path.exists(os.path.join(self.target, '.git', 'rebase-apply')))

        self.assertTrue(self._sastre(self._local, auto_exit=False, conflict_suggestion=True,
                                     input_func=prompt))
        self.assertEqual(1, len(calls))
        self.assertEqual(self.root, self.target_head())
        self.assertFalse(self.github.calls)
        self.assertEqual(['pending', 'success'], [state for state, _ in self.statuses])

    def test_reject_keeps_worktree_changes_and_records_pre_apply_snapshot(self):
        _, self.base = self.stack()
        write(self.upstream, OTHER, 'partial diff succeeded\n')
        self.head = self.finish_patch()
        before = read(self.target, PATH)

        def stop_after_prompt(message):
            self.assertIn('rejected', message)
            self.assertTrue(os.path.isfile(os.path.join(self.target, PATH + '.rej')))
            self.assertEqual(b'partial diff succeeded\n', read(self.target, OTHER))
            raise local.LocalApplyError('Manual resolution stopped')

        with replace(suggestions.ConflictSuggestions, report=lambda conflict: self.capture_report(conflict)):
            self.assertFalse(self._local(as_diff=True, reject=True, conflict_suggestion=True,
                                         input_func=stop_after_prompt))
        snapshot, = self.snapshots
        item, = snapshot.files
        self.assertEqual(before, item.target)
        self.assertEqual(PATH, item.patch.old_path)
        self.assertEqual([10500], [candidate.number for candidate in self.candidates])
        self.assertEqual(b'partial diff succeeded\n', read(self.target, OTHER))
        self.assertTrue(os.path.isfile(os.path.join(self.target, PATH + '.rej')))
        self.assertEqual(self.root, self.target_head())

    def target_head(self):
        return git(self.target, 'rev-parse', 'HEAD').strip().decode('ascii')

    def test_github_failure_does_not_change_original_git_error_or_cli_exit(self):
        from apply_pr import version
        _, self.base = self.stack()
        self.head = self.finish_patch()
        self.series = [self.head]

        self.github.error = Timeout()
        with replace(version, check_version=lambda: None), replace(
                fabfile, mark_to_deploy=self.mark_to_deploy,
                mark_deploy_status=self.mark_deploy_status,
                export_patches_from_github=self.export_patches_from_github):
            result = self._sastre(CliRunner().invoke, cli=cli.sastre, args=[
                'deploy', '--pr', '10600', '--src', self.tmp, '--local', '--environ', 'test',
                '--auto-exit', 'true', '--exit-code-failure', '--conflict-suggestion',
            ])
        self.assertEqual(1, result.exit_code)
        self.assertIn('Analyzing pull request dependencies', result.output)
        self.assertEqual(['pending', 'error'], [state for state, _ in self.statuses])
        self.assertIn('patch failed', self.statuses[-1][1]['description'])
        self.assertEqual(self.root, self.target_head())

    def _sudo(self, command, **options):
        result = subprocess.Popen(['/bin/sh', '-c', command], cwd=self.target,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = result.communicate()[0]
        self.remote_commands.append((command, len(output)))
        return RemoteResult(output.decode('utf-8'), result.returncode)

    def _remote(self, **kwargs):
        kwargs.setdefault('skip_upload', True)
        with replace(fabfile, sudo=self._sudo, mark_to_deploy=self.mark_to_deploy,
                     mark_deploy_status=self.mark_deploy_status):
            return fabfile.apply_pr('10600', src=self.tmp, **kwargs)

    def _oversized_am(self, remote, old_git=False):
        self.stack()
        write(self.upstream, 'large.txt', b'x' * (suggestions.MAX_PATCH_BYTES + 1) + b'\n')
        self.series = [self.finish_patch()]
        if remote:
            self.write_patches(os.path.join(self.target, 'patches', '10600'))
        commands = []
        original_errors = []
        capture = suggestions.ConflictSuggestions.capture_am

        def capture_am(conflict, checkout, output):
            original_errors.append(output.strip())
            execute = checkout.execute

            def record(args, **kwargs):
                if old_git and '--show-current-patch=raw' in args:
                    return 129, b'unknown option'
                if old_git and any(arg.endswith('/rebase-apply/0001') for arg in args):
                    # Exercise the decoded state patch limit independently of
                    # the numbered mail, even when Git cannot show the raw mail.
                    return 3, b''
                code, data = execute(args, **kwargs)
                commands.append((args, len(data)))
                return code, data

            checkout.execute = record
            capture(conflict, checkout, output)

        with replace(suggestions.ConflictSuggestions, capture_am=capture_am,
                     report=lambda conflict: self.capture_report(conflict)):
            deploy = self._remote if remote else self._local
            self.assertFalse(deploy(auto_exit=True, conflict_suggestion=True))
        self.assertIn('file size limit reached', self.notices)
        self.assertFalse(self.snapshots)
        self.assertFalse(self.github.calls)
        self.assertEqual(self.root, self.target_head())
        self.assertFalse(os.path.exists(os.path.join(self.target, '.git', 'rebase-apply')))
        self.assertEqual(['pending', 'error'], [state for state, _ in self.statuses])
        self.assertIn(PATH, original_errors[0])
        self.assertEqual(original_errors[0], self.statuses[-1][1]['description'].strip())
        self.assertTrue(commands)
        self.assertFalse(any('--check' in args or '--show-current-patch=raw' in args
                             for args, _ in commands))
        self.assertLess(sum(size for _, size in commands), 4096)
        if remote:
            self.assertIn('git am --abort', [command for command, _ in self.remote_commands])
            self.assertLess(sum(size for _, size in self.remote_commands), 8192)

    def test_oversized_am_local_preserves_error_and_abort(self):
        self._oversized_am(remote=False)

    def test_oversized_am_remote_does_not_transfer_patch(self):
        self._oversized_am(remote=True)

    def test_oversized_am_on_git_without_show_current_patch(self):
        self._oversized_am(remote=False, old_git=True)

    def test_oversized_diff_skips_checks_including_before_reject(self):
        path = os.path.join(self.tmp, 'large.diff')
        write(self.tmp, 'large.diff', b'x' * (suggestions.MAX_PATCH_BYTES + 1))
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                message = 'error: patch failed: f:1'
                snapshot, notices = conflict.before_reject(checkout, path)
                self.assertIsNone(snapshot)
                self.assertIn('file size limit reached', notices)
                conflict.capture_diff(checkout, message, path)
                self.assertIn('file size limit reached', conflict.notices)
                self.assertFalse(conflict.snapshots)
        self.assertFalse(any('--check' in command for command, _ in self.remote_commands))
        self.assertLess(sum(size for _, size in self.remote_commands), 1024)

    def test_verbose_check_output_is_bounded_before_transport(self):
        # Git truncates individual errors, but prints one per rejected hunk.
        lines = ['row {}\n'.format(number) for number in range(600)]
        lines[1::4] = ['x' * 900 + '\n'] * 150
        base = self.changes(''.join(lines), 'Many long lines')
        lines[1::4] = ['changed\n'] * 150
        head = self.changes(''.join(lines), 'Original PR')
        write(self.tmp, 'verbose.diff', self.diff(base, head, context=1))
        path = os.path.join(self.tmp, 'verbose.diff')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                snapshot, notices = conflict.before_reject(checkout, path)
                self.assertIsNone(snapshot)
                self.assertIn('diagnostic output limit reached', notices)
                self.assertFalse(checkout.reverse_check(path))
        for command, size in self.remote_commands:
            # Include the base64 and status envelope in the wire size.
            self.assertLess(size, suggestions.MAX_DIAGNOSTIC_BYTES * 1.5)
            if '--reverse' in command:
                self.assertLess(size, 128)
        self.assertEqual(b'', git(self.target, 'status', '--porcelain'))

    def test_localized_failures_use_the_same_probe_locally_and_over_ssh(self):
        _, base = self.stack()
        head = self.finish_patch()
        write(self.tmp, 'fail.diff', self.diff(base, head))
        write(self.tmp, 'fail.patch', git(self.upstream, 'format-patch', '-1', '--stdout', head))
        path = os.path.join(self.tmp, 'fail.diff')
        result = local._run_git(self.target, ['am', os.path.join(self.tmp, 'fail.patch')], check=False)
        self.assertTrue(result.failed)
        self.addCleanup(git, self.target, 'am', '--abort')
        # Exercise the actual Git probes even on CI hosts without translations.
        messages = ('error: el pedaç ha fallat: {}:2',
                    'error: el parche falló: {}:2',
                    'error: patch failed: {}:2')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                for message in messages:
                    conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                    output = message.format(PATH)
                    conflict.capture_am(checkout, output)
                    conflict.capture_diff(checkout, output, path)
                    before = conflict.before_reject(checkout, path)
                    conflict.capture_diff(checkout, output, path, before)
                    self.assertTrue(conflict.conflict)
                    self.assertEqual(3, len(conflict.snapshots), conflict.notices)
                    self.assertEqual(head, conflict.snapshots[0].sha)
                    for snapshot in conflict.snapshots:
                        item, = snapshot.files
                        self.assertEqual(PATH, item.patch.old_path)
                        self.assertEqual([2], [hunk.start for hunk in item.hunks])
                        self.assertEqual(BASE.encode('utf-8'), item.target)

    def test_remote_git_am_captures_before_abort(self):
        _, dep = self.stack()
        self.series = [self.finish_patch()]
        self.write_patches(os.path.join(self.target, 'patches', '10600'))
        write(self.target, OTHER, 'unrelated local edit\n')
        self.github.before_query = lambda: self.assertFalse(
            os.path.exists(os.path.join(self.target, '.git', 'rebase-apply'))
        )
        self.assertFalse(self._sastre(self._remote, conflict_suggestion=True, auto_exit=True))
        self.assertEqual(self.root, self.target_head())
        self.assertEqual([10500], [candidate.number for candidate in self.candidates])
        self.assertIn('patch failed', self.statuses[-1][1]['description'])
        checks = [cmd for cmd, _ in self.remote_commands if '--check' in cmd]
        self.assertEqual(2, len(checks))
        self.assertTrue(all('--cached' in cmd for cmd in checks))
        self.assertEqual(b'unrelated local edit\n', read(self.target, OTHER))

    def _replacement_mail(self):
        self.changes('before\n', 'Base of replacement')
        head = self.changes('after\n', 'Replace before with after')
        write(self.tmp, 'replace.patch', git(self.upstream, 'format-patch', '-1', '--stdout', head))
        write(self.target, PATH, 'before\n')
        commit(self.target, 'Target before replacement')
        return os.path.join(self.tmp, 'replace.patch')

    def test_am_mismatch_preserves_error_and_aborts_locally_and_over_ssh(self):
        mail = self._replacement_mail()
        write(self.target, PATH, 'after\n')
        head = self.target_head()
        # Exercise the applier directly, after local preflight. Compare against
        # the complete error from the same deployment without diagnostics.
        calls = []
        with replace(local, local_checkout=calls.append):
            with self.assertRaises(local.LocalApplyError) as original:
                local._apply_patches(self.target, [mail], auto_exit=True)
        self.assertFalse(calls)
        self.assertIn(PATH, as_text(original.exception))
        for remote in (False, True):
            conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
            if remote:
                applier = fabfile.GitApplier([mail], conflict)
                applier.auto_exit = True
                with replace(fabfile, sudo=self._sudo), self.assertRaises(fabfile.GitHubException) as error:
                    applier.run()
                self.assertIn('git am --abort', [cmd for cmd, _ in self.remote_commands])
            else:
                with self.assertRaises(local.LocalApplyError) as error:
                    local._apply_patches(self.target, [mail], auto_exit=True, suggestions=conflict)
            self.assertEqual(as_text(original.exception), as_text(error.exception).strip())
            self.assertEqual(head, self.target_head())
            self.assertEqual(b'before\n', git(self.target, 'show', ':' + PATH))
            self.assertEqual(b'after\n', read(self.target, PATH))
            self.assertFalse(os.path.exists(os.path.join(self.target, '.git', 'rebase-apply')))
            self.assertTrue(conflict.conflict)
            self.assertFalse(conflict.snapshots)
            self.assertTrue(any('worktree' in msg and 'index' in msg
                                for msg in conflict.notices | conflict.observations))
            self.assertFalse(any('already applied' in msg for msg in conflict.observations))
            self.assertEqual([], self.analyze(conflict))
            self.assertFalse(self.github.calls)

    def test_local_am_timeout_kills_clean_filter_and_preserves_original_error(self):
        mail = self._replacement_mail()
        write(self.target, '.gitattributes', '*.py filter=slow\n')
        commit(self.target, 'Set filter attribute')
        head = self.target_head()
        write(self.target, PATH, 'after\n')
        marker = shlex_quote(os.path.join(self.tmp, 'filter.pid'))
        # The real git am and abort use a fast filter. Only the diagnostic's
        # Git environment triggers the hanging worktree comparison.
        git(self.target, 'config', 'filter.slow.clean',
            'if [ "$GIT_OPTIONAL_LOCKS" = 0 ]; then '
            'sleep 5 & echo $! > {}; wait; else cat; fi'.format(marker))
        with self.assertRaises(local.LocalApplyError) as original:
            local._apply_patches(self.target, [mail], auto_exit=True)

        conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
        with replace(suggestions, CAPTURE_SECONDS=0.8):
            with self.assertRaises(local.LocalApplyError) as raised:
                local._apply_patches(self.target, [mail], auto_exit=True, suggestions=conflict)

        self.assertIn(CAPTURE_TIMEOUT, conflict.notices)
        self.assertEqual(as_text(original.exception), as_text(raised.exception))
        self.assertEqual(head, self.target_head())
        self.assertFalse(os.path.exists(os.path.join(self.target, '.git', 'rebase-apply')))
        self.assert_process_stopped(int(read(self.tmp, 'filter.pid')))

    def assert_process_stopped(self, pid):
        # A killed orphan can briefly be a zombie until its new parent reaps it.
        process = subprocess.Popen(['ps', '-o', 'stat=', '-p', str(pid)],
                                   stdout=subprocess.PIPE)
        state = process.communicate()[0].strip()
        self.assertTrue(not state or state.startswith(b'Z'), state)

    def test_remote_apply_timeout_terminates_command_and_restores_stash(self):
        _, self.base = self.stack()
        self.head = self.finish_patch()
        write(self.target, 'patches/10600/10600.diff', self.diff(self.base, self.head))
        write(self.target, PATH, DEP_2)
        marker = shlex_quote(os.path.join(self.tmp, 'remote.pid'))
        commands = []

        def execute(pipeline, sudo_user, wire_limit, remaining):
            commands.append(pipeline)
            # Delay the reverse probe inside the remote watchdog.
            pipeline = pipeline.replace('env LC_ALL=C', 'sleep 5 & echo $! > {}; wait; env LC_ALL=C'
                                        .format(marker))
            return self._diagnostic_command(pipeline, sudo_user, wire_limit, remaining)

        self.assertFalse(self._remote(as_diff=True))
        original_error = self.statuses[-1][1]['description']
        self.statuses[:] = []
        with replace(suggestions, CAPTURE_SECONDS=0.8,
                     present=lambda candidates, notices, observations: self.notices.update(notices)), replace(
                fabfile, _run_diagnostic=execute):
            self.assertFalse(self._remote(as_diff=True, conflict_suggestion=True))

        self.assertIn(CAPTURE_TIMEOUT, self.notices)
        self.assertEqual(['pending', 'error'], [state for state, _ in self.statuses])
        self.assertEqual(original_error, self.statuses[-1][1]['description'])
        self.assertEqual(DEP_2.encode('utf-8'), read(self.target, PATH))
        self.assertEqual(b'', git(self.target, 'stash', 'list'))
        self.assertTrue(any('--reverse' in command for command in commands))
        self.assertFalse(self.github.calls)
        self.assert_process_stopped(int(read(self.tmp, 'remote.pid')))

    def test_preliminary_reject_timeout_preserves_successful_manual_resolution(self):
        _, self.base = self.stack()
        write(self.upstream, OTHER, 'partial diff succeeded\n')
        self.head = self.finish_patch()
        checkout = suggestions.local_checkout
        original_capture = suggestions.ConflictSuggestions.before_reject
        notices = []

        def slow_capture(conflict, diagnostic, path):
            diagnostic.check = lambda path: diagnostic.execute(['sh', '-c', 'exec sleep 5'])
            snapshot, warnings = original_capture(conflict, diagnostic, path)
            notices.extend(warnings)
            return snapshot, warnings

        def resolve(message):
            self.assertIn('rejected', message)
            os.unlink(os.path.join(self.target, PATH + '.rej'))
            write(self.target, PATH, 'manually resolved\n')

        with replace(suggestions, CAPTURE_SECONDS=0.3), replace(
                suggestions.ConflictSuggestions, before_reject=slow_capture,
                report=lambda conflict: self.fail('unexpected dependency report')):
            self.assertTrue(self._sastre(self._local, as_diff=True, reject=True,
                                         conflict_suggestion=True, input_func=resolve))
        self.assertEqual([CAPTURE_TIMEOUT], notices)
        self.assertEqual(b'manually resolved\n', read(self.target, PATH))
        self.assertEqual(b'partial diff succeeded\n', read(self.target, OTHER))
        self.assertFalse(self.github.calls)
        self.assertEqual(['pending', 'success'], [state for state, _ in self.statuses])

    def test_apply_checks_use_worktree_and_cached_checks_use_index(self):
        mail = self._replacement_mail()
        write(self.target, PATH, 'after\n')
        index = read(self.target, '.git/index')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                self.assertFalse(checkout.reverse_check(mail, cached=True))
                _, checked = checkout.check(mail, cached=True)
                self.assertFalse(suggestions.failed_hunks(as_text(checked)))
                self.assertTrue(checkout.reverse_check(mail))
                _, checked = checkout.check(mail)
                self.assertIn(PATH, suggestions.failed_hunks(as_text(checked)))
                conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                conflict.capture_diff(checkout, as_text(checked), mail)
                self.assertTrue(any('already applied' in msg for msg in conflict.observations))
        self.assertEqual(index, read(self.target, '.git/index'))
        self.assertEqual(b'after\n', read(self.target, PATH))

    def test_cached_probes_do_not_restore_missing_worktree_files(self):
        mail = self._replacement_mail()
        filename = os.path.join(self.target, PATH)
        os.unlink(filename)
        index = read(self.target, '.git/index')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                checkout.check(mail, cached=True)
                checkout.reverse_check(mail, cached=True)
                self.assertFalse(os.path.exists(filename))
                self.assertEqual(index, read(self.target, '.git/index'))

    def test_am_reverse_check_recognizes_a_really_applied_patch(self):
        mail = self._replacement_mail()
        git(self.target, 'am', mail)
        result = local._run_git(self.target, ['am', mail], check=False)
        self.assertTrue(result.failed)
        self.addCleanup(git, self.target, 'am', '--abort')
        index = read(self.target, '.git/index')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                conflict.capture_am(checkout, result.output)
                self.assertTrue(any('already applied' in msg for msg in conflict.observations))
                self.assertFalse(conflict.snapshots)
        self.assertEqual(index, read(self.target, '.git/index'))
        self.assertEqual(b'after\n', read(self.target, PATH))

    def test_am_deletion_of_untracked_file_is_an_index_mismatch(self):
        git(self.target, 'rm', '--cached', '--', PATH)
        git(self.target, 'commit', '-qm', 'Keep file only in worktree')
        self._check_deletion_mismatch(self._deletion_mail(PATH))
        self.assertEqual(BASE.encode('utf-8'), read(self.target, PATH))

    def _delete_file(self, name):
        if not os.path.exists(os.path.join(self.upstream, name)):
            write(self.upstream, name, 'removed\n')
            git(self.upstream, '--literal-pathspecs', 'add', '-f', '--', name)
            commit(self.upstream, 'Add data')
        os.unlink(os.path.join(self.upstream, name))
        return commit(self.upstream, 'Delete data')

    def _deletion_mail(self, name):
        head = self._delete_file(name)
        write(self.tmp, 'delete.patch', git(self.upstream, 'format-patch', '-1', '--stdout', head))
        return os.path.join(self.tmp, 'delete.patch')

    def _check_deletion_mismatch(self, mail):
        head = self.target_head()
        entries = git(self.target, 'ls-files', '-s', '-z')
        result = local._run_git(self.target, ['am', mail], check=False)
        self.assertTrue(result.failed)
        index = read(self.target, '.git/index')
        try:
            with replace(fabfile, sudo=self._sudo):
                for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                    self.assertTrue(checkout.reverse_check(mail, cached=True))
                    conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                    conflict.capture_am(checkout, result.output)
                    self.assertTrue(conflict.conflict)
                    self.assertTrue(any('worktree' in msg for msg in conflict.notices))
                    self.assertFalse(conflict.snapshots)
                    self.assertFalse(conflict.observations)
                    self.assertEqual(index, read(self.target, '.git/index'))
        finally:
            git(self.target, 'am', '--abort')
        self.assertEqual(head, self.target_head())
        self.assertEqual(entries, git(self.target, 'ls-files', '-s', '-z'))
        self.assertFalse(os.path.exists(os.path.join(self.target, '.git', 'rebase-apply')))

    def test_am_deletion_of_ignored_file_preserves_error_and_checkout(self):
        write(self.target, '.gitignore', 'patches/\ndata\n')
        commit(self.target, 'Ignore data')
        write(self.target, 'data', 'client data\n')
        self.assertEqual(b'', git(self.target, 'status', '--porcelain', '-uall'))
        self.series = [self._delete_file('data')]
        self.write_patches(os.path.join(self.target, 'patches', '10600'))
        head = self.target_head()
        index = git(self.target, 'ls-files', '-s', '-z')
        calls = []
        with replace(local, local_checkout=calls.append, ConflictSuggestions=lambda *a: calls.append(a)):
            self.assertFalse(self._local(auto_exit=True))
        self.assertFalse(calls)
        original = self.statuses[-1][1]['description'].strip()
        self.assertIn('data', original)
        with replace(suggestions.ConflictSuggestions, report=lambda conflict: self.capture_report(conflict)):
            for deploy in (self._local, self._remote):
                self.assertFalse(deploy(auto_exit=True, conflict_suggestion=True))
                self.assertEqual(original, self.statuses[-1][1]['description'].strip())
                self.assertTrue(any('worktree' in msg and 'index' in msg for msg in self.notices))
                self.assertFalse(self.observations)
                self.assertFalse(self.candidates)
                self.assertFalse(self.github.calls)
                self.assertEqual(head, self.target_head())
                self.assertEqual(index, git(self.target, 'ls-files', '-s', '-z'))
                self.assertFalse(os.path.exists(os.path.join(self.target, '.git', 'rebase-apply')))
        self.assertIn('git am --abort', [cmd for cmd, _ in self.remote_commands])
        self.assertEqual(b'client data\n', read(self.target, 'data'))

    def test_am_deletion_inside_ignored_directory(self):
        name = 'patches/subdirectory/data'
        write(self.target, name, 'ignored content\n')
        self._check_deletion_mismatch(self._deletion_mail(name))
        self.assertEqual(b'ignored content\n', read(self.target, name))

    def test_am_deletion_replaced_by_directory(self):
        write(self.target, 'data/nested/file', 'local content\n')
        self._check_deletion_mismatch(self._deletion_mail('data'))
        self.assertEqual(b'local content\n', read(self.target, 'data/nested/file'))

    def test_am_deletion_replaced_by_dangling_symlink(self):
        name = 'patches/link'
        os.mkdir(os.path.join(self.target, 'patches'))
        os.symlink('missing', os.path.join(self.target, name))
        self._check_deletion_mismatch(self._deletion_mail(name))
        self.assertEqual('missing', os.readlink(os.path.join(self.target, name)))

    def test_am_deletion_below_symlink_does_not_follow_parent(self):
        os.symlink(self.tmp, os.path.join(self.target, 'linked'))
        self._check_deletion_mismatch(self._deletion_mail('linked/absent'))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'absent')))

    def test_am_unverifiable_path_is_not_treated_as_absent(self):
        # Git can store a name longer than a worktree component allows.
        name = 'x' * (os.pathconf(self.target, str('PC_NAME_MAX')) + 1)
        blob = git(self.upstream, 'rev-parse', 'HEAD:' + PATH).strip().decode('ascii')
        git(self.upstream, 'update-index', '--add', '--cacheinfo', '100644', blob, name)
        git(self.upstream, 'commit', '-qm', 'Long name in index')
        git(self.upstream, 'update-index', '--force-remove', '--', name)
        git(self.upstream, 'commit', '-qm', 'Remove long name')
        write(self.tmp, 'long.patch', git(self.upstream, 'format-patch', '-1', '--stdout'))
        self._check_deletion_mismatch(os.path.join(self.tmp, 'long.patch'))

    def test_am_deletion_of_absent_file_reverses_cleanly(self):
        mail = self._deletion_mail('missing/subdir/file')
        result = local._run_git(self.target, ['am', mail], check=False)
        self.assertTrue(result.failed)
        self.addCleanup(git, self.target, 'am', '--abort')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                conflict.capture_am(checkout, result.output)
                self.assertFalse(conflict.notices)
                self.assertTrue(any('already applied' in msg for msg in conflict.observations))
        self.assertFalse(os.path.exists(os.path.join(self.target, 'missing')))

    def test_am_cannot_confirm_assume_unchanged_path(self):
        mail = self._replacement_mail()
        git(self.target, 'am', mail)
        git(self.target, 'update-index', '--assume-unchanged', '--', PATH)
        write(self.target, PATH, 'local change hidden from git diff\n')
        result = local._run_git(self.target, ['am', mail], check=False)
        self.assertTrue(result.failed)
        self.addCleanup(git, self.target, 'am', '--abort')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                self.assertTrue(checkout.reverse_check(mail, cached=True))
                conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                conflict.capture_am(checkout, result.output)
                self.assertTrue(any('index' in msg for msg in conflict.notices))
                self.assertFalse(conflict.observations)
                self.assertFalse(conflict.snapshots)

    def test_am_checks_both_rename_paths_as_literal_unique_arguments(self):
        old = ':(exclude)old [*]?.txt'
        new = "--new 'file' [ab]*?.txt"
        data = 'file to rename\n'
        write(self.upstream, old, data)
        base = commit(self.upstream, 'Add old path')
        os.rename(os.path.join(self.upstream, old), os.path.join(self.upstream, new))
        head = self.finish_patch(BASE)
        diff = git(self.upstream, 'diff', '-M', base, head)
        self.assertIn(b'rename from ', diff)
        write(self.target, new, data)
        write(self.target, PATH, BASE.replace('return 1', 'return 2'))
        commit(self.target, 'Applied contents')
        write(self.target, OTHER, 'Unrelated unstaged change\n')
        write(self.target, "--new 'file' ax.txt", 'Unrelated glob match\n')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                calls = []
                execute = checkout.execute

                def record(args, **kwargs):
                    calls.append(args)
                    return execute(args, **kwargs)

                checkout.execute = record
                self.assertEqual(set(), checkout.am_unmerged_paths(diff))
                index_query, = [args for args in calls if 'ls-files' in args]
                self.assertIn('--literal-pathspecs', index_query)
                self.assertEqual(sorted([old, new, PATH]), index_query[index_query.index('--') + 1:])
                self.assertFalse(any('status' in args for args in calls))
                write(self.target, old, 'Still here\n')
                with self.assertRaises(suggestions.UnreliableAnalysis):
                    checkout.am_unmerged_paths(diff)
                os.unlink(os.path.join(self.target, old))
                write(self.target, new, 'Changed locally\n')
                with self.assertRaises(suggestions.UnreliableAnalysis):
                    checkout.am_unmerged_paths(diff)
                write(self.target, new, data)

    def _check_am_path_limit(self, count, width):
        for i in range(count):
            write(self.upstream, 'new-{:03d}-'.format(i) + 'x' * width, 'data\n')
        head = commit(self.upstream, 'Many new paths')
        write(self.tmp, 'many.patch', git(self.upstream, 'format-patch', '-1', '--stdout', head))
        mail = os.path.join(self.tmp, 'many.patch')
        git(self.target, 'am', mail)
        result = local._run_git(self.target, ['am', mail], check=False)
        self.assertTrue(result.failed)
        self.addCleanup(git, self.target, 'am', '--abort')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                conflict.capture_am(checkout, result.output)
                self.assertIn('patch path limit reached', conflict.notices)
                self.assertFalse(conflict.observations)
                self.assertFalse(conflict.snapshots)
        self.assertFalse(any('new-000-' in cmd or '--check' in cmd for cmd, _ in self.remote_commands))

    def test_am_skips_all_checks_if_there_are_too_many_paths(self):
        self._check_am_path_limit(suggestions.MAX_AM_PATHS + 1, 1)

    def test_am_bounds_total_path_bytes_before_sending_commands(self):
        self._check_am_path_limit(80, 215)

    def test_am_conflict_ignores_more_than_64_kib_of_unrelated_status(self):
        self.stack()
        head = self.finish_patch()
        write(self.tmp, 'change.patch', git(self.upstream, 'format-patch', '-1', '--stdout', head))
        for i in range(310):
            name = 'unrelated-{:03d}-'.format(i) + 'x' * 215
            write(self.target, name, 'noise\n')
        status = git(self.target, 'status', '--porcelain=v1', '-z', '--untracked-files=all')
        self.assertGreater(len(status), suggestions.MAX_DIAGNOSTIC_BYTES)
        mail = os.path.join(self.tmp, 'change.patch')
        result = local._run_git(self.target, ['am', mail], check=False)
        self.assertTrue(result.failed)
        self.addCleanup(git, self.target, 'am', '--abort')
        index = read(self.target, '.git/index')
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                conflict.capture_am(checkout, result.output)
                self.assertEqual([10500], [pr.number for pr in self.analyze(conflict)], conflict.notices)
                self.assertEqual(index, read(self.target, '.git/index'))
        self.assertLess(sum(size for _, size in self.remote_commands), 8192)
        self.assertEqual(b'noise\n', read(self.target, name))

    def test_three_way_am_uses_unmerged_paths_and_head_without_apply_checks(self):
        mail = self._replacement_mail()
        write(self.target, PATH, 'other\n')
        commit(self.target, 'Conflicting target')
        result = local._run_git(self.target, ['am', '--3way', mail], check=False)
        self.assertTrue(result.failed)
        self.addCleanup(git, self.target, 'am', '--abort')
        self.assertTrue(git(self.target, 'ls-files', '-u'))
        index, markers = read(self.target, '.git/index'), read(self.target, PATH)
        with replace(fabfile, sudo=self._sudo):
            for checkout in (suggestions.local_checkout(self.target), fabfile._diagnostic_checkout('erp')):
                for output in (result.output, 'CONFLICTE (contingut)'):
                    conflict = suggestions.ConflictSuggestions('gisce', 'erp', 10600)
                    conflict.capture_am(checkout, output)
                    snapshot, = conflict.snapshots
                    item, = snapshot.files
                    self.assertEqual(PATH, item.patch.old_path)
                    self.assertEqual(b'other\n', item.target)
                    self.assertFalse(conflict.observations)
        self.assertFalse(any('--check' in cmd for cmd, _ in self.remote_commands))
        self.assertEqual(index, read(self.target, '.git/index'))
        self.assertEqual(markers, read(self.target, PATH))

    def test_remote_flag_disabled_skips_diagnostics_for_both_deployment_modes(self):
        _, self.base = self.stack()
        self.head = self.finish_patch()
        self.series = [self.head]
        self.write_patches(os.path.join(self.target, 'patches', '10600'))
        write(self.target, 'patches/10600/10600.diff', self.diff(self.base, self.head))
        self.assertFalse(self._remote(auto_exit=True))
        self.assertFalse(self._remote(as_diff=True))
        commands = [command for command, _ in self.remote_commands]
        self.assertIn('git am --abort', commands)
        self.assertIn('git apply patches/10600/10600.diff', commands)
        self.assertFalse(any('SASTRE-READ' in command or 'LC_ALL=' in command
                             for command in commands))
        self.assertEqual(self.root, self.target_head())
        self.assertFalse(self.github.calls)

    def test_remote_as_diff_captures_stashed_checkout_and_queries_after_stash_pop(self):
        _, self.base = self.stack()
        self.head = self.finish_patch()
        write(self.target, 'patches/10600/10600.diff', self.diff(self.base, self.head))
        write(self.target, PATH, DEP_2)

        def after_stash_pop():
            self.assertEqual(DEP_2.encode('utf-8'), read(self.target, PATH))
            self.assertEqual(b'', git(self.target, 'stash', 'list'))

        self.github.before_query = after_stash_pop

        def export(*args, **kwargs):
            kwargs['suggestions'].diff_refs = kwargs['suggestions'].pull_refs
            return None, None

        # The coordinated workflow has a local export, but the transport is
        # exercised against the actual uploaded bytes already in the checkout.
        with replace(fabfile, export_diff_from_github=export, upload_diff=lambda *a, **k: None):
            self.assertFalse(self._sastre(self._remote, skip_upload=False, as_diff=True,
                                          conflict_suggestion=True))
        self.assertEqual([10500], [candidate.number for candidate in self.candidates])
        after_stash_pop()
        self.assertEqual(['pending', 'error'], [state for state, _ in self.statuses])

class RemoteResult(type('')):
    def __new__(cls, data, code):
        if not isinstance(data, type('')):
            data = data.decode('utf-8')
        result = type('').__new__(cls, data)
        result.failed = code != 0
        result.return_code = code
        return result


class CaptureDeadlineTest(unittest.TestCase):
    def test_commands_share_one_deadline_including_wait_after_stdout_closes(self):
        checkout = suggestions.local_checkout(tempfile.gettempdir())
        with replace(suggestions, CAPTURE_SECONDS=0.6):
            self.assertEqual((0, b'first'), checkout.execute(
                ['sh', '-c', 'sleep 0.35; printf first']
            ))
            with self.assertRaises(suggestions.UnreliableAnalysis) as raised:
                # This command can finish within 0.6 seconds in isolation.
                # It closes stdout before it exits to exercise process waiting.
                checkout.execute(['sh', '-c', 'exec >/dev/null 2>&1; exec sleep 0.35'])
            self.assertEqual(CAPTURE_TIMEOUT, as_text(raised.exception))

    def test_ssh_client_deadline_bounds_stalled_exec_acknowledgement(self):
        started = threading.Event()
        release = threading.Event()
        closed = threading.Event()

        class Channel(object):
            def set_combine_stderr(self, value):
                pass

            def exec_command(self, command):
                started.set()
                release.wait(5)

            def shutdown_write(self):
                pass

            def close(self):
                closed.set()

        class Transport(object):
            def open_session(self, timeout):
                return Channel()

        class Client(object):
            def get_transport(self):
                return Transport()

        host = fabfile.normalize_to_string('example.test')
        with fabfile.settings(host_string=host), replace(
                fabfile, connections={host: Client()}, USE_SUDO=False), replace(
                suggestions, CAPTURE_SECONDS=0.25):
            checkout = fabfile._diagnostic_checkout('erp')
            try:
                with self.assertRaises(suggestions.UnreliableAnalysis) as raised:
                    checkout.git('rev-parse', 'HEAD')
                self.assertEqual(CAPTURE_TIMEOUT, as_text(raised.exception))
                self.assertTrue(started.is_set())
                self.assertFalse(closed.is_set())
            finally:
                release.set()
                self.assertTrue(closed.wait(1))

    def test_remote_capture_skips_commands_without_timeout(self):
        def execute(pipeline, sudo_user, wire_limit, remaining):
            command = fabfile._timed_remote_command('sh -c ' + shlex_quote(pipeline), remaining)
            process = subprocess.Popen(
                ['/bin/sh', '-c', 'PATH=/nonexistent; ' + command],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            data = process.communicate()[0]
            return process.returncode, data

        with replace(fabfile, _run_diagnostic=execute):
            with self.assertRaises(suggestions.UnreliableAnalysis) as raised:
                fabfile._diagnostic_checkout('erp').execute(['/bin/echo', 'unexpected command'])
        self.assertIn('remote diagnostic timeout support is unavailable', as_text(raised.exception))


class RequestBudgetTest(unittest.TestCase):
    def test_http_budget_stops_additional_rest_and_graphql_requests(self):
        with replace(suggestions, MAX_REQUESTS=2, _clock=lambda: 0), replace(
                suggestions.GHAPIRequester, __init__=lambda *args: None,
                _request=lambda *args: 'REST', _graphql_request=lambda *args: 'GraphQL'):
            budget = suggestions.RequestBudget()
            github = suggestions.BudgetedRequester('gisce', 'erp', budget)
            self.assertEqual('REST', github._request('one'))
            self.assertEqual('GraphQL', github._graphql_request('two'))
            with self.assertRaises(suggestions.BudgetExhausted):
                github._request('pagination')

    def test_deadline_stops_new_requests(self):
        tick = [0]
        with replace(suggestions, _clock=lambda: tick[0]):
            budget = suggestions.RequestBudget()
            budget.request()
            tick[0] = suggestions.MAX_SECONDS
            with self.assertRaises(suggestions.BudgetExhausted):
                budget.request()
