#!/usr/bin/env python3
"""Classify real socket-adapter failures and exercise durable outcome fences."""
from pathlib import Path
import tempfile
from unittest.mock import patch

from smacx_controller import BridgeUnavailable, bridge_request_to
from smacx_native_outcome import NativeOutcomeFence


class Socket:
    def __init__(self, payload=b'{"ok":true}\n', fail_send=False):
        self.payload = payload
        self.fail_send = fail_send
        self.sent = []
    def __enter__(self):
        return self
    def __exit__(self, *_):
        return False
    def settimeout(self, *_):
        pass
    def sendall(self, payload):
        self.sent.append(payload)
        if self.fail_send:
            raise ConnectionResetError("send result unknown")
    def recv(self, _):
        result, self.payload = self.payload, b""
        return result


def call():
    return bridge_request_to("127.0.0.1", 7777, "test-token", "semantic_command",
                             command="skip_unit", choice_binding_id="test-binding")


with patch("smacx_controller.socket.create_connection", side_effect=ConnectionRefusedError("before send")):
    try:
        call()
        raise AssertionError("must fail")
    except BridgeUnavailable as exc:
        assert exc.request_may_have_executed is False

for connection in (Socket(fail_send=True), Socket(b""), Socket(b"invalid-json\n"),
                   Socket(b"\xff\n"), Socket(b'{"missing_ok":true}\n')):
    with patch("smacx_controller.socket.create_connection", return_value=connection):
        try:
            call()
            raise AssertionError("must fail")
        except BridgeUnavailable as exc:
            assert exc.request_may_have_executed is True
            assert len(connection.sent) == 1

with patch("smacx_controller.socket.create_connection", return_value=Socket()):
    assert call() == {"ok": True}

# Unknown legacy adapters must not silently assert that no command was sent.
assert BridgeUnavailable("legacy adapter").request_may_have_executed is True

with tempfile.TemporaryDirectory() as directory:
    scope = {"match_id": "m", "session_id": "s"}
    first = NativeOutcomeFence(Path(directory))
    record = first.begin(scope, "skip_unit")
    restarted = NativeOutcomeFence(Path(directory))
    assert restarted.pending(scope)["invocation_id"] == record["invocation_id"]
    assert restarted.pending({**scope, "session_id": "recovered"}) is None
    try:
        restarted.begin(scope, "hold_unit")
        raise AssertionError("must not overwrite unknown dispatch")
    except FileExistsError:
        pass
    try:
        restarted.resolve(scope, "wrong-invocation")
        raise AssertionError("must not resolve a different invocation")
    except OSError:
        pass
    restarted.resolve(scope, record["invocation_id"])
    assert first.pending(scope) is None
    # A persistence failure leaves a marker, which remains fail-closed.
    with patch("smacx_native_outcome.os.fsync", side_effect=OSError("storage fault")):
        try:
            first.begin(scope, "hold_unit")
            raise AssertionError("must propagate durability failure")
        except OSError:
            pass
    assert restarted.pending(scope)
    first.path(scope).write_text("truncated")
    assert restarted.pending(scope)["invocation_id"] == "unreadable-fence"

print("PASS: before-send versus uncertain delivery, malformed/lost replies, exclusive durable restart fences")
