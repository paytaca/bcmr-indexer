"""RPC transport behaviour when the node is slow, hung, or gone.

These pin the two failure modes seen in production: every RPC attempt burning a
full 60s read timeout on a dead host, and each queued task independently
rediscovering the outage instead of failing fast.
"""

import socket
from unittest import mock

import pytest
from bitcoinrpc.authproxy import JSONRPCException

from bcmr_main import bchn


class FakeConnection:
    """Stands in for AuthServiceProxy: no sockets, scripted outcomes."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __getattr__(self, method):
        def call(*args):
            self.calls.append((method, args))
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return call


def make_node(connection, reachable=True):
    node = bchn.BCHN.__new__(bchn.BCHN)
    node.max_retries = 3
    node.rpc_timeout = 60
    node.connect_timeout = 5
    node.cooldown = 15
    node._block_heights = {}
    node._block_heights_limit = 256
    node._rpc_host = 'bchn'
    node._rpc_port = 8332
    node.rpc_connection = connection
    # _reset_connection rebuilds through _connect; keep it off the network.
    node._connect = lambda: connection
    node._node_reachable = lambda: reachable
    return node


def test_connect_timeout_is_applied_to_the_socket():
    with mock.patch.object(bchn.httplib, 'HTTPConnection') as factory:
        bchn.BCHN().rpc_connection

    assert factory.call_args.kwargs['timeout'] == 5
    assert factory.call_args.kwargs['timeout'] != 60


def test_unreachable_node_fails_fast_and_circuit_opens():
    connection = FakeConnection([socket.timeout('timed out')])
    node = make_node(connection, reachable=False)

    with mock.patch.object(bchn.time, 'sleep') as sleep:
        with pytest.raises(socket.timeout):
            node._call('getblockcount')

    # One attempt, no retry cycle, no sleep.
    assert len(connection.calls) == 1
    sleep.assert_not_called()
    assert bchn.BCHN._down_until > 0

    # The next task sees the open circuit immediately, without touching RPC.
    other = make_node(FakeConnection([]), reachable=False)
    with pytest.raises(bchn.BCHNUnavailable):
        other._call('getblockcount')
    assert other.rpc_connection.calls == []


def test_outage_is_logged_once_per_transition(caplog):
    with caplog.at_level('ERROR', logger='bcmr_main.bchn'):
        node = make_node(FakeConnection([socket.timeout('timed out')]),
                         reachable=False)
        with pytest.raises(socket.timeout):
            node._call('getblockcount')

        # Every other task in this process now short-circuits silently.
        for _ in range(5):
            other = make_node(FakeConnection([]), reachable=False)
            with pytest.raises(bchn.BCHNUnavailable):
                other._call('getblockcount')

    errors = [r for r in caplog.records if r.levelno >= 30]
    assert len(errors) == 1, [r.getMessage() for r in errors]


def test_read_timeout_on_a_live_node_still_retries():
    connection = FakeConnection([
        socket.timeout('timed out'),  # slow block serialisation
        800000,
    ])
    node = make_node(connection, reachable=True)

    with mock.patch.object(bchn.time, 'sleep'):
        assert node._call('getblockcount') == 800000

    assert len(connection.calls) == 2
    assert bchn.BCHN._down_until == 0.0, 'a read timeout must not open the circuit'


def test_success_closes_the_circuit():
    # Circuit already expired (cooldown elapsed) but not yet cleared.
    bchn.BCHN._down_until = 1.0
    bchn.BCHN._down_reason = 'BCHN node unreachable: timed out'
    node = make_node(FakeConnection([42]))

    with mock.patch.object(bchn.time, 'monotonic', return_value=10.0):
        assert node._call('getblockcount') == 42

    assert bchn.BCHN._down_until == 0.0
    assert bchn.BCHN._down_reason is None


def test_jsonrpc_errors_are_not_retried():
    connection = FakeConnection([
        JSONRPCException({'code': -5, 'message': 'No such mempool transaction'}),
    ])
    node = make_node(connection)

    with pytest.raises(JSONRPCException):
        node._call('getrawtransaction', 'ab' * 32, 2)

    assert len(connection.calls) == 1
