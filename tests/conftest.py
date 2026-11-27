"""Shared fixtures: every test gets its own in-memory database, clock and signer."""

import pytest

from nomad_mcp.db import Clock, connect
from nomad_mcp.ledger import Ledger
from nomad_mcp.receipts import ReceiptSigner, ReceiptStore
from nomad_mcp.sessions import SessionStore

BUDGET_PAISE = 5_000_000  # the finale's fifty thousand rupees


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def conn():
    connection = connect(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def ledger(conn, clock) -> Ledger:
    return Ledger(conn, clock)


@pytest.fixture
def sessions(conn, clock) -> SessionStore:
    return SessionStore(conn, clock)


@pytest.fixture
def signer() -> ReceiptSigner:
    return ReceiptSigner.from_base64(ReceiptSigner.generate_key_base64())


@pytest.fixture
def receipt_store(conn, signer, clock) -> ReceiptStore:
    return ReceiptStore(conn, signer, clock)


@pytest.fixture
def session_id(sessions) -> str:
    return sessions.create_session().session_id


@pytest.fixture
def funded_session(ledger, session_id) -> str:
    ledger.fund(session_id, BUDGET_PAISE)
    return session_id
