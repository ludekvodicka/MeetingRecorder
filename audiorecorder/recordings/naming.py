"""Names of recording folders: the start time and, when it is known, the meeting title."""

import re

MAX_TITLE = 60
_BROWSER = re.compile(r"\s+[-–]\s+(Google Chrome|Microsoft​?\s?Edge|Brave|Chromium)$")
_TEAMS = re.compile(r"\s*\|\s*Microsoft Teams\b.*$")
# Teams sections that are not a meeting: "Chat | Microsoft Teams", "(3) Activity | ...".
_TEAMS_SECTION = re.compile(
    r"^(activity|apps|calendar|calls|chat|copilot|files|onedrive|teams)$", re.I)
_UNREAD = re.compile(r"^\(\d+\)\s*")
_MEET = re.compile(r"^Meet\s*[-–:]\s*")
# A Meet tab shows the meeting code, not its subject; a code is no name.
_MEET_CODE = re.compile(r"^[a-z]{3,4}-[a-z]{4}-[a-z]{3,4}$")
_GENERIC = {
    "active microsoft teams call", "scheduled meeting", "google meet", "microsoft teams",
    "meet", "meeting", "call",
}
_NOT_IN_NAMES = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def meeting_title(raw):
    """The meeting subject inside a window or tab title, cleaned for a folder name, or ''."""
    title = _BROWSER.sub("", (raw or "").strip())
    teams = _TEAMS.search(title) is not None
    title = _UNREAD.sub("", _TEAMS.sub("", title)).strip()
    if teams and _TEAMS_SECTION.match(title):
        return ""
    title = _MEET.sub("", title)
    if _MEET_CODE.match(title) or title.lower() in _GENERIC:
        return ""
    title = re.sub(r"\s+", " ", _NOT_IN_NAMES.sub(" ", title)).strip()
    if len(title) > MAX_TITLE:
        title = title[:MAX_TITLE].rsplit(" ", 1)[0] or title[:MAX_TITLE]
    # Windows drops trailing dots and spaces from names, which would break the pairing
    # of the folder with the files inside it.
    return title.rstrip(". ")


# Spaces and brackets in a title become one hyphen, so a name needs no quoting in a shell
# or a link: "Weekly sync (draft)" -> "Weekly-sync-draft".
_SEPARATORS = re.compile(r"[\s()\[\]{}-]+")
# The layout before 2026-12-21: "2026-11-04 10-00-00 - Weekly sync (2)".
_SPACED = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2}) (\d{2})-(\d{2})-(\d{2})(?: - (.+?))?(?: \((\d+)\))?$")


def name_part(text):
    """text with spaces and brackets turned into single hyphens, for a file or folder name."""
    return _SEPARATORS.sub("-", text or "").strip("-")


def folder_name(started, title=""):
    """The start time and the title: 20261104-100000-Weekly-sync, or 20261104-100000."""
    stamp = started.strftime("%Y%m%d-%H%M%S")
    part = name_part(title)
    return f"{stamp}-{part}" if part else stamp


def numbered(name, number):
    """The name of the number-th recording that wanted the same name."""
    return f"{name}-{number}"


def current_name(name):
    """The name a recording folder has in the current layout; unchanged when it already has it.

    "2026-11-04 10-00-00 - Weekly sync (2)" -> "20261104-100000-Weekly-sync-2"; any other name
    only loses its spaces and brackets.
    """
    match = _SPACED.match(name)
    if match is None:
        return name_part(name) or name
    year, month, day, hour, minute, second, title, number = match.groups()
    renamed = f"{year}{month}{day}-{hour}{minute}{second}"
    if title:
        renamed = f"{renamed}-{name_part(title)}"
    return numbered(renamed, number) if number else renamed
