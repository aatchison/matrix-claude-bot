"""matrix-nio client construction shared by the daemon and setup commands."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from nio import AsyncClient, AsyncClientConfig


@dataclass(frozen=True)
class Credentials:
    """Same keys matrix-commander writes to credentials.json."""

    homeserver: str
    user_id: str
    device_id: str
    access_token: str


def load_credentials(path: Path) -> Credentials:
    data = json.loads(path.read_text())
    return Credentials(
        homeserver=data["homeserver"],
        user_id=data["user_id"],
        device_id=data["device_id"],
        access_token=data["access_token"],
    )


def save_credentials(path: Path, creds: Credentials) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(asdict(creds), f, indent=2)


def client_config() -> AsyncClientConfig:
    return AsyncClientConfig(store_sync_tokens=True, encryption_enabled=True)


def open_client(creds: Credentials, store_path: Path) -> AsyncClient:
    """Build a logged-in client backed by the persistent E2EE store."""
    store_path.mkdir(parents=True, exist_ok=True)
    client = AsyncClient(
        creds.homeserver,
        creds.user_id,
        device_id=creds.device_id,
        store_path=str(store_path),
        config=client_config(),
    )
    client.restore_login(creds.user_id, creds.device_id, creds.access_token)
    return client
