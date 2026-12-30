"""PostgreSQL proof of the read-only monitoring role grants from ``deploy/monitoring/deploy.sh``.

Applies the exact SQL role/grant block from ``sync_monitoring_roles`` to a migrated database at
``alembic upgrade head`` and verifies that ``grafana_reader`` and ``metrics_exporter`` can read
only their allow-listed columns (#397 Part 3).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg import sql as psql
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.pool import NullPool

from tests.monitoring_deploy_host import METADATA_GRANTS
from tests.template_database import migrated_database

pytestmark = pytest.mark.integration

DEPLOY_SH = Path(__file__).resolve().parents[1] / "deploy" / "monitoring" / "deploy.sh"


def _monitoring_roles_sql(database: str) -> str:
    """Extract the bash heredoc SQL for grafana_reader and metrics_exporter verbatim."""
    script = DEPLOY_SH.read_text(encoding="utf-8")
    match = re.search(
        r"sync_monitoring_roles\(\) \{.*?cat <<SQL\n(.*?)\nSQL\n",
        script,
        re.DOTALL,
    )
    assert match is not None, "could not find role/grant heredoc in deploy/monitoring/deploy.sh"
    return match.group(1).replace(r"\$\$", "$$").replace("${database}", database)


@pytest.fixture
def migrated_monitoring_db() -> Iterator[tuple[str, str]]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run monitoring role grant tests")
    temp_schema = f"test_mon_{uuid4().hex}"
    with migrated_database(database_url, schema=temp_schema) as clone_url:
        clone_name = make_url(clone_url).database
        assert clone_name is not None
        # Move the migrated objects into `public` so deploy.sh's SQL runs verbatim.
        _exec_admin(
            clone_url,
            f'DROP SCHEMA public; ALTER SCHEMA "{temp_schema}" RENAME TO public;',
        )
        yield clone_url, clone_name


def _exec_admin(url: str, statement: str) -> None:
    engine = create_engine(url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with engine.raw_connection() as raw:
            cursor = raw.cursor()
            try:
                cursor.execute(statement)
            finally:
                cursor.close()
    finally:
        engine.dispose()


def _role_engine_url(clone_url: str, role: str, password: str) -> str:
    return (
        make_url(clone_url)
        .set(username=role, password=password)
        .render_as_string(hide_password=False)
    )


def _readable_columns(url: str) -> dict[tuple[str, str], set[str]]:
    """Every column of ``public`` the monitoring roles may SELECT, by (table, role)."""
    query = text(
        "SELECT c.relname, a.attname, r.rolname FROM pg_class c"
        " JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped"
        " CROSS JOIN pg_roles r"
        " WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm')"
        " AND r.rolname IN ('grafana_reader', 'metrics_exporter')"
        " AND has_column_privilege(r.oid, c.oid, a.attnum, 'SELECT')"
    )
    engine = create_engine(url, poolclass=NullPool)
    readable: dict[tuple[str, str], set[str]] = {}
    try:
        with engine.connect() as conn:
            for table, column, role in conn.execute(query):
                readable.setdefault((table, role), set()).add(column)
    finally:
        engine.dispose()
    return readable


def _assert_denied(url: str, query: str) -> None:
    engine = create_engine(url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            with pytest.raises(ProgrammingError) as exc_info:
                conn.execute(text(query))
            assert isinstance(exc_info.value.orig, InsufficientPrivilege), exc_info.value
    finally:
        engine.dispose()


def test_monitoring_roles_read_only_allowlisted_columns_and_reject_content_and_new_tables(
    migrated_monitoring_db: tuple[str, str],
) -> None:
    clone_url, clone_name = migrated_monitoring_db
    grant_sql = _monitoring_roles_sql(clone_name)
    grafana_pw = f"gr_{uuid4().hex}"
    exporter_pw = f"me_{uuid4().hex}"

    # Guard cluster-wide roles so running locally never clobbers an existing server setup.
    engine = create_engine(clone_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            existing_roles = conn.execute(
                text(
                    "SELECT rolname FROM pg_roles"
                    " WHERE rolname IN ('grafana_reader', 'metrics_exporter')"
                )
            ).scalars()
            found = sorted(existing_roles)
    finally:
        engine.dispose()
    assert not found, f"monitoring roles already exist on server: {found}"

    # Create a table simulating one added by a later migration before reapplying grants.
    _exec_admin(clone_url, "CREATE TABLE future_secret_table (id integer PRIMARY KEY, token text)")
    _exec_admin(clone_url, grant_sql)
    _exec_admin(
        clone_url,
        psql.SQL("ALTER ROLE grafana_reader PASSWORD {}")
        .format(psql.Literal(grafana_pw))
        .as_string(None),
    )
    _exec_admin(
        clone_url,
        psql.SQL("ALTER ROLE metrics_exporter PASSWORD {}")
        .format(psql.Literal(exporter_pw))
        .as_string(None),
    )

    try:
        role_urls = {
            "grafana_reader": _role_engine_url(clone_url, "grafana_reader", grafana_pw),
            "metrics_exporter": _role_engine_url(clone_url, "metrics_exporter", exporter_pw),
        }
        assert _readable_columns(clone_url) == METADATA_GRANTS
        # Every allow-listed column set is readable.
        for (table, role), columns in METADATA_GRANTS.items():
            cols = ", ".join(sorted(columns))
            engine = create_engine(role_urls[role], poolclass=NullPool)
            try:
                with engine.connect() as conn:
                    conn.execute(text(f"SELECT {cols} FROM {table} LIMIT 0"))
            finally:
                engine.dispose()

        # Content columns, whole-table SELECT, and later-added tables must be denied for both roles.
        _exec_admin(
            clone_url, "CREATE TABLE added_after_grants (id integer PRIMARY KEY, secret text)"
        )
        for role, url in role_urls.items():
            _assert_denied(url, "SELECT request FROM run_actions LIMIT 1")
            _assert_denied(url, "SELECT review_body FROM runs LIMIT 1")
            _assert_denied(url, "SELECT * FROM run_actions LIMIT 1")
            _assert_denied(url, "SELECT * FROM runs LIMIT 1")
            _assert_denied(url, "SELECT * FROM usage_events LIMIT 1")
            _assert_denied(url, "SELECT id, token FROM future_secret_table LIMIT 1")
            _assert_denied(url, "SELECT id, secret FROM added_after_grants LIMIT 1")
            if role == "metrics_exporter":
                _assert_denied(url, "SELECT provider FROM usage_events LIMIT 1")
    finally:
        # Clean up cluster-wide roles after dropping privileges inside the cloned database.
        _exec_admin(
            clone_url,
            "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM grafana_reader, metrics_exporter;"
            " REVOKE USAGE ON SCHEMA public FROM grafana_reader, metrics_exporter;"
            f' REVOKE CONNECT ON DATABASE "{clone_name}" FROM grafana_reader, metrics_exporter;',
        )
        _exec_admin(clone_url, "DROP ROLE IF EXISTS grafana_reader")
        _exec_admin(clone_url, "DROP ROLE IF EXISTS metrics_exporter")
