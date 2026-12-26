"""An AMI header is one line: a CR/LF in a value would start another action."""

from unittest.mock import MagicMock

import pytest

from pyfreepbx.clients.ami import AMIClient
from pyfreepbx.config import AMIConfig
from pyfreepbx.exceptions import AMIError

REFUSED = "nothing was sent"
INJECTED = "lunch\r\n\r\nAction: Originate\r\nChannel: Local/900@from-internal"


@pytest.fixture
def client() -> AMIClient:
    ami = AMIClient(AMIConfig(host="pbx.test", username="u", secret="s"))
    ami._sock = MagicMock()
    ami._connected = True
    ami._authenticated = True
    ami._buffer = "Response: Success\r\n\r\n"
    return ami


def test_queue_pause_refuses_crlf_reason_without_sending(client):
    with pytest.raises(AMIError, match=REFUSED) as excinfo:
        client.queue_pause(queue="600", interface="PJSIP/201", paused=True, reason=INJECTED)

    client._sock.sendall.assert_not_called()
    assert "lunch" not in str(excinfo.value)


@pytest.mark.parametrize("bad", ["a\rb", "a\nb", "a\r\nb", "a\x00b"])
def test_every_control_character_is_refused(client, bad):
    with pytest.raises(AMIError, match=REFUSED):
        client.run_action("Ping", ActionID=bad)
    client._sock.sendall.assert_not_called()


def test_originate_variables_cannot_break_the_frame(client):
    with pytest.raises(AMIError, match=REFUSED):
        client.originate(
            channel="Local/201@from-internal", extension="202", variables={"X": INJECTED}
        )
    client._sock.sendall.assert_not_called()


def test_action_name_and_header_name_are_checked(client):
    with pytest.raises(AMIError, match=REFUSED):
        client.run_action("Ping\r\nAction: Hangup")
    with pytest.raises(AMIError, match=REFUSED):
        client.run_action("Ping", **{"X\r\nAction": "Hangup"})
    client._sock.sendall.assert_not_called()


def test_ordinary_action_is_sent_unchanged(client):
    client.queue_pause(queue="600", interface="PJSIP/201", paused=True, reason="Almuerzo ñ")

    sent = client._sock.sendall.call_args.args[0].decode()
    assert sent.startswith("Action: QueuePause\r\n")
    assert "Reason: Almuerzo ñ" in sent
    assert sent.count("\r\n\r\n") == 1
