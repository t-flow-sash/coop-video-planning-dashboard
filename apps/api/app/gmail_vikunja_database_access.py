"""Dedicated fail-closed database role for Gmail→Vikunja Slice A."""

from __future__ import annotations

import argparse
import os
from typing import Any

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

from app.database_access import _psycopg_url, _same_target

ROLE = "gmail_vikunja_writer"
READ_TABLES = (
    "ingestion_source",
    "source_record",
    "source_record_revision",
    "semantic_track_route",
    "semantic_message_state",
    "reviewed_domain_track",
    "coop",
    "gmail_vikunja_case_binding",
    "gmail_vikunja_event",
    "gmail_vikunja_operation",
    "gmail_vikunja_sync_checkpoint",
)
INSERT_TABLES = (
    "gmail_vikunja_case_binding",
    "gmail_vikunja_event",
    "gmail_vikunja_operation",
    "gmail_vikunja_sync_checkpoint",
)
UPDATE_TABLES = INSERT_TABLES
ALLOWED = set(READ_TABLES) | set(INSERT_TABLES) | set(UPDATE_TABLES)


def writer_password_from_urls(admin_url: str, writer_url: str) -> str:
    try:
        admin, writer = map(make_url, (admin_url, writer_url))
    except Exception as error:
        raise RuntimeError("invalid Gmail Vikunja writer database URL") from error
    if (
        not _same_target(admin, writer)
        or writer.username != ROLE
        or not writer.password
        or admin.username == writer.username
        or admin.password == writer.password
    ):
        raise RuntimeError("invalid Gmail Vikunja writer database URL")
    return writer.password


def provision_writer_password(admin_url: str, writer_url: str) -> None:
    password = writer_password_from_urls(admin_url, writer_url)
    with psycopg.connect(_psycopg_url(admin_url)) as connection, connection.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "DO $role$ BEGIN IF NOT EXISTS "
                "(SELECT 1 FROM pg_roles WHERE rolname = {name}) THEN "
                "CREATE ROLE {role} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOINHERIT NOREPLICATION NOBYPASSRLS; END IF; END $role$;"
            ).format(name=sql.Literal(ROLE), role=sql.Identifier(ROLE))
        )
        cursor.execute(
            sql.SQL(
                "ALTER ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
            ).format(sql.Identifier(ROLE), sql.Literal(password))
        )


def _verify_role(cursor: psycopg.Cursor[Any]) -> None:
    cursor.execute(
        "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolinherit, "
        "rolreplication, rolbypassrls FROM pg_roles WHERE rolname = %s",
        (ROLE,),
    )
    row = cursor.fetchone()
    if row != (True, False, False, False, False, False, False):
        raise RuntimeError("unsafe Gmail Vikunja writer role")
    cursor.execute(
        "SELECT 1 FROM pg_auth_members membership JOIN pg_roles child "
        "ON child.oid = membership.member WHERE child.rolname = %s LIMIT 1",
        (ROLE,),
    )
    if cursor.fetchone() is not None:
        raise RuntimeError("Gmail Vikunja writer role has memberships")


def reconcile_writer_access(admin_url: str) -> None:
    with psycopg.connect(_psycopg_url(admin_url)) as connection, connection.cursor() as cursor:
        _verify_role(cursor)
        role = sql.Identifier(ROLE)
        cursor.execute(sql.SQL("REVOKE ALL PRIVILEGES ON SCHEMA public FROM {}").format(role))
        cursor.execute(
            sql.SQL("REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {}").format(role)
        )
        cursor.execute(
            sql.SQL("REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {}").format(role)
        )
        cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role))
        for table in READ_TABLES:
            cursor.execute(
                sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(sql.Identifier(table), role)
            )
        for table in INSERT_TABLES:
            cursor.execute(
                sql.SQL("GRANT INSERT ON TABLE {} TO {}").format(sql.Identifier(table), role)
            )
        for table in UPDATE_TABLES:
            cursor.execute(
                sql.SQL("GRANT UPDATE ON TABLE {} TO {}").format(sql.Identifier(table), role)
            )
        cursor.execute(
            "SELECT table_name, privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee = %s ORDER BY table_name, privilege_type",
            (ROLE,),
        )
        grants = {(str(table), str(privilege)) for table, privilege in cursor.fetchall()}
        expected = {(table, "SELECT") for table in READ_TABLES}
        expected |= {(table, "INSERT") for table in INSERT_TABLES}
        expected |= {(table, "UPDATE") for table in UPDATE_TABLES}
        if grants != expected:
            raise RuntimeError("Gmail Vikunja writer ACL drift")
        cursor.execute(
            "SELECT 1 FROM pg_class object JOIN pg_roles owner ON owner.oid = object.relowner "
            "WHERE owner.rolname = %s LIMIT 1",
            (ROLE,),
        )
        if cursor.fetchone() is not None:
            raise RuntimeError("Gmail Vikunja writer owns database objects")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("provision", "reconcile"))
    action = parser.parse_args().action
    admin_url = os.environ.get("DATABASE_URL", "")
    if action == "provision":
        provision_writer_password(admin_url, os.environ.get("GMAIL_VIKUNJA_DATABASE_URL", ""))
    else:
        reconcile_writer_access(admin_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
