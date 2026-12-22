"""Provision the restricted database login used by ForgeLab runtime tasks."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool


def _formatted_statement(cursor: Any, statement: str, *parameters: str) -> str:
    cursor.execute(statement, parameters)
    result = cursor.fetchone()
    if result is None or not isinstance(result[0], str):
        raise RuntimeError("PostgreSQL did not return a formatted role statement")
    return result[0]


def _fetch_boolean(cursor: Any) -> bool:
    result = cursor.fetchone()
    if result is None:
        raise RuntimeError("PostgreSQL did not return a role privilege check")
    return bool(result[0])


def provision_runtime_role(database_url: str, username: str, password: str) -> None:
    """Create or refresh a least-privilege PostgreSQL login for application tasks."""
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql" or not url.database or not url.username:
        raise ValueError("Runtime role provisioning requires a PostgreSQL owner connection")
    if username == url.username:
        raise ValueError("Runtime database username must differ from the migration owner")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", username):
        raise ValueError("Runtime database username must be a PostgreSQL identifier of at most 63 characters")
    if not password:
        raise ValueError("Runtime database password must not be empty")

    engine = create_engine(url, poolclass=NullPool)
    try:
        connection = engine.raw_connection()
        try:
            cursor = connection.cursor()
            try:
                cursor.execute(
                    """SELECT oid, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
                              rolbypassrls
                       FROM pg_catalog.pg_roles WHERE rolname = %s""",
                    (username,),
                )
                existing_role = cursor.fetchone()
                if existing_role:
                    role_id, *privileged_flags = existing_role
                    if any(privileged_flags):
                        raise RuntimeError("Refusing to reuse a privileged runtime database role")
                    cursor.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members WHERE member = %s OR roleid = %s)",
                        (role_id, role_id),
                    )
                    if _fetch_boolean(cursor):
                        raise RuntimeError("Refusing to reuse a runtime database role with role memberships")
                    cursor.execute(
                        """SELECT EXISTS (
                               SELECT 1 FROM pg_catalog.pg_database
                               WHERE datname = %s AND datdba = %s
                           )""",
                        (url.database, role_id),
                    )
                    if _fetch_boolean(cursor):
                        raise RuntimeError("Refusing to reuse a runtime database role that owns the database")
                    cursor.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE relowner = %s)",
                        (role_id,),
                    )
                    if _fetch_boolean(cursor):
                        raise RuntimeError("Refusing to reuse a runtime database role that owns database objects")
                    cursor.execute(
                        """SELECT EXISTS (
                               SELECT 1 FROM pg_catalog.pg_namespace
                               WHERE nspowner = %s
                                 AND nspname NOT LIKE 'pg_%%'
                                 AND nspname <> 'information_schema'
                           )""",
                        (role_id,),
                    )
                    if _fetch_boolean(cursor):
                        raise RuntimeError("Refusing to reuse a runtime database role that owns a schema")
                    role_statement = (
                        "SELECT format('ALTER ROLE %%I WITH LOGIN NOINHERIT NOSUPERUSER "
                        "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %%L', %s::text, %s::text)"
                    )
                else:
                    role_statement = (
                        "SELECT format('CREATE ROLE %%I WITH LOGIN NOINHERIT NOSUPERUSER "
                        "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %%L', %s::text, %s::text)"
                    )

                cursor.execute(_formatted_statement(cursor, role_statement, username, password))
                cursor.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                statements = (
                    (
                        "SELECT format('REVOKE ALL PRIVILEGES ON DATABASE %%I FROM %%I', %s::text, %s::text)",
                        (url.database, username),
                    ),
                    (
                        "SELECT format('GRANT CONNECT ON DATABASE %%I TO %%I', %s::text, %s::text)",
                        (url.database, username),
                    ),
                    (
                        "SELECT format('REVOKE ALL PRIVILEGES ON SCHEMA public FROM %%I', %s::text)",
                        (username,),
                    ),
                    (
                        "SELECT format('GRANT USAGE ON SCHEMA public TO %%I', %s::text)",
                        (username,),
                    ),
                    (
                        "SELECT format('REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM %%I', %s::text)",
                        (username,),
                    ),
                    (
                        "SELECT format('REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM %%I', %s::text)",
                        (username,),
                    ),
                    (
                        "SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
                        "IN SCHEMA public TO %%I', %s::text)",
                        (username,),
                    ),
                    (
                        "SELECT format('GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES "
                        "IN SCHEMA public TO %%I', %s::text)",
                        (username,),
                    ),
                    (
                        "SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %%I IN SCHEMA public "
                        "REVOKE ALL ON TABLES FROM %%I', %s::text, %s::text)",
                        (url.username, username),
                    ),
                    (
                        "SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %%I IN SCHEMA public "
                        "REVOKE ALL ON SEQUENCES FROM %%I', %s::text, %s::text)",
                        (url.username, username),
                    ),
                    (
                        "SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %%I IN SCHEMA public "
                        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO %%I', %s::text, %s::text)",
                        (url.username, username),
                    ),
                    (
                        "SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %%I IN SCHEMA public "
                        "GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO %%I', %s::text, %s::text)",
                        (url.username, username),
                    ),
                )
                for statement, parameters in statements:
                    cursor.execute(_formatted_statement(cursor, statement, *parameters))
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                cursor.close()
        finally:
            connection.close()
    finally:
        engine.dispose()
