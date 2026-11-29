import pytest
from sqlalchemy import text

from setuhaul.config import get_settings
from setuhaul.db import make_engine
from setuhaul.repositories import customer_accounts


def test_engine_pool_settings_and_max_connections(test_url):
    s = get_settings()
    engine = make_engine(test_url)
    try:
        assert engine.pool.size() == s.db_pool_size
        assert engine.pool._max_overflow == s.db_max_overflow
        with engine.connect() as c:
            assert int(c.execute(text("SHOW max_connections")).scalar_one()) >= 100
    finally:
        engine.dispose()


def test_fifty_concurrent_connections_do_not_queue(test_url):
    engine = make_engine(test_url, pool_timeout=2)
    conns = []
    try:
        for _ in range(50):
            conns.append(engine.connect())
        assert len(conns) == 50
    finally:
        for c in conns:
            c.close()
        engine.dispose()


def test_repository_get_requires_a_filter(conn):
    with pytest.raises(ValueError):
        customer_accounts.get(conn)
    assert customer_accounts.get(conn, customer_account_id="NOPE") is None
