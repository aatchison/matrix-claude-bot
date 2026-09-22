"""Build a local bare repo that looks like a GitHub repo with an open PR."""

from __future__ import annotations

import subprocess
from pathlib import Path

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.org",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.org",
    "GIT_CONFIG_NOSYSTEM": "1",
    "HOME": "/nonexistent",
    "PATH": "/usr/bin:/bin:/usr/local/bin",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def make_pr_repo(base: Path, owner: str, repo: str, number: int) -> tuple[str, str]:
    """Create <base>/<owner>/<repo>.git with refs/pull/<number>/head. Returns (head_sha, diff)."""
    work = base / f"{owner}-{repo}-work"
    work.mkdir(parents=True)
    _git(work, "init", "-q", "-b", "main")
    (work / "app.py").write_text("def add(a, b):\n    return a + b\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "base")
    _git(work, "checkout", "-q", "-b", "feature")
    (work / "app.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n"
    )
    _git(work, "commit", "-qam", "add div")
    head = _git(work, "rev-parse", "HEAD")
    diff = _git(work, "diff", "main", "feature") + "\n"
    bare = base / owner / f"{repo}.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git(base, "clone", "-q", "--bare", str(work), str(bare))
    _git(bare, "update-ref", f"refs/pull/{number}/head", head)
    return head, diff


def push_new_head(base: Path, owner: str, repo: str, number: int) -> str:
    work = base / f"{owner}-{repo}-work"
    (work / "app.py").write_text((work / "app.py").read_text() + "\n# more\n")
    _git(work, "commit", "-qam", "more")
    head = _git(work, "rev-parse", "HEAD")
    bare = base / owner / f"{repo}.git"
    _git(work, "push", "-q", str(bare), "feature")
    _git(bare, "update-ref", f"refs/pull/{number}/head", head)
    return head
