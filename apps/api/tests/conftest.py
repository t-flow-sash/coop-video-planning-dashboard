from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

TEST_DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql+psycopg://coop:coop@127.0.0.1:5432/coop_test"
)
EXPECTED_SERVER_ADDRESS = os.environ.get("TEST_DATABASE_EXPECTED_SERVER_ADDRESS")
EXPECTED_CLIENT_PORT = (
    int(os.environ["TEST_DATABASE_EXPECTED_CLIENT_PORT"])
    if os.environ.get("TEST_DATABASE_EXPECTED_CLIENT_PORT")
    else None
)
EXPECTED_SERVER_PORT = (
    int(os.environ["TEST_DATABASE_EXPECTED_SERVER_PORT"])
    if os.environ.get("TEST_DATABASE_EXPECTED_SERVER_PORT")
    else None
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["APP_ENV"] = "test"
os.environ["AUTH_MODE"] = "disabled"

from app.db import engine  # noqa: E402
from app.main import app  # noqa: E402
from app.test_safety import (  # noqa: E402
    assert_safe_test_connection,
    assert_safe_test_engine,
)


@pytest.fixture(scope="session")
def test_engine() -> Iterator[Engine]:
    assert_safe_test_engine(
        engine,
        TEST_DATABASE_URL,
        "test",
        expected_client_port=EXPECTED_CLIENT_PORT,
    )
    yield engine


@pytest.fixture(autouse=True)
def clean_database(request: pytest.FixtureRequest, test_engine: Engine) -> Iterator[None]:
    if (
        request.node.get_closest_marker("no_db") is not None
        or request.node.get_closest_marker("isolated_db") is not None
    ):
        yield
        return
    with test_engine.begin() as connection:
        assert_safe_test_connection(
            connection,
            TEST_DATABASE_URL,
            "test",
            expected_client_port=EXPECTED_CLIENT_PORT,
            expected_server_address=EXPECTED_SERVER_ADDRESS,
            expected_server_port=EXPECTED_SERVER_PORT,
        )
        connection.execute(
            text(
                "TRUNCATE vikunja_bridge_outbox, vikunja_bridge_run, "
                "vikunja_bridge_inbox, vikunja_task_binding, vikunja_bridge_poll_cursor, "
                "semantic_message_state, semantic_track_route, "
                "source_record_observation, ingestion_item, "
                "source_record_revision, source_record, ingestion_checkpoint, "
                "reviewed_domain_item, reviewed_domain_evidence, reviewed_domain_track, "
                "reviewed_domain_batch, coop_import_state, manual_import_batch, "
                "audit_event, ingestion_run, "
                "ingestion_source, coop_contact, coop, contact, "
                "organization "
                "RESTART IDENTITY CASCADE"
            )
        )
    yield


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client
