"""Release selection for one visit to the scanner's update menu."""

from collections import deque
from dataclasses import dataclass
import logging
from typing import Optional

from scanner_releases import Release


@dataclass
class UpdateDialog:
    tags: tuple[Release, ...] = ()
    selected: int = 0
    current_tag: Optional[str] = None
    preferred: Optional[Release] = None
    error: Optional[str] = None
    mailbox: Optional[deque] = None
    preview: Optional[deque] = None
    download: int = 0
    choice: Optional[Release] = None
    confirmation: Optional[int] = None  # 0 = No, 1 = Yes
    deadline: Optional[float] = None

    def set_tags(self, tags):
        previous = self.tags[self.selected] if self.tags else None
        self.tags = tags
        self.selected = tags.index(previous) if previous in tags else max(0, len(tags) - 1)
        if self.preferred in tags:
            self.selected = tags.index(self.preferred)
        # A moved tag invalidates both the prompt and a pending installation.
        if self.choice and self.choice not in tags:
            self.reset_selection()

    def move(self, step):
        self.preferred = None
        if self.confirmation is not None:
            self.confirmation = (self.confirmation + step) % 2
            logging.info("update: confirmation selected %s", "Yes" if self.confirmation else "No")
        elif self.tags:
            self.selected = (self.selected + step) % len(self.tags)
            logging.info("update: selected tag %s", self.tags[self.selected])

    def press_ok(self) -> bool:
        """Return True only when the operator confirms the displayed revision."""
        self.preferred = None
        if self.confirmation is None:
            if self.tags:
                self.choice = self.tags[self.selected]
                self.confirmation = 0
        elif self.confirmation == 1 and self.choice in self.tags:
            self.confirmation = None
            return True
        else:
            self.dismiss_confirmation()
        return False

    def dismiss_confirmation(self):
        self.choice = self.confirmation = self.preview = None
        self.download = 0

    def reset_selection(self):
        self.dismiss_confirmation()
        self.mailbox = self.deadline = None
