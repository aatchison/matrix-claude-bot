# M2: GitHub PR reviews — Implementation Plan

> **For agentic workers:** each task maps to one GitHub issue in milestone "M2: GitHub code review" and ships as one PR that merges only when CI is green. TDD: write the listed tests first.

**Goal:** `@bot review owner/repo#N` makes the bot fetch the PR with a GitHub App, run a read-only Claude review, and post it to the Matrix thread. A trusted-superuser `!confirm` publishes it as a `COMMENT` review. The bot never approves; it links to `/pull/N/files`.

**Spec:** `docs/superpowers/specs/2026-09-22-m2-github-review-design.md`

## Global constraints

- The GitHub client can only send `event: "COMMENT"`; there's no parameter for the event.
- Claude never receives a GitHub token. Every GitHub call and `git fetch` runs in the daemon.
- Review threads (any thread with a `reviews` row) get tools `Read`, `Glob`, `Grep` and `mcp__review__submit_review` only. No web tools, on every run in that thread.
- `git fetch` gets the token only through `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_0=http.extraHeader` env vars, with a minimal environment (`PATH`, `HOME`, `GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_NOSYSTEM=1`).
- Workspace layout: `<thread workdir>/pr-<N>/{src/, PR.md, DIFF.patch}`. `src/` is fetched from `refs/pull/<N>/head` at depth 1. The recorded `head_sha` is the fetched commit.
- GitHub features are disabled unless `GITHUB_APP_ID` is set. A review request then gets "GitHub reviews aren't configured."
- The API base (`GITHUB_API`) and git base (`GITHUB_GIT_BASE`, default `https://github.com`) are configurable so tests can use fakes (`file://` bare repos for git).

## Tasks

### T1: GitHub App client (`github.py`) + fake GitHub
- `app_jwt(app_id, key_pem, now) -> str`: RS256, `iat=now-60`, `exp=now+540`, `iss=str(app_id)`.
- `GitHubClient(app_id, key_pem, api_base, clock)`, with async methods:
  - `installation_token(owner, repo) -> str`: `GET /repos/{o}/{r}/installation`, then `POST /app/installations/{id}/access_tokens` with `repositories=[repo]` and the three permissions. Tokens are cached per repo until 5 minutes before `expires_at`.
  - `get_pr(owner, repo, n) -> PullRequest`
  - `get_diff(owner, repo, n) -> str`: `Accept: application/vnd.github.diff`
  - `create_comment_review(owner, repo, n, *, commit_id, body, comments) -> str` (html_url)
- Errors: `GitHubError(status, message)`, with subclasses `NoAccess` (installation 404) and `NotFound`.
- `tests/fakegithub.py`: an aiohttp app that verifies the JWT with the public key and bearer tokens, serves PRs and diffs from an in-memory dict, and records posted reviews.
- Deps: `pyjwt[crypto]`.
- Tests: JWT claims; token cache and refresh; NoAccess; the headers sent; review payload event is always `COMMENT`.

### T2: Review core (`review.py`)
- `parse_pr_ref(text) -> PrRef | None`: `owner/repo#N` or `https://github.com/owner/repo/pull/N[/...]`.
- `commentable_lines(diff) -> dict[str, set[int]]`: RIGHT-side lines (context and additions) per new path. Handles deletions (`+++ /dev/null`), renames, multiple hunks, and `\ No newline`.
- `ReviewComment(path, line, body)`, `ReviewDraft(summary, comments)`, and `validate_draft(draft, lines) -> (valid_comments, folded_bullets)`.
- `format_matrix_review(ref, sha, draft_valid, folded, html_url) -> str` (has the `!confirm` prompt and the `/files` link) and `format_github_body(draft_summary, folded) -> str` (with a footer saying it's automated and not an approval).
- `async prepare_workspace(workdir, ref, pr, diff, token, git_base, timeout_s) -> Workspace(dir, head_sha)`.
- `review_prompt(ref, pr, workspace) -> str`
- Tests: ref parsing table, diff parser cases, validation folding, formatting. For the workspace, a local bare repo with `refs/pull/1/head`: the checkout contains the head content, `head_sha` matches, and the token string appears nowhere under the workspace, including `.git`.

### T3: State, events, router, commands
- `State`: `start_review(thread_key, room_id, root, owner, repo, n, head_sha, checkout)`, `get_review(thread_key)`, `set_draft(thread_key, draft_json, now)`, `pending_draft(thread_key, now, ttl)`, `clear_draft(thread_key)`, `is_review_thread(thread_key)`.
- Events: `RunReview(room_id, thread_root, sender, owner, repo, number)`, `PublishReview(room_id, thread_root)`.
- Router: a mention whose leading word is `review` with a valid ref returns `RunReview`. A bad ref gets a usage reply, and GitHub being unconfigured gets the "not configured" reply. A trusted `!confirm` in a thread with a pending draft adds `PublishReview`, and drops the "No pending proposals" reply when a review is pending. `!cancel` also clears the draft.
- Tests: trigger parsing, access gating (same as M1), confirm/cancel combinations, untrusted `!confirm` is ignored.

### T4: Agent review mode
- `AgentRequest.review: bool`. `ClaudeRunner.build_options` for review uses tools `Read`/`Glob`/`Grep`, the `review` MCP server with `submit_review` (JSON schema: summary string, comments array of `{path, line, body}`), `max_turns=review_max_turns`, and the review system prompt addendum. `path_allowed` rejects web tools when review is set.
- `AgentResult.review_draft: ReviewDraft | None`
- `EchoRunner`: when `review`, it finds `pr-*/DIFF.patch` in the workdir and drafts one comment on the first commentable line.
- `Dispatcher.submit(req, timeout_s=None)` override for reviews.
- Tests: tool lists for review vs normal runs; web tools are denied by the fence in review; the draft is captured from the tool; EchoRunner review contract.

### T5: App wiring + config + image
- Config: `GITHUB_APP_ID`, `GITHUB_APP_KEY_PATH`, `GITHUB_API`, `GITHUB_GIT_BASE`, `REVIEW_TIMEOUT_S`, `REVIEW_MAX_TURNS`, `REVIEW_MAX_DIFF_BYTES`.
- `App`, for `RunReview`:
  1. Acknowledge.
  2. Token, PR, and the closed/merged check.
  3. Diff with the size check.
  4. `prepare_workspace`, then `state.start_review`.
  5. Dispatch a review run.
  6. Validate the draft, store it, and post it.
  - Follow-ups in review threads run with `review=True`. A new draft replaces the pending one and is re-posted.
- `App`, for `PublishReview`: pending draft → current head SHA check → `create_comment_review` → reply with links → `clear_draft`.
- `__main__`: build the `GitHubClient` when configured.
- Dockerfile: install `git`.
- Tests: App with a fake chat, the fake GitHub and a bare repo: the review is posted with the link; publish posts a COMMENT; the head-moved refusal; the no-access reply; follow-ups are review-mode.

### T6: Integration (Synapse + fake GitHub) + docs
- The integration harness starts the fake GitHub on a random port with a bare repo. Cases from the spec's integration list.
- README: GitHub App setup, the review commands, the security model update. Retitle #11.
- Run an independent security review of M2 and fix its confirmed findings before closing the milestone.
