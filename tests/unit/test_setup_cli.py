import stat

from nio.crypto import OlmDevice

from matrix_claude_bot.matrix_client import Credentials, load_credentials, save_credentials
from matrix_claude_bot.setup_cli import fingerprint_matches, main


def test_credentials_round_trip_and_mode(tmp_path):
    path = tmp_path / "sub" / "credentials.json"
    creds = Credentials("http://hs", "@bot:x", "DEV", "tok")
    save_credentials(path, creds)
    assert load_credentials(path) == creds
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_fingerprint_comparison_ignores_spacing():
    device = OlmDevice("@a:x", "DEV", {"ed25519": "AbCdEf123", "curve25519": "c"})
    assert fingerprint_matches(device, "AbCd Ef12 3")
    assert not fingerprint_matches(device, "AbCdEf124")
    assert not fingerprint_matches(device, "abcdef123")


def test_login_refuses_to_overwrite(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("matrix_claude_bot.setup_cli.DATA_DIR", tmp_path)
    (tmp_path / "credentials.json").write_text("{}")
    monkeypatch.setenv("BOT_PASSWORD", "x")
    assert main(["login", "--homeserver", "http://hs", "--user", "@bot:x"]) == 1
    assert "already exists" in capsys.readouterr().err
