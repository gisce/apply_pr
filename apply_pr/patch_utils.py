# -*- coding: utf-8 -*-
from __future__ import unicode_literals

import re
import shlex
from collections import namedtuple

import six


_GIT_ESCAPES = dict(zip(
    (b'a', b'b', b't', b'n', b'v', b'f', b'r', b'\\', b'"'),
    (b'\a', b'\b', b'\t', b'\n', b'\v', b'\f', b'\r', b'\\', b'"'),
))
_QUOTED_PATH = br'"(?:[^"\\]|\\.)*"'
_HUNK = re.compile(br'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
_INDEX = re.compile(br'^index ([0-9a-f]+)\.\.([0-9a-f]+)(?: (\d+))?$')
_MAIL_SHA = re.compile(br'\AFrom ([a-f0-9]{40}) ')

Hunk = namedtuple('Hunk', 'number start old new removed')
FilePatch = namedtuple('FilePatch', 'old_path new_path old_blob new_blob regular hunks')


def git_path(raw, prefixed=False):
    """Decode Git's C-quoted UTF-8 paths, including octal byte escapes."""
    raw = raw.rstrip(b'\t')
    if raw == b'/dev/null':
        return None
    if raw.startswith(b'"') and raw.endswith(b'"'):
        def unescape(match):
            value = match.group(1)
            if len(value) == 3:
                return bytes(bytearray([int(value, 8)]))
            return _GIT_ESCAPES[value]

        raw = re.sub(br'\\([0-7]{3}|.)', unescape, raw[1:-1])
    if prefixed and raw.startswith((b'a/', b'b/')):
        raw = raw[2:]
    return raw.decode('utf-8')


def _section_headers(section):
    lines = section.split(b'\n')
    first = lines[0][len(b'diff --git '):]
    quoted = re.match(br'^(' + _QUOTED_PATH + br'|a/.*?) (' +
                      _QUOTED_PATH + br'|b/.*)$', first)
    paths = [None, None]
    if quoted:
        paths = [git_path(path, prefixed=True) for path in quoted.groups()]
    # Git leaves spaces unquoted. For mode-only changes the two paths agree.
    for boundary in re.finditer(br' b/', first):
        if first[2:boundary.start()] == first[boundary.start() + 3:]:
            paths = [git_path(first[:boundary.start()], prefixed=True)] * 2
            break
    blobs = [None, None]
    regular = True
    for index, line in enumerate(lines[1:], 1):
        if line.startswith((b'@@', b'GIT binary patch', b'Binary files ')):
            return paths, blobs, regular and line.startswith(b'@@ '), lines[index:]
        for side, prefixes in enumerate(((b'--- ', b'rename from ', b'copy from '),
                                         (b'+++ ', b'rename to ', b'copy to '))):
            for prefix in prefixes:
                if line.startswith(prefix):
                    paths[side] = git_path(line[len(prefix):], prefixed=len(prefix) == 4)
        if line.startswith(b'index '):
            match = _INDEX.match(line)
            if match:
                blobs = list(match.groups()[:2])
                if match.group(3):
                    regular = regular and match.group(3).startswith(b'100')
        elif b'mode ' in line:
            regular = regular and line.split()[-1].startswith(b'100')
    return paths, blobs, regular, []


def _sections(content):
    marker = br'^diff --git ' if isinstance(content, bytes) else r'^diff --git '
    starts = [match.start() for match in re.finditer(marker, content, re.MULTILINE)]
    return starts, zip(starts, starts[1:] + [len(content)])


def _hunks(lines):
    index = 0
    while index < len(lines):
        header = _HUNK.match(lines[index])
        if not header:
            break
        start, old_count, _, new_count = header.groups()
        counts = [int(old_count or 1), int(new_count or 1)]
        old, new, removed = [], [], []
        index += 1
        while index < len(lines):
            line = lines[index]
            prefix = line[:1]
            sides = {b' ': (0, 1), b'-': (0,), b'+': (1,)}.get(prefix)
            if not any(counts) or not sides:
                break
            index += 1
            missing_newline = (index < len(lines) and
                               lines[index].startswith(b'\\ No newline'))
            if prefix == b'-':
                removed.append(int(start) + len(old))
            for side in sides:
                (old, new)[side].append(line[1:] + (b'' if missing_newline else b'\n'))
                counts[side] -= 1
            index += int(missing_newline)
        if any(counts):
            raise ValueError('Incomplete unified diff hunk')
        yield int(start), old, new, tuple(removed)


def parse_file_patches(content):
    """Keep patch content as bytes so blob IDs and line endings stay exact."""
    _, sections = _sections(content)
    for start, end in sections:
        paths, blobs, regular, lines = _section_headers(content[start:end])
        hunks = [Hunk(number, *hunk) for number, hunk in enumerate(_hunks(lines), 1)]
        yield FilePatch(*(paths + blobs + [regular, hunks]))


def mail_patch_sha(content):
    match = _MAIL_SHA.match(content)
    return match.group(1).decode('ascii') if match else None


def _diff_paths(header):
    """Keep deployment filtering confined to the original diff --git header."""
    quoted = re.findall(_QUOTED_PATH, header) if isinstance(header, bytes) else []
    if six.PY2 and isinstance(header, six.text_type):
        header = header.encode('utf-8')
    elif not six.PY2 and isinstance(header, bytes):
        header = header.decode('utf-8', 'replace')
    try:
        parts = shlex.split(header.strip())
    except ValueError:
        return
    if len(parts) != 4 or parts[:2] != ['diff', '--git']:
        return
    for path in parts[2:]:
        if six.PY2:
            path = path.decode('utf-8', 'replace')
        yield path[2:] if path.startswith(('a/', 'b/')) else path
    # Byte diffs can also match UTF-8 names quoted by Git. Keep the literal
    # spelling above when the quoted bytes are not a Unicode filename.
    for raw in quoted:
        try:
            yield git_path(raw, prefixed=True)
        except (KeyError, ValueError):
            continue


def filter_patch_paths(content, skip_directory_pattern=None):
    """Remove diff sections whose old or new path matches a regex pattern."""
    if not skip_directory_pattern:
        return content
    pattern = re.compile(skip_directory_pattern)
    starts, sections = _sections(content)
    if not starts:
        return content
    newline = b'\n' if isinstance(content, bytes) else '\n'
    kept = [content[:starts[0]]]
    for start, end in sections:
        header_end = content.find(newline, start, end)
        header = content[start:header_end if header_end >= 0 else end]
        if not any(pattern.search(path) for path in _diff_paths(header)):
            kept.append(content[start:end])
    return content[:0].join(kept)


def append_pr_url(content, pr_url):
    """Append the pull request URL to the commit message in a mail patch."""
    diff_start = content.find('\ndiff --git ')
    if diff_start == -1:
        return content
    separator = content.find('\n---\n')
    if separator == -1 or separator > diff_start:
        return content
    message = content[:separator].rstrip('\n')
    return '{}\n\n{}{}'.format(message, pr_url, content[separator:])
