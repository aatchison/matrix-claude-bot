"""One-off setup commands. Run while the daemon is stopped.

python -m matrix_claude_bot.setup_cli login --homeserver URL --user @bot:hs
python -m matrix_claude_bot.setup_cli devices @admin:hs
python -m matrix_claude_bot.setup_cli trust @admin:hs DEVICEID FINGERPRINT
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

from nio import AsyncClient, LoginResponse
from nio.crypto import OlmDevice

from matrix_claude_bot.matrix_client import (
    Credentials,
    client_config,
    load_credentials,
    open_client,
    save_credentials,
)

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))


def normalize_fingerprint(value: str) -> str:
    return "".join(value.split())


def fingerprint_matches(device: OlmDevice, fingerprint: str) -> bool:
    return normalize_fingerprint(device.ed25519) == normalize_fingerprint(fingerprint)


async def login(homeserver: str, user: str, password: str, device_name: str) -> int:
    creds_path = DATA_DIR / "credentials.json"
    if creds_path.exists():
        print(f"{creds_path} already exists; remove it to log in again.", file=sys.stderr)
        return 1
    store = DATA_DIR / "store"
    store.mkdir(parents=True, exist_ok=True)
    client = AsyncClient(homeserver, user, store_path=str(store), config=client_config())
    try:
        resp = await client.login(password, device_name=device_name)
        if not isinstance(resp, LoginResponse):
            print(f"login failed: {resp}", file=sys.stderr)
            return 1
        save_credentials(
            creds_path, Credentials(homeserver, resp.user_id, resp.device_id, resp.access_token)
        )
        if client.should_upload_keys:
            await client.keys_upload()
        print(f"logged in as {resp.user_id}, device {resp.device_id}")
        print(f"bot fingerprint (ed25519): {client.olm.account.identity_keys['ed25519']}")
        return 0
    finally:
        await client.close()


async def _query_devices(client: AsyncClient, user_id: str) -> dict[str, OlmDevice]:
    client.olm.users_for_key_query.add(user_id)
    await client.keys_query()
    return {d.device_id: d for d in client.device_store.active_user_devices(user_id)}


async def devices(user_id: str) -> int:
    client = open_client(load_credentials(DATA_DIR / "credentials.json"), DATA_DIR / "store")
    try:
        found = await _query_devices(client, user_id)
        if not found:
            print(f"no devices found for {user_id}")
            return 1
        for device in found.values():
            state = "verified" if device.verified else "unverified"
            print(f"{device.device_id}\t{device.ed25519}\t{state}\t{device.display_name or ''}")
        return 0
    finally:
        await client.close()


async def trust(user_id: str, device_id: str, fingerprint: str) -> int:
    client = open_client(load_credentials(DATA_DIR / "credentials.json"), DATA_DIR / "store")
    try:
        device = (await _query_devices(client, user_id)).get(device_id)
        if device is None:
            print(f"device {device_id} not found for {user_id}", file=sys.stderr)
            return 1
        if not fingerprint_matches(device, fingerprint):
            print(
                f"fingerprint mismatch for {device_id}: server says {device.ed25519}",
                file=sys.stderr,
            )
            return 1
        client.verify_device(device)
        print(f"trusted {user_id} {device_id}")
        return 0
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="setup")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("login", help="password login; writes credentials.json and the E2EE store")
    p.add_argument("--homeserver", default=os.environ.get("HOMESERVER"))
    p.add_argument("--user", default=os.environ.get("BOT_USER_ID"))
    p.add_argument("--password-env", default="BOT_PASSWORD", help="env var holding the password")
    p.add_argument("--device-name", default="matrix-claude-bot")
    p = sub.add_parser("devices", help="list a user's devices and fingerprints")
    p.add_argument("user_id")
    p = sub.add_parser("trust", help="verify a device after checking its fingerprint")
    p.add_argument("user_id")
    p.add_argument("device_id")
    p.add_argument("fingerprint", help="ed25519 session key, spaces allowed")
    args = parser.parse_args(argv)

    if args.cmd == "login":
        if not args.homeserver or not args.user:
            parser.error("--homeserver and --user (or HOMESERVER/BOT_USER_ID) are required")
        password = os.environ.get(args.password_env) or getpass.getpass("bot password: ")
        return asyncio.run(login(args.homeserver, args.user, password, args.device_name))
    if args.cmd == "devices":
        return asyncio.run(devices(args.user_id))
    return asyncio.run(trust(args.user_id, args.device_id, args.fingerprint))


if __name__ == "__main__":
    sys.exit(main())
