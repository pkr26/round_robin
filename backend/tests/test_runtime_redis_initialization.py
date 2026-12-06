"""Redis readiness client construction and its owned-broker connection.

The constructor cases perform no I/O. The final case requires the existing
explicit disposable Docker fault profile and only pings its owned broker.
"""
import pytest

from backend.tests.integration.test_broker_recovery import isolated_broker
from round_robin.operations import runtime_readiness as runtime


@pytest.mark.parametrize("broker_url,peer", [
    ("redis://127.0.0.1:1/14", None),
    ("redis://127.0.0.1:1/14?protocol=3&socket_timeout=600&socket_connect_timeout=600", None),
    ("redis://broker.invalid:1/14", ("127.0.0.1", 1)),
    ("redis://broker.invalid:1/14", ("::1", 1, 0, 0)),
    ("rediss://broker.invalid:1/14?ssl_cert_reqs=required", None),
    ("rediss://broker.invalid:1/14?ssl_cert_reqs=required", ("127.0.0.1", 1)),
])
def test_real_readiness_client_can_construct_a_command_connection_without_io(broker_url, peer):
    client = runtime._redis_client(broker_url, peer=peer)
    connection = None
    try:
        # Exercise installed redis-py's real protocol/parser initialization.
        # The former post-pool protocol mutation raises RedisError here,
        # before any socket is opened, rather than merely failing an assertion
        # about an implementation constant.
        connection = client.connection_pool.make_connection()
        command = b"".join(connection.pack_command("PING"))
        assert command == b"*1\r\n$4\r\nPING\r\n"
        assert connection.host == ("broker.invalid" if peer is not None or broker_url.startswith("rediss") else "127.0.0.1")
    finally:
        if connection is not None:
            connection.disconnect()
        client.close()


def test_real_readiness_client_pings_its_owned_redis(isolated_broker):
    _, broker_url = isolated_broker
    client = runtime._redis_client(broker_url)
    try:
        assert client.ping() is True
    finally:
        client.close()
