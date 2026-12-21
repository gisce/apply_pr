# apply_pr (`sastre`)

`apply_pr` deploys GitHub pull requests to an existing Git checkout. Its
`sastre` command can apply every commit as a patch with `git am`, or apply the
pull request as a single diff. It also records GitHub deployment statuses and
provides commands for inspecting deployments and creating changelogs.

The tool is intended for controlled deployments to local or remote servers.
It does not clone or provision the target repository: the checkout must
already exist below `--src` and must be in the state expected by your
deployment process.

## Requirements

- Python 2.7 or Python 3.11
- Git on the machine running `sastre` and on deployment targets
- SSH access for remote deployments
- A GitHub account with access to the repositories being deployed

The supported Python versions are the versions exercised by CI. Python 2.7
support is retained for legacy deployment environments.

## Installation

Install the published package from PyPI:

```console
pip install apply_pr
sastre --help
```

For local development:

```console
git clone https://github.com/gisce/apply_pr.git
cd apply_pr
pip install -e .
```

## GitHub authentication

Set a token in the environment for unattended use:

```console
export GITHUB_TOKEN=github_token_value
```

If `GITHUB_TOKEN` is absent, `sastre` starts GitHub's device authorization
flow and displays a URL, a one-time code, and a QR code. The token needs access
to the repository and to GitHub deployments. Keep it out of shell history,
logs, and repository files.

`--owner` defaults to `gisce` and `--repository` defaults to `erp`. A repository
can also be written as `--repository owner/name`.

## SSH configuration

Remote deployments use the host, user, port, identity, and proxy settings from
your OpenSSH configuration. A target can be passed as a hostname or as an SSH
URL:

```console
sastre deploy --pr 123 --host deploy@example.net --environ pre
sastre deploy --pr 123 --host ssh://deploy@example.net:2222 --environ pre
```

To select a key explicitly, set `APPLY_PR_SSH_KEY_PATH` to its filesystem path.
Use `--proxy` for an SSH jump host. The default remote source root is
`/home/erp/src`, so the target checkout for the default repository is
`/home/erp/src/erp`.

## Deploying a pull request

### Commit-by-commit patches

The default mode downloads the pull request commits and applies them with
`git am`, preserving individual commits:

```console
sastre deploy \
  --pr 123 \
  --host deploy@example.net \
  --environ pre \
  --owner gisce \
  --repository erp
```

`--pr` also accepts a GitHub pull request URL. Use `--from-number N` or
`--from-commit SHA` to start at part of the pull request. `--squash` squashes
successfully applied commits into one commit after applying them.

### Single diff

Use `--as-diff` to apply the pull request as one diff instead of a patch series:

```console
sastre deploy \
  --pr https://github.com/gisce/erp/pull/123 \
  --host deploy@example.net \
  --environ pre \
  --as-diff
```

With `--as-diff`, `--from-commit` is excluded from the generated comparison;
it accepts either a commit SHA or a GitHub commit URL. `--reject` applies the
diff with reject handling. `--re-deploy` and `--as-diff` cannot be combined.
If a remote diff is missing, unreadable, empty, cannot be applied, or does not
produce a commit, the deployment is reported as failed. A failed diff is rolled
back before pre-existing stashed work is restored, so rejected hunks and other
partial changes are not mixed into the target checkout. If rollback itself
fails, the stash is kept instead of being applied over an inconsistent tree. Use
`--exit-code-failure` when automation must also receive a non-zero exit code.

### Local checkout

Use `--local` to deploy directly to a local checkout, without SSH:

```console
sastre deploy --pr 123 --local --src /srv/src --environ test
```

`--local` cannot be combined with `--host` or `--proxy`.

### Pull request suggestions after a patch conflict

Enable `--conflict-suggestion` to investigate an unsuccessful deployment. It
works with both patch series and `--as-diff`, locally and over SSH. The flag is
off by default.

```console
sastre deploy --pr 10600 --local --src /srv/src --environ pre --conflict-suggestion
sastre deploy --pr 10600 --host deploy@example.net --src /srv/src --environ pre --as-diff --conflict-suggestion
```

Sastre captures the failing hunks and the target contents before aborting
`git am` or restoring a remote stash. With `--reject`, a read-only check
captures the affected contents before Git can apply part of the diff. These
checks run with `LC_ALL=C` so conflict detection works in any locale. The
deployment keeps Git's original error message. The GitHub analysis runs from
the Sastre machine after the usual failure handling, using the existing
authentication.

With `--auto-exit=false` or `--reject`, a successful manual resolution and
deployment do not display dependency suggestions. Suggestions during manual
resolution are a possible future enhancement.

The analysis validates the patch's expected file contents against pinned
revisions. It aligns the expected lines with the target and looks up the
commits responsible for missing or replaced lines using GitHub blame. For a
replacement, Sastre checks that the target block matches a parent of the
identified commit and that the commit produced the expected block. This can
identify older dependencies even after many unrelated edits to the same file.
For missing paths and unexplained edits, Sastre checks a bounded file history.
Content comparisons also work when Sastre applied an earlier PR under
different commit SHAs.

| Confidence | Evidence |
| --- | --- |
| **HIGH** | The PR introduced missing lines required by a failed hunk, or introduced the required content at a missing path. |
| **MEDIUM** | Before-and-after content or path history connects the PR to the conflicting block. |
| **LOW** | Sharing a file alone is insufficient evidence, so these PRs are omitted. |

```text
Possible missing dependencies:
#10500 - Refactor pricelist import (merged)
https://github.com/gisce/erp/pull/10500
Confidence: HIGH
File: addons/pricelist_from_file.py:269-273
Reason: Introduces 3 missing preimage line(s).
Commits: abc123456789
No additional pull requests have been applied.
```

PRs are ranked by evidence. An open PR is identified as open. Sastre does not
apply suggestions, verify a deployment sequence, or produce a `--prs` command.
An error or limit during analysis is reported as incomplete, with any
suggestions already found. A completed search with insufficient evidence reports
`No reliable pull request dependencies found.`

Each captured conflict is limited to five files and 15 hunks. The analysis
captures up to three conflicts, examines at most six history entries per path
and revision, and displays up to eight suggestions. The checkout checks the
2 MiB patch limit before reading or transferring the patch for analysis.
For `git am`, Sastre checks the old and new paths against the index and
worktree, including ignored files. If it cannot verify every path, or if
the patch exceeds 128 distinct paths or 16 KiB of path arguments, it reports
an incomplete diagnosis and skips the reverse check.
Git check output is limited to 64 KiB per diagnostic command, including over
SSH. Target files are limited to 256 KiB and 4,000 lines. The first capture
starts a shared 10-second deadline for all capture commands in the deployment,
including the preliminary `--reject` check. SSH capture also needs a remote
`timeout` that supports killing a process group. If capture times out or
timeout support is unavailable, an unsuccessful deployment reports incomplete
diagnostics and keeps its original error and cleanup. The GitHub analysis has
its own budget of 36 HTTP requests and 35 seconds. An in-flight GitHub request
can continue until the client's 30-second timeout.

Blame tracks the surviving lines of a file. Deleted code, ambiguous repeated
blocks, divergent client changes, and renames without matching content may
remain unattributed. Binary, symlink, and metadata-only conflicts are
unsupported. A matching blob at a different target path is only a possible
rename. For `--as-diff`, Sastre requires enough export metadata and matching
blob IDs to corroborate the analyzed file. A changed PR or GitHub limitation can
prevent that check or prevent attribution, including unavailable blame and
truncated pull request commit histories.

**SSH diagnostic timeout limitation**

The 10-second capture deadline limits how long the client waits for diagnostic commands. It does not guarantee when a remote command starts. Delays in SSH command execution or sudo may cause a diagnostic command to start after the client deadline, potentially overlapping with `git am --abort`, stash restoration, or manual conflict resolution.

This is an accepted limitation of the optional diagnostic feature. To avoid this risk, leave `--conflict-suggestion` disabled, which is the default.
### Relevant deploy options

Run `sastre deploy --help` for the authoritative full option list. Common
options include:

| Option | Behaviour |
| --- | --- |
| `--prs "123 124"` | Deploy multiple space-separated pull requests. |
| `--force-name NAME` | Use a different checkout directory name on the target. |
| `--force-hostname NAME` | Override the hostname recorded in GitHub. |
| `--re-deploy` | Resume from the last successful deployment commit. |
| `--skip-directory-pattern REGEX` | Exclude matching paths from patches or diffs. |
| `--conflict-suggestion` | Suggest possible prerequisite PRs after a patch conflict. |
| `--skip-rolling-check` | Bypass the target rolling-branch check. |
| `--no-set-label` | Do not add the deployed environment label to the PR. |
| `--exit-code-failure` | Exit with status 1 when one of multiple PRs fails. |
| `--auto-exit BOOLEAN` | Control whether a failed `git am` is aborted automatically. |

Options that bypass checks or exclude paths change deployment safety and
should only be used after reviewing the generated change.
`--skip-directory-pattern` is a Python regular expression matched against full
repository-relative paths; the complete diff section for every matching file
is removed.

## Other commands

```console
# Update a GitHub deployment status
sastre status DEPLOYMENT_ID success --repository owner/name

# List deployment IDs and states for a pull request
sastre get_deploys 123 --repository owner/name

# Check the status of several pull requests
sastre check_prs --prs "123 124" --repository owner/name

# Mark a pull request as deployed without applying it
sastre mark_deployed --pr 123 --environ pre --repository owner/name

# Generate a milestone changelog under /tmp
sastre create_changelog --milestone 3.5.0 --repository owner/name
```

`sastre check_pr` and the `apply_pr` console command are deprecated. Use
`sastre deploy` for new automation.

## Development and tests

Install the project, then run the standard-library test suite:

```console
pip install -e .
python -m unittest discover -s tests
```

To validate the artifacts and the README rendering before a release:

```console
python setup.py sdist bdist_wheel
twine check dist/*
```

CI runs the test suite on Python 2.7 and Python 3.11. Contributions should
preserve both runtimes unless the support policy is deliberately changed.

## Project links

- [Source code](https://github.com/gisce/apply_pr)
- [Issue tracker](https://github.com/gisce/apply_pr/issues)
- [Releases and changelog](https://github.com/gisce/apply_pr/releases)
- [PyPI package](https://pypi.org/project/apply-pr/)
- [MIT license](https://github.com/gisce/apply_pr/blob/master/LICENSE)
