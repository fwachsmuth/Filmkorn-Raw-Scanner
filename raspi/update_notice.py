"""Passive release announcements. Only the manual updater can install a release."""

from collections import deque
from dataclasses import asdict, dataclass
from http.client import HTTPException
import json
import logging
from pathlib import Path
import re
import threading
from urllib.request import urlopen

from scanner_releases import Release, remote_refs


REPOSITORY = "fwachsmuth/Filmkorn-Raw-Scanner"
PUBLIC_URL = f"https://github.com/{REPOSITORY}.git"
CACHE = Path.home() / ".config" / "filmkorn" / "update-notice.json"
DAY = 24 * 60 * 60


def version(tag):
    if not isinstance(tag, str) or len(tag) > 64:
        return ()
    match = re.fullmatch(r"v([0-9]+)\.([0-9]+)\.([0-9]+)", tag)
    if not match or any(part.startswith("0") and len(part) > 1 for part in match.groups()):
        return ()
    return tuple(map(int, match.groups()))


@dataclass(frozen=True)
class Notice:
    tag: str
    revision: str
    message: str
    annotation: str = ""

    @property
    def release(self):
        return Release(self.tag, self.revision)

    @property
    def notes(self) -> tuple[str, ...]:
        """Read up to three English bullet points from the tag message."""
        items = []
        plain = []
        for line in self.message.splitlines():
            line = line.strip()
            if line.startswith("-----BEGIN "):
                break
            # Accept the previous one-line format as well as an unlabelled list.
            if line.startswith(("de:", "es:", "fr:", "it:")):
                continue
            line = line.removeprefix("en:").strip()
            line = " ".join("".join(c if c.isprintable() else " " for c in line).split())
            if not line or line in ("-", "*", "•"):
                continue
            if line.startswith(("- ", "* ", "• ")):
                if len(items) == 3:
                    break
                items.append(line[2:])
            elif items:
                items[-1] += " " + line
            else:
                plain.append(line)
        if plain and not items:
            items.append(" ".join(plain))
        return tuple(item if len(item) <= 160 else item[:159] + "…" for item in items)


def _message(tag, sha):
    # ls-remote gives us the immutable tag object ID but not its annotation.
    url = f"https://api.github.com/repos/{REPOSITORY}/git/tags/{sha}"
    with urlopen(url, timeout=5) as response:
        data = json.loads(response.read(16384))
    if (isinstance(data, dict) and data.get("sha") == sha and data.get("tag") == tag
            and isinstance(data.get("message"), str)):
        return data["message"][:2048]
    return ""


def latest(repo_root, installed, previous=None):
    objects, targets = remote_refs(repo_root, PUBLIC_URL, timeout=10)
    candidates = (tag for tag, commit in targets.items()
                  if version(tag) > installed and targets.get("notify-" + tag) == commit)
    tag = max(candidates, key=version, default=None)
    if not tag:
        return None
    marker = "notify-" + tag
    sha = objects[marker]
    if (previous and previous.release == Release(tag, targets[tag])
            and previous.annotation == sha and previous.message):
        return previous
    message = ""
    if sha != targets[marker]:
        try:
            message = _message(marker, sha)
        except (HTTPException, OSError, ValueError):
            logging.debug("Cannot read the release notes for %s", tag, exc_info=True)
    return Notice(tag, targets[tag], message, sha if message else "")


class UpdateNotices:
    """The controller owns the cache. A worker can only post a result for later."""

    def __init__(self):
        self.installed = ()
        self.current = None
        self.seen = set()
        self.checked = 0
        self.next_check = 0
        self.mailbox = None

    def load(self, label):
        self.installed = version(label)
        if not self.installed:
            return
        try:
            data = json.loads(CACHE.read_text())
            self.seen = {tag for tag in data["seen"] if version(tag)}
            if data["notice"]:
                notice = Notice(**data["notice"])
                if (version(notice.tag) > self.installed and re.fullmatch("[0-9a-f]{40}", notice.revision)
                        and isinstance(notice.message, str)):
                    self.current = notice
            if data["installed"] == label:
                self.checked = int(data["checked"])
                self.next_check = self.checked + DAY
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            pass

    def _save(self):
        data = dict(installed="v" + ".".join(map(str, self.installed)), checked=self.checked,
                    seen=sorted(self.seen), notice=asdict(self.current) if self.current else None)
        try:
            CACHE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temp = CACHE.with_suffix(".tmp")
            temp.write_text(json.dumps(data))
            temp.replace(CACHE)
        except OSError:
            logging.warning("Could not save the update notice", exc_info=True)

    @property
    def unread(self):
        return self.current is not None and self.current.tag not in self.seen

    def mark_seen(self):
        if self.unread:
            self.seen.add(self.current.tag)
            self._save()

    def due(self, now):
        if self.mailbox is not None:
            return bool(self.mailbox)
        # A Pi can boot with an incorrect clock until it has network time.
        return bool(self.installed) and (now >= self.next_check or self.next_check > now + DAY)

    def poll(self, repo_root, now):
        if self.mailbox is not None:
            result = self.mailbox.popleft()
            self.mailbox = None
            if isinstance(result, Exception):
                self.next_check = now + 15 * 60
                return
            self.current = result
            self.checked = int(now)
            self.next_check = self.checked + DAY
            self._save()
            return

        mailbox = self.mailbox = deque()

        def check():
            try:
                mailbox.append(latest(repo_root, self.installed, self.current))
            except Exception as exc:
                logging.debug("Update check failed", exc_info=True)
                mailbox.append(exc)

        try:
            threading.Thread(target=check, daemon=True, name="release-check").start()
        except RuntimeError as exc:
            mailbox.append(exc)
