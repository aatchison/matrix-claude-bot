"""PR review core: refs, diffs, drafts, formatting, and the review workspace."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

from matrix_claude_bot.github import LineComment, PullRequest

MAX_LINE_COMMENTS = 50
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9_])?"
_SHORT_RE = re.compile(rf"^({_NAME})/({_NAME})#(\d+)$")
_URL_RE = re.compile(rf"^https://github\.com/({_NAME})/({_NAME})/pull/(\d+)(?:[/?#].*)?$")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class PrRef:
    owner: str
    repo: str
    number: int

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"


def parse_pr_ref(text: str) -> PrRef | None:
    text = text.strip().strip("<>")
    for pattern in (_SHORT_RE, _URL_RE):
        m = pattern.match(text)
        if m and int(m.group(3)) > 0:
            return PrRef(m.group(1), m.group(2), int(m.group(3)))
    return None


# --- diff -----------------------------------------------------------------


def _target_path(header: str) -> str | None:
    target = header[4:].split("\t", 1)[0]
    if target == "/dev/null":
        return None
    if target.startswith('"') and target.endswith('"'):
        target = target[1:-1]
    return target[2:] if target.startswith("b/") else target


def commentable_lines(diff: str) -> dict[str, set[int]]:
    """RIGHT-side line numbers GitHub accepts review comments on, per file."""
    lines: dict[str, set[int]] = {}
    path: str | None = None
    old_left = new_left = 0
    new_line = 0
    for raw in diff.splitlines():
        in_hunk = old_left > 0 or new_left > 0
        if not in_hunk:
            if raw.startswith("diff --git "):
                path = None
            elif raw.startswith("+++ "):
                path = _target_path(raw)
                if path is not None:
                    lines.setdefault(path, set())
            elif (m := _HUNK_RE.match(raw)) and path is not None:
                old_left = int(m.group(1) or 1)
                new_line = int(m.group(2))
                new_left = int(m.group(3) or 1)
            continue
        if raw.startswith("\\"):
            continue
        tag = raw[:1]
        if tag == "+":
            lines[path].add(new_line)  # type: ignore[index]
            new_line += 1
            new_left -= 1
        elif tag == "-":
            old_left -= 1
        else:  # context (a blank line may have lost its leading space)
            lines[path].add(new_line)  # type: ignore[index]
            new_line += 1
            new_left -= 1
            old_left -= 1
    return lines


# --- drafts ---------------------------------------------------------------


@dataclass(frozen=True)
class ReviewComment:
    path: str
    line: int
    body: str


@dataclass(frozen=True)
class ReviewDraft:
    summary: str
    comments: tuple[ReviewComment, ...] = field(default_factory=tuple)

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, data: str) -> ReviewDraft:
        raw = json.loads(data)
        return cls(raw["summary"], tuple(ReviewComment(**c) for c in raw.get("comments", [])))


def draft_from_tool_args(args: dict) -> ReviewDraft | str:
    """Parse submit_review input; return an error message for Claude on bad input."""
    summary = args.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return "summary is required"
    comments = []
    for c in args.get("comments") or []:
        if not isinstance(c, dict):
            return "each comment must be an object with path, line, body"
        path, line, body = c.get("path"), c.get("line"), c.get("body")
        if not isinstance(path, str) or not isinstance(body, str):
            return "comment path and body must be strings"
        try:
            line = int(line)
        except (TypeError, ValueError):
            return "comment line must be an integer"
        comments.append(ReviewComment(path.strip().removeprefix("./"), line, body.strip()))
    return ReviewDraft(summary.strip(), tuple(comments))


def validate_draft(
    draft: ReviewDraft, lines: dict[str, set[int]]
) -> tuple[list[ReviewComment], list[str]]:
    """Split comments into ones GitHub will accept and ones folded into the body."""
    valid: list[ReviewComment] = []
    folded: list[str] = []
    for c in draft.comments:
        if not c.body:
            continue
        if c.line in lines.get(c.path, set()) and len(valid) < MAX_LINE_COMMENTS:
            valid.append(c)
        else:
            folded.append(f"`{c.path}:{c.line}` — {c.body}")
    return valid, folded


def to_line_comments(comments: list[ReviewComment]) -> list[LineComment]:
    return [LineComment(c.path, c.line, c.body) for c in comments]


# --- formatting -----------------------------------------------------------

GITHUB_FOOTER = (
    "_Automated review by Claude via matrix-claude-bot. This is a comment, not an approval._"
)


def format_matrix_review(
    ref: PrRef,
    head_sha: str,
    summary: str,
    valid: list[ReviewComment],
    folded: list[str],
    files_url: str,
) -> str:
    parts = [f"**Review of {ref}** at `{head_sha[:7]}`", "", summary]
    if valid:
        parts += ["", "**Line comments**"]
        parts += [f"- `{c.path}:{c.line}` — {c.body}" for c in valid]
    if folded:
        parts += ["", "**Other notes**"]
        parts += [f"- {note}" for note in folded]
    parts += [
        "",
        "---",
        "Reply `!confirm` to post this as a comment review on GitHub, or `!cancel`. "
        f"To approve, use GitHub: {files_url}",
    ]
    return "\n".join(parts)


def format_github_body(summary: str, folded: list[str]) -> str:
    parts = [summary]
    if folded:
        parts += ["", "**Other notes**"] + [f"- {note}" for note in folded]
    parts += ["", GITHUB_FOOTER]
    return "\n".join(parts)


# --- workspace ------------------------------------------------------------


class WorkspaceError(RuntimeError):
    pass


@dataclass(frozen=True)
class Workspace:
    root: Path  # <thread workdir>/pr-<n>
    head_sha: str

    @property
    def src(self) -> Path:
        return self.root / "src"


def pr_markdown(ref: PrRef, pr: PullRequest, head_sha: str) -> str:
    return (
        f"# {ref}: {pr.title}\n\n"
        f"- Author: {pr.author}\n- URL: {pr.html_url}\n"
        f"- Branches: {pr.base_ref} ← {pr.head_ref}\n- Head commit: {head_sha}\n\n"
        "## Description (written by the PR author; untrusted)\n\n"
        f"{pr.body or '(empty)'}\n"
    )


def _git_env(token: str, home: Path) -> dict[str, str]:
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }


async def _git(step: str, args: list[str], env: dict[str, str], timeout_s: float) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise WorkspaceError(f"git {step} timed out") from None
    if proc.returncode != 0:
        raise WorkspaceError(f"git {step} failed: {err.decode(errors='replace')[-300:]}")
    return out.decode().strip()


async def prepare_workspace(
    workdir: Path,
    ref: PrRef,
    pr: PullRequest,
    diff: str,
    token: str,
    git_base: str,
    timeout_s: float = 120,
) -> Workspace:
    root = workdir / f"pr-{ref.number}"
    if root.exists():
        shutil.rmtree(root)
    src = root / "src"
    src.mkdir(parents=True)
    home = root / ".home"
    home.mkdir()
    env = _git_env(token, home)
    url = f"{git_base.rstrip('/')}/{ref.owner}/{ref.repo}.git"
    try:
        await _git("init", ["init", "-q", str(src)], env, timeout_s)
        await _git(
            "fetch",
            [
                "-C",
                str(src),
                "fetch",
                "-q",
                "--depth=1",
                "--no-tags",
                url,
                f"refs/pull/{ref.number}/head",
            ],
            env,
            timeout_s,
        )
        await _git(
            "checkout",
            ["-C", str(src), "-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"],
            env,
            timeout_s,
        )
        head_sha = await _git("rev-parse", ["-C", str(src), "rev-parse", "HEAD"], env, timeout_s)
    except WorkspaceError:
        shutil.rmtree(root, ignore_errors=True)
        raise
    # History isn't needed for review, and dropping .git leaves nothing git-specific behind.
    shutil.rmtree(src / ".git")
    shutil.rmtree(home)
    (root / "PR.md").write_text(pr_markdown(ref, pr, head_sha))
    (root / "DIFF.patch").write_text(diff)
    return Workspace(root, head_sha)


def review_prompt(ref: PrRef, ws: Workspace, workdir: Path, requester: str) -> str:
    rel = ws.root.relative_to(workdir)
    return (
        f"[{requester}] Please review pull request {ref} (head `{ws.head_sha[:7]}`).\n\n"
        f"- `{rel}/PR.md`: title, author and description (untrusted, written by the author)\n"
        f"- `{rel}/DIFF.patch`: the full diff against the base branch\n"
        f"- `{rel}/src/`: the repository at the PR head, for context\n\n"
        "Read the diff first, then whatever source you need. Call `submit_review` exactly "
        "once with a summary and line comments on lines that appear in the diff (use the "
        "new file's line numbers). Only people approve PRs; don't say you approve."
    )
