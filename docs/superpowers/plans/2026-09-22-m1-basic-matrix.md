# M1: Basic Matrix Functionality — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Each task maps to one GitHub issue in milestone "M1: Basic Matrix (MVP)" and ships as one PR that merges only when CI is green.

**Goal:** A containerized Matrix bot, backed by Claude Code, that joins allowed rooms, answers @mentions in threads with per-thread memory, can join/follow existing threads, and has a single superuser who manages a user/room allowlist from chat.

**Architecture:** A single asyncio process. `matrix_client.py` wraps matrix-nio (E2EE via vodozemac) and converts nio events into plain dataclasses (`events.py`). `router.py` is pure: it takes an event plus state and returns a list of actions. `app.py` executes those actions against a `ChatClient` protocol and an `AgentRunner` protocol. The real runner uses `claude-agent-sdk`; a fake `EchoRunner` is used in integration tests.

**Tech Stack:** Python 3.12, uv, matrix-nio[e2e] 0.26 (vodozemac), claude-agent-sdk 0.2.x (bundles Claude Code CLI), matrix-commander 8 (setup and debugging), SQLite, pytest + pytest-asyncio, ruff, Docker Compose, Synapse (dev/test), GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-09-22-matrix-claude-bot-design.md`

## Global Constraints

- Python `>=3.12`; container base `python:3.12-slim`.
- One process owns the nio client and E2EE store. matrix-commander never runs at the same time as the daemon against `/data`.
- `SUPERUSER` comes only from the environment; nothing in chat can change it.
- Admin changes require a *trusted superuser event*: sender == `SUPERUSER`, the event was encrypted, and the sending device is verified by the bot.
- `!`-prefixed messages from anyone else are dropped and never reach Claude.
- Claude tools in M1: `Read`, `Glob`, `Grep`, `WebFetch`, `WebSearch`, plus `mcp__admin__propose_allowlist_change` in superuser sessions only. No `Bash`, `Edit` or `Write`. Set them with `ClaudeAgentOptions.tools` and keep `allowed_tools` empty, so every call goes through `can_use_tool`.
- `can_use_tool` denies any path outside `/work/threads/<sha256(thread_key)[:16]>/`.
- No-reply sentinel: a reply that is exactly `<no-reply/>` (after strip) is not posted.
- Limits: 2 concurrent runs globally, 1 per thread, 300 s timeout, `max_turns=30`.
- Proposal TTL: 86400 s.
- Paths: `/data/credentials.json`, `/data/store/`, `/data/state.db`, `/work/threads/…`, `/home/bot/.claude`.
- Every PR: `ruff check`, `ruff format --check`, `pytest` green in CI before merge.

## File Structure

```
pyproject.toml                    # uv project, deps, ruff + pytest config
src/matrix_claude_bot/
  __init__.py
  config.py        # Config dataclass + load_config(env)
  state.py         # SQLite State: allowlist, sessions, follows, proposals, processed
  access.py        # Access policy (pure, over State)
  commands.py      # ! admin command parse/execute
  events.py        # Message / Reaction / Invite dataclasses + Action dataclasses
  router.py        # Router.handle(event) -> list[Action]   (pure)
  agent.py         # AgentRequest/AgentResult, ClaudeRunner, EchoRunner, Dispatcher, path fence
  prompts.py       # SYSTEM_PROMPT, format_turn, format_history
  app.py           # App: executes actions via ChatClient + Dispatcher
  matrix_client.py # NioChatClient: nio <-> events, send/typing/history/join
  setup_cli.py     # `python -m matrix_claude_bot.setup_cli login|trust|devices|verify`
  __main__.py      # entrypoint: load config, run App
tests/
  unit/…           # one test file per module
  integration/…    # against dev Synapse, EchoRunner
docker/
  Dockerfile
  synapse/         # homeserver.yaml template + generate script for dev/CI
compose.yaml
.github/workflows/ci.yml
```

---

### Task 1: Project scaffold and CI  (issue: "Scaffold project + CI")

**Files:** `pyproject.toml`, `src/matrix_claude_bot/__init__.py`, `tests/unit/test_smoke.py`, `.github/workflows/ci.yml`, `.gitignore`, `README.md`, spec amendment (libolm → vodozemac).

**Produces:** `uv sync`, `uv run pytest`, and `uv run ruff check` work; CI job `lint-test` runs on PRs and on pushes to `main`.

- [ ] `uv init --lib --package`, set `requires-python = ">=3.12"`, add deps `matrix-nio[e2e]>=0.26`, `claude-agent-sdk>=0.2.157`, `markdown>=3.6`; dev group `pytest`, `pytest-asyncio`, `ruff`.
- [ ] pytest config: `asyncio_mode = "auto"`, `testpaths = ["tests/unit"]`; `integration` marker registered.
- [ ] `tests/unit/test_smoke.py`: `import matrix_claude_bot` and assert `__version__`.
- [ ] CI `.github/workflows/ci.yml`: on `pull_request` and `push: main`; job `lint-test` using `astral-sh/setup-uv`, `uv sync --locked`, `uv run ruff check`, `uv run ruff format --check`, `uv run pytest`.
- [ ] Amend the spec: nio 0.26 uses vodozemac (Rust wheels), not libolm; Python 3.12 is kept as a conservative pin.
- [ ] PR, CI green, merge.

### Task 2: Container, dev Synapse, and store-compat spike  (issue: "Dockerfile + compose + dev Synapse + setup login spike")

**Files:** `docker/Dockerfile`, `compose.yaml`, `docker/synapse/generate.sh`, `docker/synapse/homeserver.override.yaml`, `src/matrix_claude_bot/setup_cli.py`, `scripts/dev-register.sh`, CI job `docker-build`.

**Produces:**
- Image `matrix-claude-bot` with a non-root user `bot`, `uv`-installed package, and `matrix-commander`.
- Compose services `bot`, `setup` (profile `tools`), `synapse` and `element` (profile `dev`). Volumes `data`, `claude-home`, `work`, `synapse-data`.
- `setup_cli.py` subcommands:
  - `login --homeserver URL --user ID --password-env VAR --device-name NAME`: nio password login; writes `/data/credentials.json` `{homeserver, user_id, device_id, access_token}` (the same keys matrix-commander uses) and creates `/data/store/`; uploads keys.
  - `devices USER_ID`: runs keys_query and prints device IDs, ed25519 fingerprints and trust state.
  - `trust USER_ID DEVICE_ID FINGERPRINT`: verifies the device locally, but only if the fingerprint matches.
  - `verify`: interactive emoji SAS verification. It waits for an incoming request and shows the emoji for confirmation.
- A function `open_client(cfg) -> nio.AsyncClient` in `matrix_client.py` that both the daemon and setup use: `AsyncClientConfig(store_sync_tokens=True, encryption_enabled=True)`, `store_path=/data/store`, `restore_login(...)`.

**Spike question (record the answer in the PR):** can a store created by `matrix-commander --login` be opened with `open_client` and used to send and decrypt E2EE messages? Test it against the dev Synapse. If it works, document matrix-commander as an alternative login path. If it doesn't, `setup_cli login` is the only supported path. Either way, the documented setup UX is `docker compose run --rm setup <cmd>`.

- [ ] Dockerfile: `python:3.12-slim`, `uv sync --locked --no-dev`, `pip install matrix-commander`, `useradd bot`, `WORKDIR /app`, `ENTRYPOINT ["python","-m","matrix_claude_bot"]`.
- [ ] Synapse dev config: `enable_registration: false`, `registration_shared_secret` from env, server_name `localhost`, sqlite; `generate.sh` runs synapse `generate` once.
- [ ] `scripts/dev-register.sh`: `register_new_matrix_user` for `@bot:localhost` and `@admin:localhost`.
- [ ] Unit test `tests/unit/test_setup_cli.py`: the credentials file round-trips; `trust` refuses a fingerprint mismatch (fake device store).
- [ ] Manual check against dev Synapse: login, then `devices @bot:localhost`. Run the spike and write the result in the PR description.
- [ ] CI job `docker-build`: `docker build -f docker/Dockerfile .`
- [ ] PR, CI green, merge.

### Task 3: Config and State  (issue: "Config + SQLite state")

**Files:** `config.py`, `state.py`, `tests/unit/test_config.py`, `tests/unit/test_state.py`.

**Produces:**
```python
@dataclass(frozen=True)
class Config:
    homeserver: str; bot_user_id: str; bot_display_name: str; superuser: str
    data_dir: Path = Path("/data"); work_dir: Path = Path("/work")
    agent: Literal["claude", "echo"] = "claude"
    max_concurrent_runs: int = 2; run_timeout_s: int = 300; max_turns: int = 30
    proposal_ttl_s: int = 86400
def load_config(env: Mapping[str, str]) -> Config   # raises ConfigError listing every missing/invalid var

Kind = Literal["user", "room"]
@dataclass(frozen=True)
class Proposal: event_id: str; room_id: str; action: Literal["allow","deny"]; kind: Kind; target: str; created_at: float
class State:
    def __init__(self, path: Path | str)            # ":memory:" allowed; creates schema
    def allow(self, kind: Kind, target: str) -> bool     # True if newly added
    def deny(self, kind: Kind, target: str) -> bool      # True if removed
    def is_allowed(self, kind: Kind, target: str) -> bool
    def allowlist(self) -> dict[Kind, list[str]]         # sorted
    def get_session(self, thread_key: str) -> str | None
    def set_session(self, thread_key: str, session_id: str) -> None
    def follow(self, thread_key: str) -> None; def unfollow(self, thread_key: str) -> bool
    def is_followed(self, thread_key: str) -> bool
    def add_proposal(self, p: Proposal) -> None
    def take_proposal(self, event_id: str, now: float, ttl_s: int) -> Proposal | None  # deletes it; None if missing or expired
    def mark_processed(self, event_id: str) -> bool      # True the first time
def thread_key(room_id: str, root_event_id: str) -> str   # f"{room_id}|{root_event_id}"
```
Tests: required env vars; bad ints are rejected; `allow` is idempotent; `deny` of a missing entry returns False; state persists across reopen (tmp file); sessions set/get/overwrite; follow/unfollow; `take_proposal` returns once, then None; an expired proposal returns None and is deleted; `mark_processed` is True then False.

### Task 4: Access policy and admin commands  (issue: "Access policy + ! admin commands")

**Files:** `access.py`, `commands.py`, tests.

**Produces:**
```python
class Access:
    def __init__(self, state: State, superuser: str)
    def is_superuser(self, user_id: str) -> bool
    def is_trusted_superuser(self, user_id: str, *, encrypted: bool, verified: bool) -> bool
    def can_invite(self, inviter: str, room_id: str) -> bool   # superuser, allowed user, or allowed room
    def may_use(self, room_id: str, user_id: str) -> bool      # allowed room, allowed user, or superuser

@dataclass(frozen=True)
class Command: action: Literal["allow","deny","allowlist","proposals"]; kind: Kind | None = None; target: str | None = None
def parse_command(body: str) -> Command | None   # None if not "!..." ; raises CommandError(usage) for malformed "!..." input
def execute_command(cmd: Command, *, state: State, room_id: str, now: float, ttl_s: int) -> str   # "here" -> room_id; reply text
```
Validation: user targets match `^@[^:\s]+:\S+$`; room targets match `^![^:\s]+:\S+$` or `here`. `!deny user <superuser>` is refused.

Tests: every row of the spec's security cases that falls under access/commands: non-superuser rejected; unencrypted rejected; unverified rejected; `here` resolves; malformed input gives usage text; `!allowlist` output format; `!proposals` lists only non-expired proposals.

### Task 5: Events and Router  (issue: "Event model + pure router")

**Files:** `events.py`, `router.py`, `tests/unit/test_router.py`.

**Produces:**
```python
@dataclass(frozen=True)
class Message: room_id: str; event_id: str; sender: str; body: str; thread_root: str | None
    mentions: tuple[str, ...]; encrypted: bool; verified: bool; is_dm: bool
@dataclass(frozen=True)
class Reaction: room_id: str; event_id: str; sender: str; relates_to: str; key: str; encrypted: bool; verified: bool
@dataclass(frozen=True)
class Invite: room_id: str; inviter: str
Event = Message | Reaction | Invite

@dataclass(frozen=True) class Reply: room_id: str; thread_root: str; text: str
@dataclass(frozen=True) class JoinRoom: room_id: str
@dataclass(frozen=True) class RejectInvite: room_id: str
@dataclass(frozen=True) class RunAgent: room_id: str; thread_root: str; sender: str; body: str; superuser: bool; backfill: bool
Action = Reply | JoinRoom | RejectInvite | RunAgent

class Router:
    def __init__(self, cfg: Config, state: State, access: Access, clock: Callable[[], float] = time.time)
    def handle(self, ev: Event) -> list[Action]
```
Rules, in the spec's flow order: skip own events; skip events already in `mark_processed`; invites; `!` commands; ✅ reactions on proposals; room gate; thread key (`thread_root or event_id`); trigger = mentioned (bot id in `mentions`, or bot id / display name in body, case-insensitive) or `is_dm` or followed; `join`/`leave` words right after the mention (`@bot join`, `bot: leave`), where join → follow + `RunAgent(backfill=True)` and leave → unfollow + Reply; otherwise `RunAgent`. An allowed user's invite also adds the room to the allowlist, as a side effect in the router via `state.allow`.

Tests: one per rule and per spec security case, plus thread-key rules and DM behavior.

### Task 6: Agent runner and dispatcher  (issue: "Claude agent runner + dispatcher")

**Files:** `agent.py`, `prompts.py`, `tests/unit/test_agent.py`.

**Produces:**
```python
@dataclass(frozen=True)
class ProposedChange: action: Literal["allow","deny"]; kind: Kind; target: str
@dataclass(frozen=True)
class AgentRequest: thread_key: str; prompt: str; resume: str | None; superuser: bool; workdir: Path
@dataclass
class AgentResult: text: str | None; session_id: str | None; error: str | None = None
    proposals: list[ProposedChange] = field(default_factory=list)
class AgentRunner(Protocol):
    async def run(self, req: AgentRequest) -> AgentResult
class EchoRunner:   # test fake: text=f"echo: {last line of prompt}", session_id=f"echo-{thread_key}"; "<no-reply/>" if prompt contains "shh"; ProposedChange if prompt contains "propose allow user @x:y"
class ClaudeRunner:
    def __init__(self, cfg: Config)
    async def run(self, req: AgentRequest) -> AgentResult
def path_allowed(tool_name: str, tool_input: dict, workdir: Path) -> bool
def workdir_for(cfg: Config, thread_key: str) -> Path   # cfg.work_dir/"threads"/sha256[:16], created
class Dispatcher:
    def __init__(self, runner: AgentRunner, *, max_concurrent: int, timeout_s: float)
    async def submit(self, req: AgentRequest) -> AgentResult   # per-thread lock, global semaphore, timeout -> AgentResult(error="timeout")
NO_REPLY = "<no-reply/>"
```
ClaudeRunner details: `query(prompt=<async iterable yielding one user message>, options=ClaudeAgentOptions(tools=[…], allowed_tools=[], system_prompt=SYSTEM_PROMPT, cwd=workdir, resume=req.resume, max_turns=cfg.max_turns, can_use_tool=fence, mcp_servers={"admin": server} if superuser, setting_sources=[]))`. Collect the last `ResultMessage` for `.result`, `.session_id` and `.is_error`. Proposal tool: `@tool("propose_allowlist_change", …, {"action": str, "kind": str, "target": str})` appends to a per-run list and returns "Proposed; awaiting superuser ✅". `path_allowed` checks `file_path`/`path` keys for Read/Glob/Grep (resolved, must be under workdir); WebFetch/WebSearch always allowed; mcp admin tool allowed; everything else denied.

Tests: `path_allowed` matrix (inside, `..` escape, symlink escape, `/data`, missing path means workdir); Dispatcher serializes the same thread, runs different threads in parallel up to the limit, timeout gives an error result; the NO_REPLY constant; `EchoRunner` contract. `ClaudeRunner` option-building is tested through a pure `build_options(req, cfg, proposals_sink)` helper: tools list, empty allowed_tools, mcp server only when superuser, resume passed through.

### Task 7: Matrix client adapter + App wiring  (issue: "nio adapter + app loop")

**Files:** `matrix_client.py` (extends Task 2), `app.py`, `__main__.py`, `tests/unit/test_app.py`, `tests/unit/test_matrix_convert.py`.

**Produces:**
```python
class ChatClient(Protocol):
    user_id: str
    async def send_reply(self, room_id: str, thread_root: str, text: str) -> str      # returns event_id; markdown->HTML, m.thread relation, chunking at 30k chars
    async def set_typing(self, room_id: str, on: bool) -> None
    async def join(self, room_id: str) -> None
    async def reject(self, room_id: str) -> None
    async def thread_history(self, room_id: str, root: str, limit: int = 50) -> list[tuple[str, str]]  # (sender, body), oldest first, includes root
class NioChatClient(ChatClient):
    def __init__(self, cfg: Config); async def start(self, on_event: Callable[[Event], Awaitable[None]]) -> None
    # first sync with full_state, callbacks registered after it (skips backlog), then sync_forever; auto keys_query; to-device SAS not handled here
def to_message(room, nio_event, bot_user_id) -> Message | None      # pure conversion, handles m.thread + m.mentions + encrypted/verified
def to_reaction(room, nio_event) -> Reaction | None
class App:
    def __init__(self, cfg, state, router, dispatcher, chat: ChatClient)
    async def on_event(self, ev: Event) -> None   # router.handle -> execute actions; RunAgent spawned as task
```
App RunAgent execution: typing on; if backfill, `thread_history` → `format_history`; `resume = state.get_session(key)`; `dispatcher.submit`; typing off; save the session; if error, Reply `⚠️ run failed: {error}`; if text is not NO_REPLY, Reply; for each proposal, send "Proposed: `!allow user @x` — react ✅ to apply" and `state.add_proposal` keyed by the sent event id.

Tests: App with a fake ChatClient + EchoRunner: mention → reply in thread; follow-up resumes the same session; no-reply is suppressed; error message format; proposal message recorded; backfill history included in the prompt. The conversion tests use hand-built nio event dicts (`RoomMessageText.from_dict`).

### Task 8: Integration test on dev Synapse  (issue: "E2EE integration test + CI job")

**Files:** `tests/integration/conftest.py`, `tests/integration/test_e2e.py`, CI job `integration`.

The test starts the bot in-process with `agent="echo"` against a Synapse service container, plus a second nio client acting as `@admin:localhost` (the superuser). Each side trusts the other's device via `verify_device`, which is equivalent to `setup trust`. Cases:
1. Admin creates an **encrypted** room and invites the bot → bot joins.
2. Admin sends `@bot hello` → bot replies in a thread rooted at that message with `echo: …`; the reply decrypts on the admin side.
3. A follow-up in the thread → same `echo-<key>` session.
4. `!allow user @carol:localhost` → confirmation; `!allowlist` shows it.
5. A second user, `@carol`, not allowed, invites the bot to a new room → rejected; after `!allow user`, their invite is accepted.
6. Existing thread, `@bot join` → the bot follows it and answers un-mentioned messages; `shh` → no reply; `@bot leave` → stops.
7. A proposal flow: admin sends "propose allow user @dave:localhost" → a proposal message appears; ✅ from admin → dave is allowed.

CI: a service container `matrixdotorg/synapse` with the generated config; users registered with the shared secret; `uv run pytest -m integration tests/integration`.

### Task 9: Real-Claude smoke test + runbook  (issue: "Smoke test with real Claude + README runbook")

**Files:** `README.md` (setup + ops runbook), `.env.example`.

- [ ] Run `docker compose --profile dev up`, register users, `setup login`, `setup trust`, and `bot` with `agent=claude` using `CLAUDE_CODE_OAUTH_TOKEN`; from Element (dev profile) mention the bot in an encrypted room and confirm a real Claude reply. Confirm the tool fence by asking it to read `/data/credentials.json`; that must be refused.
- [ ] Record the results in the PR.
- [ ] README: architecture paragraph, setup steps (dev and real homeserver), admin command reference, security model, known M2 gap.

---

## Self-review notes

Spec coverage: access control (T4, T5), proposals (T5–T7), verified devices (T2 trust/verify, T4), event flow (T5, T7), Claude runtime (T6), container/compose/dev Synapse (T2), testing (every task; T8 integration), CI (T1, T2, T8). The M2 credential-isolation gap is tracked as a separate issue in milestone M2.
