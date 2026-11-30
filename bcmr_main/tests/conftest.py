import pytest

from bcmr_main.bchn import BCHN


@pytest.fixture(autouse=True)
def reset_bchn_circuit_breaker():
    """The RPC circuit breaker is process state.

    Without this, one test that simulates an unreachable node would make every
    later test in the same process fail fast instead of contacting the node.
    """
    BCHN._down_until = 0.0
    BCHN._down_reason = None
    BCHN._outage_reported = False
    yield
    BCHN._down_until = 0.0
    BCHN._down_reason = None
    BCHN._outage_reported = False
