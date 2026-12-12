"""No browser, real credentials or external requests."""

import getpass
import os
import stat
import warnings
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dbxpull.cli import run_auth, validate_and_connect
from dbxpull.config import Config, save_credentials

SECRET = "xQ7z-secret"
CODE = "aR5y-code"
REFRESH = "yD8x-refresh"
ACCESS = "qT6p-access"


@pytest.fixture
def auth(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith("DROPBOX_"):
            monkeypatch.delenv(key)
    flow = Mock()
    flow.return_value.start.return_value = "https://www.dropbox.com/oauth2/authorize"
    flow.return_value.finish.return_value = SimpleNamespace(
        refresh_token=REFRESH, access_token=ACCESS
    )
    monkeypatch.setattr("dropbox.DropboxOAuth2FlowNoRedirect", flow)
    hidden = Mock(side_effect=[SECRET, CODE])
    monkeypatch.setattr(getpass, "getpass", hidden)
    return tmp_path / ".env", flow, hidden


def assert_private(capsys, caplog, *extra):
    out, err = capsys.readouterr()
    for value in (SECRET, CODE, REFRESH, ACCESS):
        assert value[:4] not in out + err + caplog.text + "".join(extra)


@pytest.mark.parametrize("answer", ["", "n", "yes"])
def test_save_requires_explicit_consent(auth, monkeypatch, capsys, caplog, answer):
    path, flow, hidden = auth
    monkeypatch.setattr("builtins.input", Mock(side_effect=["app-key", answer]))
    assert run_auth() == 0
    assert hidden.call_count == 2
    flow.assert_called_once_with("app-key", SECRET, token_access_type="offline")
    flow.return_value.finish.assert_called_once_with(CODE)
    assert path.exists() == (answer == "yes")
    if path.exists():
        assert Config.from_env().refresh_token == REFRESH
        if os.name == "posix":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert_private(capsys, caplog, repr(Config.from_env()))


def test_existing_settings_and_legacy_token_survive(auth, monkeypatch, capsys, caplog):
    path, _, hidden = auth
    other = f'# first\r\nDROPBOX_ACCESS_TOKEN="{ACCESS}"\r\nOTHER=keep me\r\n'
    path.write_bytes(
        (
            other + f'DROPBOX_APP_KEY=key\r\nDROPBOX_APP_SECRET = "{SECRET}"\r\n'
            "DROPBOX_REFRESH_TOKEN=old\r\nDROPBOX_REFRESH_TOKEN=stale\r\n"
            "DROPBOX_BACKUP_DEST=/archive"
        ).encode()
    )
    path.chmod(0o644)
    monkeypatch.setattr("builtins.input", Mock(side_effect=["", "", "y"]))
    hidden.side_effect = [CODE]
    assert run_auth() == 0
    assert path.read_bytes().startswith(other.encode())
    assert path.read_text().count("DROPBOX_REFRESH_TOKEN=") == 1
    config = Config.from_env()
    assert config.has_refresh_token_auth() and config.has_legacy_token_auth()
    assert config.dest_root == "/archive" and config.refresh_token == REFRESH
    assert "OTHER" not in os.environ or os.environ["OTHER"] != "keep me"
    assert "DROPBOX_APP_SECRET" not in os.environ
    monkeypatch.setenv("DROPBOX_BACKUP_DEST", "/override")
    assert Config.from_env().dest_root == "/override"
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert_private(capsys, caplog, repr(config))


@pytest.mark.parametrize("stage", ["start", "finish", "save", "no_token", "unavailable"])
def test_auth_errors_are_private(auth, monkeypatch, capsys, caplog, stage):
    path, flow, hidden = auth
    monkeypatch.setattr("builtins.input", Mock(side_effect=["app-key", "yes"]))
    error = OSError(" ".join((SECRET, CODE, REFRESH, ACCESS)))
    if stage == "save":
        monkeypatch.setattr(os, "replace", Mock(side_effect=error))
        path.write_text("OTHER=keep\n")
    elif stage == "no_token":
        flow.return_value.finish.return_value.refresh_token = None
    elif stage == "unavailable":

        def fallback(*_):
            warnings.warn("visible input", getpass.GetPassWarning, stacklevel=2)
            raise AssertionError("Should never read echoed input")

        hidden.side_effect = fallback
    else:
        getattr(flow.return_value, stage).side_effect = RuntimeError(str(error))
    assert run_auth() == 1
    if stage == "save":
        assert path.read_text() == "OTHER=keep\n"
    else:
        assert not path.exists()
    assert not list(path.parent.glob(".dbxpull-env-*"))
    assert_private(capsys, caplog)


@pytest.mark.parametrize("kind", ["symlink", "dangling", "hardlink", "directory"])
def test_refuses_redirected_config(auth, kind):
    path, _, _ = auth
    target = path.with_name("other")
    if kind != "dangling":
        target.write_text("keep")
    if kind == "directory":
        path.mkdir()
    elif kind == "hardlink":
        os.link(target, path)
    else:
        path.symlink_to(target)
    with pytest.raises(ValueError):
        Config.from_env()
    with pytest.raises(ValueError):
        save_credentials(path, "key", SECRET, REFRESH)
    assert not target.exists() if kind == "dangling" else target.read_text() == "keep"


def test_rejects_injected_setting(auth):
    path, _, _ = auth
    with pytest.raises(ValueError):
        save_credentials(path, "key", SECRET + "\nOTHER=value", REFRESH)
    assert not path.exists()


def test_legacy_connection_failure_is_private(auth, capsys, caplog, monkeypatch):
    path, _, _ = auth
    client = Mock()
    client.return_value.users_get_current_account.side_effect = RuntimeError(ACCESS)
    monkeypatch.setattr("dropbox.Dropbox", client)
    with pytest.raises(SystemExit):
        validate_and_connect(Config(access_token=ACCESS, dest_root=str(path.parent)))
    assert client.call_args.kwargs["oauth2_access_token"] == ACCESS
    assert_private(capsys, caplog)


@pytest.mark.parametrize("link", ["hard", "symbolic"])
def test_log_cannot_redirect_to_credentials(auth, link):
    from dbxpull.cli import setup_logging

    path, _, _ = auth
    path.write_text("keep")
    log = path.with_name("dbxpull.log")
    if link == "hard":
        os.link(path, log)
    else:
        log.symlink_to(path)
    with pytest.raises(OSError):
        setup_logging(log)
    assert path.read_text() == "keep"


def test_unattended_pull_needs_a_destination(auth, capsys):
    from dbxpull.cli import main

    assert main(Config(access_token=ACCESS), yes=True) == 1
    assert "DROPBOX_BACKUP_DEST" in capsys.readouterr().out
