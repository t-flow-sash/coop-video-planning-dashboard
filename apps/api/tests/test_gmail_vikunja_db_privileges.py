from __future__ import annotations

import pytest
from sqlalchemy import Engine, text

from app.gmail_vikunja_database_access import ROLE, reconcile_writer_access


def test_writer_reconcile_revokes_public_column_grants_and_limits_updates(
    test_engine: Engine,
) -> None:
    with test_engine.begin() as connection:
        connection.execute(text("GRANT SELECT (action) ON audit_event TO PUBLIC"))
        connection.execute(text("GRANT INSERT (title) ON coop TO PUBLIC"))
        assert connection.execute(
            text("SELECT has_column_privilege(:role, 'audit_event', 'action', 'SELECT')"),
            {"role": ROLE},
        ).scalar_one()
        assert connection.execute(
            text("SELECT has_column_privilege(:role, 'coop', 'title', 'INSERT')"),
            {"role": ROLE},
        ).scalar_one()

    with pytest.raises(RuntimeError, match=r"effective (table|column) ACL drift"):
        reconcile_writer_access(test_engine.url.render_as_string(hide_password=False))

    with test_engine.begin() as connection:
        connection.execute(text("REVOKE SELECT (action) ON audit_event FROM PUBLIC"))
        connection.execute(text("REVOKE INSERT (title) ON coop FROM PUBLIC"))

    reconcile_writer_access(test_engine.url.render_as_string(hide_password=False))

    with test_engine.connect() as connection:
        assert not connection.execute(
            text("SELECT has_column_privilege(:role, 'audit_event', 'action', 'SELECT')"),
            {"role": ROLE},
        ).scalar_one()
        assert not connection.execute(
            text("SELECT has_column_privilege(:role, 'coop', 'title', 'INSERT')"),
            {"role": ROLE},
        ).scalar_one()
        assert connection.execute(
            text(
                "SELECT has_column_privilege(:role, 'gmail_vikunja_operation', 'status', 'UPDATE')"
            ),
            {"role": ROLE},
        ).scalar_one()
        assert not connection.execute(
            text(
                "SELECT has_column_privilege("
                ":role, 'gmail_vikunja_operation', 'stable_key', 'UPDATE')"
            ),
            {"role": ROLE},
        ).scalar_one()
        assert not connection.execute(
            text("SELECT has_column_privilege(:role, 'gmail_vikunja_event', 'status', 'UPDATE')"),
            {"role": ROLE},
        ).scalar_one()
