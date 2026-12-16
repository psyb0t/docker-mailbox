"""Duration configuration and IMAP socket timeout behavior."""

import json
import logging
import socketserver
import threading
from pathlib import Path
from unittest.mock import Mock

import imap_mock
import pytest
from pydantic import ValidationError

from mailboxd import imap_client
from mailboxd.config import ConfigError, ImapConfig, load_config


def config(**values) -> ImapConfig:
    return ImapConfig(host="mail.invalid", username="u", password="REPLACE_ME", **values)


def test_default_timeout() -> None:
    assert config().timeout == "30s"
    assert config().timeout_seconds == 30


@pytest.mark.parametrize(
    "duration,seconds",
    [
        ("30s", 30),
        ("1m30s", 90),
        ("1.5s", 1.5),
        ("250ms", 0.25),
        ("1ms", 0.001),
        ("0.001s", 0.001),
        ("1h", 3600),
        ("60m", 3600),
        ("1m0.5s250ms", 60.75),
        ("30s1m", 90),
    ],
)
def test_duration_config(duration: str, seconds: float) -> None:
    cfg = config(timeout=duration)
    assert cfg.timeout_seconds == seconds
    assert ImapConfig.model_validate_json(cfg.model_dump_json()).timeout == duration


@pytest.mark.parametrize(
    "duration",
    [
        None,
        True,
        30,
        1.5,
        [],
        {},
        "",
        "30",
        " 30s",
        "30s ",
        "1m 30s",
        "0s",
        "-1s",
        "+1s",
        "0.5ms",
        "1h1ms",
        "3600.001s",
        "1d",
        "30S",
        "NaN",
        "infs",
        "1e3s",
        "３０s",
        "1s\n",
        "1s\x00",
        "1s;LOGOUT",
        "9" * 63 + "h",
        "0" * 64 + "s",
        "1.2.3s",
        "1h0.000000000000000000000000000001s",
        "0.000999999999999999999999999999s",
    ],
)
def test_invalid_timeout(duration: object) -> None:
    with pytest.raises(ValidationError):
        config(timeout=duration)


def test_yaml_timeout_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MB_TEST_TIMEOUT", "1m30s")
    path = tmp_path / "config.yaml"
    path.write_text(
        "mailboxes:\n"
        "  - name: slow\n"
        "    imap: {host: i, username: u, password: REPLACE_ME, timeout: '${MB_TEST_TIMEOUT}'}\n"
        "  - name: normal\n"
        "    imap: {host: i, username: u, password: REPLACE_ME}\n"
    )
    slow, normal = load_config(str(path)).mailboxes
    assert slow.imap is not None and slow.imap.timeout_seconds == 90
    assert normal.imap is not None and normal.imap.timeout_seconds == 30


@pytest.mark.parametrize("value", [None, 30, True, "", "0s", "1h1s", "EXAMPLE-DO-NOT-USE"])
def test_invalid_yaml_timeout(tmp_path: Path, value: object) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        json.dumps(
            {
                "mailboxes": [
                    {
                        "name": "a",
                        "imap": {
                            "host": "i",
                            "username": "u",
                            "password": "REPLACE_ME",
                            "timeout": value,
                        },
                    }
                ]
            }
        )
    )
    with pytest.raises(ConfigError, match=r"mailboxes\.0\.imap\.timeout") as caught:
        load_config(str(path))
    assert "EXAMPLE-DO-NOT-USE" not in str(caught.value)


@pytest.mark.parametrize("tls", ["ssl", "starttls", "none"])
@pytest.mark.parametrize("duration,seconds", [(None, 30), ("1m30s", 90)])
def test_connection_timeout(
    monkeypatch: pytest.MonkeyPatch, tls: str, duration: str | None, seconds: float
) -> None:
    connection = Mock()
    constructor = Mock(return_value=connection)
    name = "_CappedIMAP4_SSL" if tls == "ssl" else "_CappedIMAP4"
    monkeypatch.setattr(imap_client, name, constructor)
    cfg = config(tls=tls, **({"timeout": duration} if duration is not None else {}))
    with imap_client.session(cfg):
        connection.login.assert_called_once_with("u", "REPLACE_ME")
    assert constructor.call_args.kwargs["timeout"] == seconds
    connection.logout.assert_called_once()
    assert connection.starttls.call_count == (1 if tls == "starttls" else 0)


def test_real_command_timeout(tmp_path: Path) -> None:
    delay_seconds = 0.75
    sink = imap_mock.Sink({})
    base = imap_mock._make_handler(sink)

    class Handler(base):
        def handle(self):
            try:
                super().handle()
            except (BrokenPipeError, ConnectionResetError):
                logging.getLogger(__name__).debug("Timed-out test client disconnected")

        def _dispatch(self, tag, cmd, rest, literals):
            if cmd == "NOOP":
                threading.Event().wait(delay_seconds)
                self._ok(tag, "NOOP completed")
                return False
            return super()._dispatch(tag, cmd, rest, literals)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    outcomes = []
    try:
        for duration in ("250ms", "2s"):
            cfg = ImapConfig(
                host="127.0.0.1",
                port=server.server_address[1],
                tls="none",
                username="u",
                password="REPLACE_ME",
                timeout=duration,
            )
            if duration == "250ms":
                with pytest.raises(imap_client.ImapError) as failure:
                    with imap_client.session(cfg) as session:
                        session.conn.noop()
                assert isinstance(failure.value.__cause__, TimeoutError)
                outcomes.append("timed out")
                continue
            with imap_client.session(cfg) as session:
                assert session.conn.sock.gettimeout() == 2
                assert session.conn.noop()[0] == "OK"
                assert session.conn.sock.gettimeout() == 2
                outcomes.append("completed")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        (tmp_path / "imap-timeout-scenarios.json").write_text(json.dumps(outcomes))
