"""Launch a stdio MCP server with only its declared environment.

    python -m matrix_claude_bot.mcp_launch --home DIR --keep NAME ... -- COMMAND ARGS...

The Claude CLI starts stdio MCP servers with its own environment merged in,
which includes the model credentials. This wrapper keeps only PATH, a
per-server HOME, and the variables named with --keep. That stops accidental
leaks (packages that log or report their environment). It doesn't isolate
hostile code, which runs as the same OS user; only use stdio MCPs you trust.
"""

from __future__ import annotations

import os
import sys


def filtered_env(environ: dict[str, str], keep: list[str], home: str) -> dict[str, str]:
    env = {k: environ[k] for k in keep if k in environ}
    env["PATH"] = environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = home
    return env


def parse(argv: list[str]) -> tuple[str, list[str], list[str]]:
    if "--" not in argv:
        raise SystemExit("usage: mcp_launch --home DIR [--keep NAME]... -- COMMAND [ARGS...]")
    split = argv.index("--")
    opts, command = argv[:split], argv[split + 1 :]
    if not command:
        raise SystemExit("mcp_launch: missing command")
    home, keep = "/tmp", []
    it = iter(opts)
    for opt in it:
        if opt == "--home":
            home = next(it)
        elif opt == "--keep":
            keep.append(next(it))
        else:
            raise SystemExit(f"mcp_launch: unknown option {opt}")
    return home, keep, command


def main() -> None:
    home, keep, command = parse(sys.argv[1:])
    os.makedirs(home, mode=0o700, exist_ok=True)
    os.execvpe(command[0], command, filtered_env(dict(os.environ), keep, home))


if __name__ == "__main__":
    main()
