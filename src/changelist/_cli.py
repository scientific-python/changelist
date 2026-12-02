import argparse
import logging
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

import requests_cache
from github import Github
from tqdm import tqdm

from ._config import add_config_defaults, local_config, remote_config
from ._format import MdFormatter, RstFormatter
from ._objects import ChangeNote, Contributor
from ._query import (
    commits_between,
    contributors,
    pull_requests_from_commits,
    pyproject_dependencies,
)

logger = logging.getLogger(__name__)

here = Path(__file__).parent

REQUESTS_CACHE_PATH = Path(tempfile.gettempdir()) / "github_cache.sqlite"

GH_URL = "https://github.com"


def lazy_tqdm(*args, **kwargs):
    """Defer initialization of progress bar until first item is requested.

    Calling `tqdm(...)` prints the progress bar right there and then. This can scramble
    output, if more than one progress bar are initialized at the same time but their
    iteration is meant to be done later in successive order.
    """
    kwargs["file"] = kwargs.get("file", sys.stderr)
    yield from tqdm(*args, **kwargs)


def parse_command_line(func: Callable) -> Callable:
    """Define and parse command line options.

    Has no effect if any keyword argument is passed to the underlying function.
    """
    parser = argparse.ArgumentParser(
        usage="Prepare an automatic changelog from GitHub's pull requests."
    )
    parser.add_argument(
        "org_repo",
        help="Org and repo name of a repository on GitHub (delimited by a slash), "
        "e.g. 'scientific-python/changelist'",
    )
    parser.add_argument(
        "start_rev",
        help="The starting revision (excluded), e.g. the tag of the previous release",
    )
    parser.add_argument(
        "stop_rev",
        help="The stop revision (included), e.g. the 'main' branch or the current "
        "release",
    )
    parser.add_argument(
        "--version",
        default="x.y.z",
        help="Version you're about to release, used title and description of the notes",
    )
    parser.add_argument("--out", help="Write to file, prints to STDOUT otherwise")
    parser.add_argument(
        "--format",
        choices=["rst", "md"],
        default="md",
        help="Choose format, defaults to Markdown",
    )
    parser.add_argument(
        "--clear-cache",
        action="store_true",
        help="Clear cached requests to GitHub's API before running",
    )
    parser.add_argument(
        "--config",
        dest="config_path",
        help="Path to local TOML configuration (falls back on remote "
        "pyproject.toml or default config if not given)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Increase logging level",
    )

    def wrapped(**kwargs):
        if not kwargs:
            kwargs = vars(parser.parse_args())
        return func(**kwargs)

    return wrapped


@parse_command_line
def main(
    *,
    org_repo: str,
    start_rev: str,
    stop_rev: str,
    version: str,
    out: str,
    format: str,
    clear_cache: bool,
    config_path: str,
    verbose: int,
):
    """Main function of the script.

    See :func:`parse_command_line` for a description of the accepted input.
    """
    level = {0: logging.WARNING, 1: logging.INFO}.get(verbose, logging.DEBUG)
    logger.setLevel(level)

    requests_cache.install_cache(
        REQUESTS_CACHE_PATH, backend="sqlite", expire_after=3600
    )
    print(f"Using requests cache at {REQUESTS_CACHE_PATH}", file=sys.stderr)
    if clear_cache:
        requests_cache.clear()
        logger.info("cleared requests cache at %s", REQUESTS_CACHE_PATH)

    gh_token = os.environ.get("GH_TOKEN")
    if gh_token is None:
        raise RuntimeError(
            "You need to set the environment variable `GH_TOKEN`. "
            "The token is used to avoid rate limiting, "
            "and can be created at https://github.com/settings/tokens.\n\n"
            "The token does not require any permissions (we only use the public API)."
        )
    gh = Github(gh_token)

    if config_path is None:
        config = remote_config(gh, org_repo, rev=stop_rev)
    else:
        config = local_config(Path(config_path))
    config = add_config_defaults(config)

    print("Fetching commits...", file=sys.stderr)
    commits = commits_between(gh, org_repo, start_rev, stop_rev)
    pull_requests = pull_requests_from_commits(
        lazy_tqdm(commits, desc="Fetching pull requests")
    )
    authors, reviewers = contributors(
        gh=gh,
        org_repo=org_repo,
        commits=lazy_tqdm(commits, desc="Fetching authors"),
        pull_requests=lazy_tqdm(pull_requests, desc="Fetching reviewers"),
    )

    python_dep = None
    required_deps = []
    optional_deps = {}
    if config.keys() & {
        "show_required_python",
        "show_required_dependencies",
        "show_optional_dependencies",
    }:
        print("Fetching dependencies...", file=sys.stderr)
        python_dep, required_deps, optional_deps = pyproject_dependencies(
            gh, org_repo, stop_rev
        )
        if not config["show_required_python"]:
            python_dep = None
        if not config["show_required_dependencies"]:
            required_deps = []
        if config["show_optional_dependencies"]:
            optional_deps = {
                key: value
                for key, value in optional_deps.items()
                if key in config["show_optional_dependencies"]
            }
        else:
            optional_deps = {}

    print("Formatting notes...", file=sys.stderr)
    change_notes = ChangeNote.from_pull_requests(
        pull_requests,
        pr_summary_regex=config["pr_summary_regex"],
        pr_summary_label_regex=config["pr_summary_label_regex"],
        ignore_prs_by_username=config["ignore_prs_by_username"],
    )

    Formatter = {"md": MdFormatter, "rst": RstFormatter}[format]
    formatter = Formatter(
        repo_name=org_repo.rsplit("/", maxsplit=1)[-1],
        change_notes=change_notes,
        authors=Contributor.from_named_users(authors),
        reviewers=Contributor.from_named_users(reviewers),
        required_python=python_dep,
        required_dependencies=required_deps,
        optional_dependencies=optional_deps,
        version=version,
        title_template=config["title_template"],
        intro_template=config["intro_template"],
        outro_template=config["outro_template"],
        label_section_map=config["label_section_map"],
        ignored_user_logins=config["ignored_user_logins"],
    )

    if out:
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w") as io:
            io.writelines(formatter.iter_lines())
    else:
        print()
        notes = str(formatter)
        print(notes, file=sys.stdout)
