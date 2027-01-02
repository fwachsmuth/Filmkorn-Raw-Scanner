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


def version(tag, *, development=False, stable=False):
    """Order release numbers numerically. A final release follows its previews."""
    if not isinstance(tag, str) or len(tag) > 64:
        return ()
    if not development and not tag.startswith("v" if stable else OTA_TAG_PREFIX):
        return ()
    match = re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
                         r"(?:-([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*))?", tag)
    if not match:
        return ()
    major, minor, patch, preview = match.groups()
    numbers = (int(major), int(minor), int(patch))
    if stable:
        return numbers if preview is None else ()
    parts = tuple((0, int(p)) if p.isdigit() else (1, p) for p in (preview or "").split("."))
    return (*numbers, preview is None, parts)


def installed_tag(tags):
    # A test image can carry an unprefixed tag even without a development
    # SSH key. This does not make unprefixed releases selectable remotely.
    def key(tag):
        return version(tag, development=True), tag
    return max((tag for tag in tags if version(tag, development=True)), key=key, default=None)


def newer(current, candidate, *, development=False):
    baseline = version(current, development=True)
    return bool(baseline) and version(candidate, development=development) > baseline


def _git(repo_root, *args, timeout=None):
    logging.info("update: git %s", " ".join(args))
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        timeout=timeout,
        capture_output=True,
        text=True,
        check=False,
    )


def version_label(repo_root) -> Optional[str]:
    tag = current_tag(repo_root)
    if tag:
        return tag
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


def tag_refs(output):
    """Keep both the tag object (for notes) and its target (for matching)."""
    objects, targets = {}, {}
    for line in output.splitlines():
        match = re.fullmatch(r"([0-9a-f]{40})\s+refs/tags/([^\s^]+)(\^\{\})?", line)
        if match:
            revision, tag, peeled = match.groups()
            if peeled:
                targets[tag] = revision
            else:
                objects[tag] = revision
    return objects, {tag: targets.get(tag, sha) for tag, sha in objects.items()}


def remote_refs(repo_root, url, *, timeout=30):
    result = _git(repo_root, "ls-remote", "--sort=v:refname", "--tags", "--", url, timeout=timeout)
    if result.returncode:
        raise OSError(result.stderr.strip())
    return tag_refs(result.stdout)


def list_tags(repo_root, *, remote=False):
    # Read the refs without changing the working scanner's tags or its origin.
    dev = _has_dev_keys()
    head = _git(repo_root, "rev-parse", "--verify", "HEAD")
    if head.returncode:
        raise OSError(head.stderr.strip())
    current = current_tag(repo_root)
    if not current:
        return ()
    if remote:
        url = _git(repo_root, "remote", "get-url", "origin").stdout.strip()
        if url.startswith("git@github.com:") and not dev:
            url = "https://github.com/" + url.split(":", 1)[1]
        _, refs = remote_refs(repo_root, url)
    else:
        result = _git(repo_root, "tag", "--list", "--sort=v:refname",
                      "--format=%(objectname) %(refname)%0a%(*objectname) %(refname)^{}")
        if result.returncode:
            raise OSError(result.stderr.strip())
        _, refs = tag_refs(result.stdout)
    candidates = (Release(tag, sha) for tag, sha in refs.items()
                  if sha != head.stdout.strip() and newer(current, tag, development=dev))
    return tuple(sorted(candidates, key=lambda r: version(r.tag, development=dev)))


def current_tag(repo_root) -> Optional[str]:
    result = _git(repo_root, "tag", "--points-at", "HEAD")
    if result.returncode != 0:
        logging.info("update: no exact tag for current commit")
        return None
    tag = installed_tag(result.stdout.splitlines())
    logging.info("update: current tag is %s", tag)
    return tag


def download_size(repo_root, choice):
    """Preview only the chosen revision. The installer verifies it independently."""
    import system_update

    def git(*args):
        result = _git(repo_root, *args, timeout=60)
        if result.returncode:
            raise OSError(result.stderr.strip())
        return result.stdout.strip()

    if _git(repo_root, "cat-file", "-e", choice.revision + "^{commit}").returncode:
        # Keep local refs and FETCH_HEAD untouched even on a cancelled prompt.
        url = git("remote", "get-url", "origin")
        if url.startswith("git@github.com:") and not _has_dev_keys():
            url = "https://github.com/" + url.split(":", 1)[1]
        git("fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
            "--", url, "refs/tags/" + choice.tag)
    if not git("ls-tree", choice.revision, "--", system_update.PLAN):
        return 0
    system_update.validate_plan(git("show", choice.revision + ":" + system_update.PLAN))
    return 0 if system_update.inventory() == system_update.AFTER else system_update.PACKAGE["bytes"]
