"""Disposable fixtures shared by the reconstructed SQL tests."""

import pytest

from spike_db import database, seed


@pytest.fixture(scope="session")
def cluster():
    with database() as pair:
        yield pair


@pytest.fixture
def fixture_db(cluster):
    db, connect = cluster
    db.execute("DELETE FROM users WHERE id=1")
    return db, connect


@pytest.fixture
def db(fixture_db):
    conn, _ = fixture_db
    seed(conn)
    return conn
