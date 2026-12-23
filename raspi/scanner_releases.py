"""Read the scanner version and available releases without changing Git refs."""

import logging
import os
import re
import subprocess
from typing import NamedTuple, Optional


# Set to "" to allow unprefixed versions on all scanners.
OTA_TAG_PREFIX = "v"


class Release(NamedTuple):
    tag: str
    revision: str


def _git(repo_root, *args, timeout=None):
    logging.info("update: git %s", " ".join(args))
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        timeout=timeout,
        capture_output=True,
        text=True,
        check=False,
    )


def version_label(repo_root) -> Optional[str]:
    result = _git(repo_root, "describe", "--tags", "--exact-match")
    if result.returncode == 0:
        return result.stdout.strip() or None
    sha_result = _git(repo_root, "rev-parse", "--short", "HEAD")
    if sha_result.returncode != 0:
        logging.info("version: git rev-parse failed: %s", sha_result.stderr.strip())
        return None
    return sha_result.stdout.strip() or None


def _has_dev_keys() -> bool:
    """Return True if ~/.ssh/id_filmkorn-scanner-dev_ed25519* keys are present."""
    ssh_dir = os.path.expanduser("~/.ssh")
    try:
        return any(
            f.startswith("id_filmkorn-scanner-dev_ed25519")
            for f in os.listdir(ssh_dir)
        )
    except OSError:
        return False


def list_tags(repo_root, *, remote=False):
    # Read the refs without changing the working scanner's tags or its origin.
    dev = _has_dev_keys()
    if remote:
        url = _git(repo_root, "remote", "get-url", "origin").stdout.strip()
        if url.startswith("git@github.com:") and not dev:
            url = "https://github.com/" + url.split(":", 1)[1]
        result = _git(repo_root, "ls-remote", "--sort=v:refname", "--tags", "--", url, timeout=30)
    else:
        result = _git(repo_root, "tag", "--list", "--sort=v:refname",
                      "--format=%(objectname) %(refname)%0a%(*objectname) %(refname)^{}")
    if result.returncode:
        raise OSError(result.stderr.strip())
    refs = {}
    for line in result.stdout.splitlines():
        # Prefer the peeled commit of an annotated tag.
        match = re.fullmatch(r"([0-9a-f]{40})\s+refs/tags/(v?[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9._-]+)?)(\^\{\})?", line)
        if match:
            revision, tag, peeled = match.groups()
            if (tag.startswith(OTA_TAG_PREFIX) or dev) and (peeled or tag not in refs):
                refs[tag] = revision
    return tuple(Release(tag, sha) for tag, sha in refs.items())


def current_tag(repo_root) -> Optional[str]:
    result = _git(repo_root, "describe", "--tags", "--exact-match")
    if result.returncode != 0:
        logging.info("update: no exact tag for current commit")
        return None
    logging.info("update: current tag is %s", result.stdout.strip())
    return result.stdout.strip() or None
