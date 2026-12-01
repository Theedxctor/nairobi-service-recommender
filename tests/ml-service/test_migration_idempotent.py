"""Running the CSV migration twice must not duplicate any rows (#111).

RUN_DB_TESTS=1 plus DB_* pointing at a local test database enables these tests.
Each test owns a fresh schema; application tables/data are never modified.
"""
import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data" / "raw"

_spec = importlib.util.spec_from_file_location(
    "migrate_csv_to_postgres", ROOT / "database" / "migrate_csv_to_postgres.py"
)
migrate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migrate)

STEPS = [
    migrate.migrate_nairobi_areas,
    migrate.migrate_clients,
    migrate.migrate_service_providers,
    migrate.migrate_traffic_patterns,
    migrate.migrate_corridor_areas,
    migrate.migrate_provider_availability,
    migrate.migrate_historical_bookings,
]


@pytest.fixture
def migration_db():
    if os.environ.get("RUN_DB_TESTS") != "1":
        pytest.skip("Set RUN_DB_TESTS=1 and DB_* to run isolated PostgreSQL migration tests")
    import psycopg2

    params = migrate.get_db_connection_params()
    schema = "migration_test_" + uuid4().hex
    admin = psycopg2.connect(**params)
    admin.autocommit = True
    with admin.cursor() as cursor:
        cursor.execute(f'CREATE SCHEMA "{schema}"')

    conn = psycopg2.connect(**params)
    try:
        with conn.cursor() as cursor:
            cursor.execute(f'SET search_path TO "{schema}", public')
            cursor.execute((ROOT / "database/schema.sql").read_text())
        conn.commit()
        yield conn
    finally:
        conn.close()
        with admin.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


def _run_migration(conn):
    for step in STEPS:
        step(conn, DATA_DIR)


def _count(conn, table):
    with conn.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM {table}")
        return cursor.fetchone()[0]


def _csv_rows(name):
    return len(pd.read_csv(DATA_DIR / name))


def test_second_run_adds_no_rows(migration_db):
    _run_migration(migration_db)
    first = {t: _count(migration_db, t) for t in migrate.ALL_TABLES}

    _run_migration(migration_db)
    second = {t: _count(migration_db, t) for t in migrate.ALL_TABLES}

    assert second == first
    assert second["historical_bookings"] == _csv_rows("historical_bookings.csv")
    assert second["provider_availability"] == _csv_rows("provider_availability.csv")


def test_second_run_keeps_a_schedule_the_provider_edited(migration_db):
    _run_migration(migration_db)
    provider_id = str(pd.read_csv(DATA_DIR / "provider_availability.csv")["provider_id"].iloc[0]).strip()

    # The provider replaces the imported schedule with a single slot in the app.
    with migration_db.cursor() as cursor:
        cursor.execute("DELETE FROM provider_availability WHERE provider_id = %s", (provider_id,))
        cursor.execute(
            "INSERT INTO provider_availability (provider_id, day_of_week, start_time, end_time) "
            "VALUES (%s, 'Monday', '09:00', '12:00')",
            (provider_id,),
        )
    migration_db.commit()

    _run_migration(migration_db)

    with migration_db.cursor() as cursor:
        cursor.execute(
            "SELECT day_of_week, start_time::text, end_time::text FROM provider_availability "
            "WHERE provider_id = %s",
            (provider_id,),
        )
        assert cursor.fetchall() == [("Monday", "09:00:00", "12:00:00")]
