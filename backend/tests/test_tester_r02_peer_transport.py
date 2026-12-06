"""Known worker peers must avoid DNS and preserve TLS identity on failures."""

import socket

import pytest
from redis.connection import SSLConnection

from round_robin.operations import runtime_readiness as runtime


@pytest.mark.parametrize(
    "scheme,peer,failure",
    [
        ("rediss", ("127.0.0.17", 6419), None),
        ("rediss", ("::1", 6421, 0, 0), "tls"),
        ("redis", ("::1", 6423, 0, 0), "tcp"),
    ],
)
def test_worker_peer_route_avoids_dns_preserves_tls_identity_and_closes_failures(
    monkeypatch, scheme, peer, failure
):
    events = []

    class Socket:
        def settimeout(self, seconds):
            events.append(("timeout", seconds))
            assert 0 < seconds <= 0.05

        def connect(self, address):
            events.append(("connect", address))
            if failure == "tcp":
                raise OSError("injected peer disconnect")

        def close(self):
            events.append(("close",))

    sock = Socket()

    def make_socket(family, kind):
        assert family == (socket.AF_INET6 if len(peer) == 4 else socket.AF_INET)
        assert kind == socket.SOCK_STREAM
        return sock

    def no_dns(*args, **kwargs):
        pytest.fail("the active consumer's known peer must not resolve DNS")

    def wrap(connection, transport):
        assert transport is sock
        # Routing through the known IP must retain the configured TLS name.
        assert connection.host == "worker-broker.invalid"
        assert connection.check_hostname is True
        events.append(("tls", connection.host))
        if failure == "tls":
            raise OSError("injected TLS failure")
        return sock

    monkeypatch.setattr(runtime.socket, "socket", make_socket)
    monkeypatch.setattr(runtime.socket, "getaddrinfo", no_dns)
    monkeypatch.setattr(SSLConnection, "_wrap_socket_with_ssl", wrap)
    client = runtime._redis_client(
        f"{scheme}://worker-broker.invalid:6380/11"
        "?socket_timeout=999&socket_connect_timeout=999&protocol=3",
        peer=peer,
    )
    try:
        connection = client.connection_pool.make_connection()
        if failure is None:
            assert connection._connect() is sock
            # Ownership of a successful socket passes to the caller.
            assert ("close",) not in events
            sock.close()
        else:
            with pytest.raises(OSError, match="injected"):
                connection._connect()
            assert events.count(("close",)) == 1
        assert ("connect", peer) in events
        assert any(event[0] == "tls" for event in events) is (scheme == "rediss")
    finally:
        client.close()
