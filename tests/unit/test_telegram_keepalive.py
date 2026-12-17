"""telegram_keepalive：保活包从 PingRequest 换成 PingDelayDisconnectRequest 的行为约束。

只测「换请求类型、簿记照旧」这两件事——不连网，不碰 Telegram。
"""
import pytest

from core.helpers.telegram_keepalive import install_keepalive_ping
from telethon.tl.functions import PingDelayDisconnectRequest


class FakeSender:
    def __init__(self):
        self._ping = None
        self.sent = []
        self.reconnects = 0

    def send(self, request):
        self.sent.append(request)
        return None

    def _start_reconnect(self, error):
        self.reconnects += 1


class FakeClient:
    def __init__(self):
        self._sender = FakeSender()


def test_keepalive_sends_ping_delay_disconnect():
    client = FakeClient()
    assert install_keepalive_ping(client) is True

    client._sender._keepalive_ping(111)

    req = client._sender.sent[0]
    assert isinstance(req, PingDelayDisconnectRequest)
    assert req.ping_id == 111
    assert req.disconnect_delay == 120
    assert client._sender._ping == 111
    assert client._sender.reconnects == 0


def test_missing_pong_still_triggers_reconnect():
    client = FakeClient()
    install_keepalive_ping(client)

    client._sender._keepalive_ping(111)
    client._sender._keepalive_ping(222)  # 上一发没 pong，_ping 还占着

    assert client._sender.reconnects == 1
    assert len(client._sender.sent) == 1


def test_pong_reset_lets_next_ping_go_out():
    client = FakeClient()
    install_keepalive_ping(client)

    client._sender._keepalive_ping(111)
    client._sender._ping = None  # 等价于 _handle_pong 收到匹配的 pong
    client._sender._keepalive_ping(333)

    assert isinstance(client._sender.sent[1], PingDelayDisconnectRequest)
    assert client._sender.sent[1].ping_id == 333


def test_install_is_idempotent():
    client = FakeClient()
    assert install_keepalive_ping(client) is True
    first = client._sender._keepalive_ping
    assert install_keepalive_ping(client) is True
    assert client._sender._keepalive_ping is first


def test_client_without_sender_does_not_raise():
    class NoSender:
        pass

    assert install_keepalive_ping(NoSender()) is False


@pytest.mark.parametrize("delay", [60, 120])
def test_custom_disconnect_delay_is_passed_through(delay):
    client = FakeClient()
    install_keepalive_ping(client, disconnect_delay=delay)
    client._sender._keepalive_ping(7)
    assert client._sender.sent[0].disconnect_delay == delay
