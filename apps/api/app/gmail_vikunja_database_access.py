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
UPDATE_COLUMNS = {
    "gmail_vikunja_sync_checkpoint": (
        "mode",
        "generation",
        "last_success_revision_id",
        "shadow_candidate_sha256",
        "shadow_candidate_count",
        "shadow_consecutive_matches",
        "updated_at",
    ),
    "gmail_vikunja_case_binding": (
        "source_revision_id",
        "field_baselines",
        "task_snapshot_sha256",
        "muted",
        "updated_at",
    ),
    "gmail_vikunja_operation": ("status", "attempts", "task_id", "remote_id"),
}
UPDATE_TABLES = tuple(UPDATE_COLUMNS)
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
        "SELECT 1 FROM pg_auth_members membership "
        "JOIN pg_roles parent ON parent.oid = membership.roleid "
        "JOIN pg_roles child ON child.oid = membership.member "
        "WHERE parent.rolname = %s OR child.rolname = %s LIMIT 1",
        (ROLE, ROLE),
    )
    if cursor.fetchone() is not None:
        raise RuntimeError("Gmail Vikunja writer role has memberships")
    cursor.execute(
        "SELECT 1 FROM pg_database database JOIN pg_roles owner ON owner.oid = database.datdba "
        "WHERE owner.rolname = %s UNION ALL "
        "SELECT 1 FROM pg_namespace object JOIN pg_roles owner ON owner.oid = object.nspowner "
        "WHERE owner.rolname = %s UNION ALL "
        "SELECT 1 FROM pg_class object JOIN pg_roles owner ON owner.oid = object.relowner "
        "WHERE owner.rolname = %s UNION ALL "
        "SELECT 1 FROM pg_proc object JOIN pg_roles owner ON owner.oid = object.proowner "
        "WHERE owner.rolname = %s UNION ALL "
        "SELECT 1 FROM pg_type object JOIN pg_roles owner ON owner.oid = object.typowner "
        "WHERE owner.rolname = %s LIMIT 1",
        (ROLE, ROLE, ROLE, ROLE, ROLE),
    )
    if cursor.fetchone() is not None:
        raise RuntimeError("Gmail Vikunja writer owns database objects")


def reconcile_writer_access(admin_url: str) -> None:
    with psycopg.connect(_psycopg_url(admin_url)) as connection, connection.cursor() as cursor:
        _verify_role(cursor)
        role = sql.Identifier(ROLE)
        cursor.execute(
            sql.SQL("REVOKE ALL PRIVILEGES ON DATABASE {} FROM {}").format(
                sql.Identifier(make_url(admin_url).database or ""), role
            )
        )
        cursor.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(make_url(admin_url).database or ""), role
            )
        )
        cursor.execute(
            "SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg_%' "
            "AND nspname <> 'information_schema'"
        )
        schemas = [str(row[0]) for row in cursor.fetchall()]
        for schema in schemas:
            identifier = sql.Identifier(schema)
            cursor.execute(
                sql.SQL("REVOKE ALL PRIVILEGES ON SCHEMA {} FROM {}").format(identifier, role)
            )
            cursor.execute(
                sql.SQL("REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA {} FROM {}").format(
                    identifier, role
                )
            )
            cursor.execute(
                sql.SQL("REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA {} FROM {}").format(
                    identifier, role
                )
            )
            cursor.execute(
                sql.SQL("REVOKE ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA {} FROM {}").format(
                    identifier, role
                )
            )
        cursor.execute(
            "SELECT table_schema, table_name, column_name, privilege_type "
            "FROM information_schema.column_privileges WHERE grantee = %s",
            (ROLE,),
        )
        for schema, table, column, privilege in cursor.fetchall():
            privilege_sql = {
                "SELECT": sql.SQL("SELECT"),
                "INSERT": sql.SQL("INSERT"),
                "UPDATE": sql.SQL("UPDATE"),
                "REFERENCES": sql.SQL("REFERENCES"),
            }.get(str(privilege))
            if privilege_sql is None:
                raise RuntimeError("unexpected column privilege")
            cursor.execute(
                sql.SQL("REVOKE {} ({}) ON TABLE {}.{} FROM {}").format(
                    privilege_sql,
                    sql.Identifier(str(column)),
                    sql.Identifier(str(schema)),
                    sql.Identifier(str(table)),
                    role,
                )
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
        for table, columns in UPDATE_COLUMNS.items():
            cursor.execute(
                sql.SQL("GRANT UPDATE ({}) ON TABLE {} TO {}").format(
                    sql.SQL(", ").join(sql.Identifier(column) for column in columns),
                    sql.Identifier(table),
                    role,
                )
            )
        cursor.execute(
            "SELECT table_name, privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee = %s ORDER BY table_name, privilege_type",
            (ROLE,),
        )
        grants = {(str(table), str(privilege)) for table, privilege in cursor.fetchall()}
        expected = {(table, "SELECT") for table in READ_TABLES}
        expected |= {(table, "INSERT") for table in INSERT_TABLES}
        if grants != expected:
            raise RuntimeError("Gmail Vikunja writer ACL drift")
        cursor.execute(
            "SELECT object.relname, attribute.attname, acl.privilege_type "
            "FROM pg_attribute attribute "
            "JOIN pg_class object ON object.oid = attribute.attrelid "
            "JOIN pg_namespace namespace ON namespace.oid = object.relnamespace "
            "CROSS JOIN LATERAL aclexplode(attribute.attacl) acl "
            "JOIN pg_roles grantee ON grantee.oid = acl.grantee "
            "WHERE namespace.nspname = 'public' AND grantee.rolname = %s",
            (ROLE,),
        )
        column_grants = {
            (str(table), str(column), str(privilege))
            for table, column, privilege in cursor.fetchall()
        }
        expected_column_grants = {
            (table, column, "UPDATE")
            for table, columns in UPDATE_COLUMNS.items()
            for column in columns
        }
        if column_grants != expected_column_grants:
            raise RuntimeError("Gmail Vikunja writer column ACL drift")
        cursor.execute(
            "SELECT 1 FROM information_schema.role_routine_grants WHERE grantee = %s "
            "UNION ALL SELECT 1 FROM information_schema.role_usage_grants "
            "WHERE grantee = %s LIMIT 1",
            (ROLE, ROLE),
        )
        if cursor.fetchone() is not None:
            raise RuntimeError("Gmail Vikunja writer non-table ACL drift")
        cursor.execute(
            "SELECT has_database_privilege(%s, current_database(), 'CONNECT')",
            (ROLE,),
        )
        if cursor.fetchone() != (True,):
            raise RuntimeError("Gmail Vikunja writer database ACL drift")
        cursor.execute(
            "SELECT acl.privilege_type FROM pg_database database "
            "CROSS JOIN LATERAL aclexplode(database.datacl) acl "
            "JOIN pg_roles grantee ON grantee.oid = acl.grantee "
            "WHERE database.datname = current_database() AND grantee.rolname = %s",
            (ROLE,),
        )
        if {str(row[0]) for row in cursor.fetchall()} != {"CONNECT"}:
            raise RuntimeError("Gmail Vikunja writer database ACL drift")
        for privilege, expected_value in (
            ("CONNECT", True),
            ("CREATE", False),
            ("TEMPORARY", False),
        ):
            cursor.execute(
                "SELECT has_database_privilege(%s, current_database(), %s)",
                (ROLE, privilege),
            )
            if cursor.fetchone() != (expected_value,):
                raise RuntimeError("Gmail Vikunja writer effective database ACL drift")
        cursor.execute(
            "SELECT nspname, has_schema_privilege(%s, oid, 'USAGE'), "
            "has_schema_privilege(%s, oid, 'CREATE') FROM pg_namespace "
            "WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'",
            (ROLE, ROLE),
        )
        for schema, usage, create in cursor.fetchall():
            if (bool(usage), bool(create)) != (schema == "public", False):
                raise RuntimeError("Gmail Vikunja writer effective schema ACL drift")
        cursor.execute(
            "SELECT namespace.nspname, object.relname, privilege.name, "
            "has_table_privilege(%s, object.oid, privilege.name) "
            "FROM pg_class object JOIN pg_namespace namespace "
            "ON namespace.oid = object.relnamespace "
            "CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), "
            "('TRUNCATE'), ('REFERENCES'), ('TRIGGER')) privilege(name) "
            "WHERE object.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND namespace.nspname !~ '^pg_' AND namespace.nspname <> 'information_schema'",
            (ROLE,),
        )
        for schema, table, privilege, effective in cursor.fetchall():
            expected_effective = schema == "public" and (
                (privilege == "SELECT" and table in READ_TABLES)
                or (privilege == "INSERT" and table in INSERT_TABLES)
            )
            if bool(effective) != expected_effective:
                raise RuntimeError("Gmail Vikunja writer effective table ACL drift")
        cursor.execute(
            "SELECT 1 FROM pg_proc object JOIN pg_namespace namespace "
            "ON namespace.oid = object.pronamespace "
            "WHERE namespace.nspname !~ '^pg_' AND namespace.nspname <> 'information_schema' "
            "AND has_function_privilege(%s, object.oid, 'EXECUTE') LIMIT 1",
            (ROLE,),
        )
        if cursor.fetchone() is not None:
            raise RuntimeError("Gmail Vikunja writer effective routine ACL drift")
        cursor.execute(
            "SELECT object.relname, attribute.attname, privilege.name, "
            "has_column_privilege(%s, object.oid, attribute.attnum, privilege.name) "
            "FROM pg_class object JOIN pg_namespace namespace "
            "ON namespace.oid = object.relnamespace "
            "JOIN pg_attribute attribute ON attribute.attrelid = object.oid "
            "CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES')) "
            "privilege(name) "
            "WHERE namespace.nspname = 'public' AND object.relkind IN ('r', 'p') "
            "AND attribute.attnum > 0 AND NOT attribute.attisdropped",
            (ROLE,),
        )
        for table, column, privilege, effective in cursor.fetchall():
            expected_effective = (
                (privilege == "SELECT" and table in READ_TABLES)
                or (privilege == "INSERT" and table in INSERT_TABLES)
                or (privilege == "UPDATE" and column in UPDATE_COLUMNS.get(str(table), ()))
            )
            if bool(effective) != expected_effective:
                raise RuntimeError("Gmail Vikunja writer effective column ACL drift")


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
