"""Facts about the clone and the process, for the status and the start line."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

_START = time.monotonic()
COMMIT_SUBJECT_MAX = 80
# The image has no git data. The build gives the commit in these variables (compose.yaml).
COMMIT_ENV = "GUSTAV_CLAUDE_SERVER_COMMIT"
COMMIT_DATE_ENV = "GUSTAV_CLAUDE_SERVER_COMMIT_DATE"
COMMIT_SUBJECT_ENV = "GUSTAV_CLAUDE_SERVER_COMMIT_SUBJECT"


def uptime_s() -> int:
    return int(time.monotonic() - _START)


def _git(folder: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", *args], cwd=folder, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def version(folder: Path) -> str:
    """The commit ID (12 characters), the commit date and the commit subject.

    The image gives them in the environment. A clone gives them from git. A missing value is 'unknown'.
    The subject has a maximum of COMMIT_SUBJECT_MAX characters.
    """
    commit = os.environ.get(COMMIT_ENV, "").strip()[:12] or _git(folder, "rev-parse", "--short=12", "HEAD") or "unknown"
    date = os.environ.get(COMMIT_DATE_ENV, "").strip()
    subject = os.environ.get(COMMIT_SUBJECT_ENV, "").strip()
    if not date:
        date, _, subject = (_git(folder, "log", "-1", "--format=%cI%n%s") or "").partition("\n")
    return " ".join(part for part in (commit, date or "unknown", subject[:COMMIT_SUBJECT_MAX]) if part)


def free_memory_mb() -> int | None:
    """Available physical memory in MB (Linux), or None if it is not known."""
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        return None
    return None
