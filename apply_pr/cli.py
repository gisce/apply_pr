import logging
import os
import re
import sys
from functools import wraps
import six
if six.PY2:
    from urlparse import urlparse
else:
    from urllib.parse import urlparse

from fabric.tasks import execute, WrappedCallableTask
from fabric.api import env
from fabric import colors
import click

DEFAULT_LOG_LEVEL = 'ERROR'

github_options = [
    click.option('--owner', help='GitHub owner name', default='gisce', show_default=True),
    click.option('--repository', help='GitHub repository name', default='erp', show_default=True),

]

deployment_path_options = [
    click.option('--proxy', help='SSH proxy/jump host'),
    click.option('--src', help='Parent path containing the repository',  default='/home/erp/src', show_default=True),
    click.option('--sudo_user', help='Sudo user from the host', default='erp', show_default=True),
]

deployment_options = [
    click.option("--host", help="Remote host to apply", required=True),
] + deployment_path_options

apply_pr_options = github_options + [
    click.option("--host", help="Remote host to apply"),
    click.option("--local", "local_mode", help="Apply directly to a local checkout without SSH", is_flag=True, default=False),
] + deployment_path_options + [
    click.option("--pr", help="Pull request to apply", default='',required=True),
    click.option("--environ", help="Environment to deploy", type=click.Choice(['pro', 'pre', 'test']), required=True),
    click.option("--from-number", help="From commit number", default=0),
    click.option(
        "--from-commit",
        help="From commit hash or GitHub commit URL (excluded for --as-diff)",
        default=None,
    ),
    click.option("--force-hostname", help="Force hostname",  type=click.STRING, default=None),
    click.option("--force-name", help="Force host repository name", type=click.STRING, default=None),
    click.option("--auto-exit", help="Execute git am --abort when fail",
                 type=click.BOOL, default=True),
    click.option("--re-deploy", help="Try to get from-commit from the last success deployment",
                is_flag=True, default=False),
    click.option("--as-diff", help="Apply pull request as unique diff",
                 is_flag=True, default=False),
    click.option("--squash", help="Squash successfully applied commits into one",
                 is_flag=True, default=False),
    click.option("--prs", help="Pull request to apply", default=''),
    click.option("--reject", help="Use reject to deploy diff", is_flag=True, default=False),
    click.option(
        "--conflict-suggestion", is_flag=True, default=False,
        help="Suggest possible prerequisite pull requests when a patch conflicts.",
    ),
    click.option("--skip-rolling-check", help="Allow to skip rolling branch check", is_flag=True, default=False),
    click.option("--exit-code-failure", help="If enabled, process will terminate with exit 1 if had some error", is_flag=True, default=False),
    click.option("--no-set-label", help="Don't set deployed label on PR", is_flag=True, default=False),
    click.option(
        "--skip-directory-pattern",
        help="Exclude diff/patch paths matching this regular expression",
    )
]

status_options = github_options + [
    click.argument('deploy-id'),
    click.argument(
        'status', type=click.Choice(['success', 'error', 'failure']),
        default='success'),
]

check_prs_options = github_options + [
    click.option('--prs', required=True,
        help='List of pull request separated by space (by default)'),
    click.option(
        '--separator', help='Character separator of list by default is space',
        default=' ', show_default=True),
    click.option('--version',
        help="Compare with milestone and show if included in prs"),
]

create_changelog_options = github_options + [
    click.option('-m', '--milestone', required=True,
        help='Milestone to get the issues from (version)'),
    click.option('--issues/--no-issues', default=False, show_default=True,
        help='Also get the data on the issues'),
    click.option('--changelog_path', default='/tmp', show_default=True,
        help='Path to drop the changelog file in'),
]

mark_deployed_options = github_options + [
    click.option("--pr", help="Pull request to apply", required=True),
    click.option("--environ", help="Environment to deploy", type=click.Choice(['pro', 'pre', 'test']), required=True),
    click.option("--force-hostname", help="Force hostname",  default=False),
]

def add_options(options):
    def _add_options(func):
        @wraps(func)
        def _normalize_github_repository(*args, **kwargs):
            repository = kwargs.get('repository')
            if repository and '/' in repository:
                parts = repository.split('/')
                if len(parts) != 2 or not all(parts):
                    raise click.BadParameter(
                        "must be a repository name or use the 'owner/repository' format",
                        param_hint='--repository',
                    )
                kwargs['owner'], kwargs['repository'] = parts
            return func(*args, **kwargs)

        for option in reversed(options):
            _normalize_github_repository = option(
                _normalize_github_repository
            )
        return _normalize_github_repository
    return _add_options


def configure_logging():
    log_level = getattr(logging, os.environ.get(
        'LOG_LEVEL', DEFAULT_LOG_LEVEL).upper()
    )
    logging.basicConfig(level=log_level)


def configure_ssh_auth(proxy=None):
    env.use_ssh_config = True
    if proxy:
        env.gateway = proxy
    ssh_key_path = os.environ.get('APPLY_PR_SSH_KEY_PATH')
    if ssh_key_path:
        env.key_filename = ssh_key_path


def validate_deployment_target(local_mode=False, host=None, proxy=None):
    if local_mode:
        if host:
            raise click.UsageError("--host cannot be used together with --local")
        if proxy:
            raise click.UsageError("--proxy cannot be used together with --local")
    elif not host:
        raise click.UsageError("--host is required unless --local is used")


@click.command('apply_pr')
@add_options(apply_pr_options)
def deprecated(**kwargs):
    print(colors.red(
        "WARNING: 'apply_pr' command has been deprecated and\n"
        "  it will be deleted in future versions"
    ))
    print(colors.yellow("> Use 'sastre deploy' instead"))
    return apply_pr(**kwargs)


@click.group(name='sastre')
def sastre(**kwargs):
    from apply_pr.version import check_version
    check_version()


def apply_pr(
    pr, host=None, from_number=0, from_commit=None, force_hostname=False,
    owner='gisce', repository='erp', src='/home/erp/src', sudo_user='erp',
    auto_exit=True, force_name=None, re_deploy=False, as_diff=False, prs='',
    environ='pre', reject=False, skip_rolling_check=False, exit_code_failure=False,
    no_set_label=False, proxy=None, local_mode=False, squash=False,
    skip_directory_pattern=None, conflict_suggestion=False,
):
    """
    Deploy a PR into a remote server via Fabric or a local checkout
    :param pr:                  Number of the PR to deploy
    :type pr:                   str
    :param host:                Host to connect
    :type host:                 str
    :param proxy:               SSH proxy/jump host
    :type proxy:                str
    :param local_mode:          Apply directly to the local checkout without SSH
    :type local_mode:           bool
    :param from_number:         Number of the commit to deploy from
    :type from_number:          str
    :param from_commit:         Hash of the commit to deploy from
    :type from_commit:          str
    :param force_hostname:      Hostname used in GitHub
    :type force_hostname:       str
    :param owner:               Owner of the repository of GitHub
    :type owner:                str
    :param repository:          Name of the repository of GitHub
    :type repository:           str
    :param src:                 Source path to the repository directory
    :type src:                  str
    :param sudo_user:           Remote user with sudo
    :type sudo_user             str
    :param skip_rolling_check:  Allow to skip rolling mode check
    :type sudo_user             bool
    """
    if skip_directory_pattern:
        try:
            re.compile(skip_directory_pattern)
        except re.error as error:
            raise click.BadParameter(
                str(error), param_hint='--skip-directory-pattern'
            )

    if re_deploy and as_diff:
        click.echo(colors.red(
            u"\U000026D4 ERROR: You can't use re-deploy and as-diff at the same time"
        ))
        sys.exit(1)

    validate_deployment_target(
        local_mode=local_mode, host=host, proxy=proxy
    )

    from apply_pr import fabfile
    if not local_mode:
        if 'ssh' not in host and host[:2] != '//':
            host = '//{}'.format(host)
        url = urlparse(host, scheme='ssh')
        env.user = url.username
        env.password = url.password
        configure_ssh_auth(proxy=proxy)
    if not prs and not pr:
        click.echo(colors.red(
            u"\U000026D4 ERROR: You can't deploy nothing without indicate PR"
        ))
        sys.exit(1)
    if prs:
        deploy_prs = prs.split(' ')
    else:
        deploy_prs = [pr]
    results = []
    failed_prs = []
    diagnostics = {'conflict_suggestion': True} if conflict_suggestion else {}
    for pr_dep in deploy_prs:
        click.echo(colors.yellow(
            u"https://github.com/{owner}/{repository}/pull/{pr_number}".format(
                owner=owner, repository=repository, pr_number=pr_dep
            )
        ))
        configure_logging()
        if local_mode:
            from apply_pr.local import apply_pr as apply_pr_local
            local_result = apply_pr_local(
                fabfile, pr_dep, from_number=from_number,
                from_commit=from_commit, hostname=force_hostname,
                src=src, owner=owner, repository=repository,
                auto_exit=auto_exit, force_name=force_name,
                re_deploy=re_deploy, as_diff=as_diff,
                squash=squash,
                environment=environ, reject=reject,
                skip_rolling_check=skip_rolling_check,
                no_set_label=no_set_label,
                skip_directory_pattern=skip_directory_pattern,
                **diagnostics
            )
            result = {'local': local_result}
        else:
            apply_pr_task = WrappedCallableTask(fabfile.apply_pr)
            result = execute(
                apply_pr_task, pr_dep, from_number, from_commit, hostname=force_hostname,
                src=src, owner=owner, repository=repository, sudo_user=sudo_user,
                host='{}:{}'.format(url.hostname, (url.port or 22)), auto_exit=auto_exit,
                force_name=force_name, re_deploy=re_deploy, as_diff=as_diff,
                squash=squash,
                environment=environ, reject=reject, skip_rolling_check=skip_rolling_check,
                no_set_label=no_set_label,
                skip_directory_pattern=skip_directory_pattern,
                **diagnostics
            )
        result_list = list(result.items())
        if not result_list[0][1]:
            failed_prs.append(pr_dep)
        results.append(result)
    if failed_prs:
        click.echo(colors.red(
            u"Failed PRS :{}".format(' '.join(failed_prs))
        ))
        if exit_code_failure:
            sys.exit(1)
    return results


@sastre.command(name="deploy")
@add_options(apply_pr_options)
def deploy(**kwargs):
    """Deploy a PR into a remote server or a local checkout"""
    if not isinstance(kwargs['pr'], (list, tuple)):
        from apply_pr.fabfile import get_info_from_url
        kwargs.update(get_info_from_url(kwargs['pr']))
    return apply_pr(**kwargs)


@sastre.command(name='check_pr')
@click.option('--pr', help='Pull request to check', required=True)
@click.option('--force/--no-force', default=False,
              help='Forces the usage of this command')
@add_options(deployment_options)
def check_pr(
    pr, force, src, host, owner='gisce', repository='erp', proxy=None,
    sudo_user='erp'
):
    """DEPRECATED - Check for applied commits on PR"""
    print(colors.red("This option has been deprecated as it doesn't work"))
    if not force:
        print(colors.red(
            "Use '--force' to force the usage for this command (as is)"))
        exit()
    from apply_pr import fabfile

    url = urlparse(host, scheme='ssh')
    env.user = url.username
    env.password = url.password
    configure_ssh_auth(proxy=proxy)

    configure_logging()

    check_pr_task = WrappedCallableTask(fabfile.check_pr)
    execute(
        check_pr_task, pr, src=src, owner=owner, repository=repository,
        host='{}:{}'.format(url.hostname, (url.port or 22))
    )


def status_pr(deploy_id, status, owner, repository):
    """Update the status of a deploy into GitHub"""
    from apply_pr import fabfile

    configure_logging()

    mark_deploy_status = WrappedCallableTask(fabfile.mark_deploy_status)
    execute(mark_deploy_status, deploy_id, status,
            owner=owner, repository=repository, environment=None)


@sastre.command(name='status')
@add_options(status_options)
def status(**kwargs):
    """Update the status of a deploy into GitHub"""
    status_pr(**kwargs)


def mark_deployed_backend(pr, force_hostname=False, owner='gisce', repository='erp', environ='pre'):
    from apply_pr import fabfile

    configure_logging()

    mark_deployed_task = WrappedCallableTask(fabfile.mark_deployed)
    execute(mark_deployed_task, pr, hostname=force_hostname, owner=owner, repository=repository, environment=environ)
    click.echo(colors.green(u"Marking PR#{} as deployed success! \U0001F680".format(
        pr
    )))


@sastre.command(name='mark_deployed')
@add_options(mark_deployed_options)
def mark_deployed(pr, force_hostname=False, owner='gisce', repository='erp', environ='pre'):
    return mark_deployed_backend(
        pr, force_hostname=force_hostname, owner=owner, repository=repository, environ=environ)


def check_prs_status(prs, separator, version, owner, repository):
    """Check the status of the PRs for a set of PRs"""
    from apply_pr import fabfile

    log_level = getattr(logging, os.environ.get('LOG_LEVEL', 'INFO').upper())
    logging.basicConfig(level=log_level)

    check_pr_task = WrappedCallableTask(fabfile.prs_status)
    execute(check_pr_task, prs,
            owner=owner,
            repository=repository,
            separator=separator,
            version=version)


@sastre.command(name='check_prs')
@add_options(check_prs_options)
def check_prs(**kwargs):
    """Check the status of the PRs for a set of PRs"""
    check_prs_status(**kwargs)


@sastre.command(name='create_changelog')
@add_options(create_changelog_options)
def create_changelog(milestone, issues, changelog_path, owner, repository):
    """Create a changelog for the given milestone"""
    from apply_pr import fabfile

    log_level = getattr(logging, os.environ.get('LOG_LEVEL', 'INFO').upper())
    logging.basicConfig(level=log_level)
    changelog_task = WrappedCallableTask(fabfile.create_changelog)
    execute(changelog_task,
            milestone,
            issues,
            changelog_path,
            owner=owner,
            repository=repository)


def deploy_ids(pr, owner, repository):
    from apply_pr import fabfile

    configure_logging()

    get_deploys_task = WrappedCallableTask(fabfile.print_deploys)
    execute(get_deploys_task, pr,
            owner=owner, repository=repository)


@sastre.command(name='get_deploys')
@click.argument('PR')
@add_options(github_options)
def get_deploys(**kwargs):
    """Get deploy IDs and their status for a given PR number"""
    deploy_ids(**kwargs)


if __name__ == '__main__':
    sastre()
