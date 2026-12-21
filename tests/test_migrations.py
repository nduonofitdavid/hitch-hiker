"""Execute generated migrations against an isolated, socket-free PostgreSQL.

Tests skip when PostgreSQL binaries are unavailable. No application database or
configuration file is opened; the cluster lives in pytest's temporary directory.
"""
from io import StringIO
from pathlib import Path
import os
import shutil
import subprocess

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint
from sqlmodel import SQLModel


def migration_sql(target='head', *, start=None, downgrade=False):
  """Generate offline SQL for an upgrade or downgrade between Alembic revisions."""
  output = StringIO()
  config = Config(str(Path(__file__).resolve().parents[1] / 'app/alembic.ini'), output_buffer=output)
  revision = f'{start}:{target}' if start else target
  (command.downgrade if downgrade else command.upgrade)(config, revision, sql=True)
  return output.getvalue()


@pytest.fixture
def postgres(tmp_path):
  """Provide a SQL runner for an isolated PostgreSQL cluster without server sockets."""
  executable = shutil.which('postgres')
  if executable is None:
    candidates = sorted(Path('/usr/lib/postgresql').glob('*/bin/postgres'))
    executable = str(candidates[-1]) if candidates else None
  if executable is None or os.geteuid() == 0:
    pytest.skip('PostgreSQL binaries and a non-root user are needed for migration integration tests')
  pg_bin = Path(executable).parent
  cluster = tmp_path / 'postgres'
  initialized = subprocess.run([str(pg_bin / 'initdb'), '-D', str(cluster), '-A', 'trust', '--no-locale', '--encoding=UTF8'], capture_output=True, text=True)
  assert initialized.returncode == 0, initialized.stderr


  def execute(sql, *, expect_error=None):
    """Execute single-user PostgreSQL SQL and check for expected or unexpected errors."""
    result = subprocess.run([executable, '--single', '-j', '-D', str(cluster), 'postgres'], input=sql + '\n\n', capture_output=True, text=True)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    if expect_error:
      assert expect_error in output, output
    else:
      errors = [line for line in output.splitlines() if 'ERROR:' in line or 'FATAL:' in line]
      assert not errors, '\n'.join(errors[:5])
    return output


  return execute


def test_fresh_upgrade_matches_model_columns_and_reversible_enum_lifecycle(postgres):
  """Verify a fresh schema matches models and survives a full downgrade and upgrade."""
  postgres(migration_sql())
  assertions = []
  for table in SQLModel.metadata.sorted_tables:
    expected = ','.join(sorted(column.name for column in table.columns))
    assertions.append(f'''DO $$ BEGIN
      IF (SELECT string_agg(column_name, ',' ORDER BY column_name)
        FROM information_schema.columns WHERE table_schema = 'public' AND table_name = '{table.name}') IS DISTINCT FROM '{expected}' THEN
        RAISE EXCEPTION 'Column mismatch for {table.name}';
      END IF;
    END $$;''')
    for constraint in table.constraints:
      if isinstance(constraint, CheckConstraint):
        assertions.append(f'''DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = '"{table.name}"'::regclass AND conname = '{constraint.name}') THEN
            RAISE EXCEPTION 'Missing check {constraint.name}';
          END IF;
        END $$;''')
  postgres('\n\n'.join(assertions))
  postgres('''DO $$ BEGIN
    IF (SELECT character_maximum_length FROM information_schema.columns WHERE table_name = 'city' AND column_name = 'name') <> 128 THEN
      RAISE EXCEPTION 'City length mismatch';
    END IF;
    IF (SELECT numeric_scale FROM information_schema.columns WHERE table_name = 'route' AND column_name = 'price') <> 2 THEN
      RAISE EXCEPTION 'Money storage is not precise';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'ix_user_email_normalized' AND indexdef LIKE '%UNIQUE%lower%') THEN
      RAISE EXCEPTION 'Normalized email uniqueness missing';
    END IF;
  END $$;''')
  postgres(migration_sql('base', start='head', downgrade=True))
  # Offline upgrade SQL always creates Alembic's bookkeeping table; an online
  # upgrade would detect the empty table left by downgrade automatically.
  postgres('DROP TABLE alembic_version;')
  postgres(migration_sql())


LEGACY_DATA = '''
INSERT INTO "user" (id, email, is_active, is_superuser, hashed_password)
  VALUES ('00000000-0000-0000-0000-000000000001', 'Admin@Example.COM', true, true, 'test-hash');

INSERT INTO country (id, name) VALUES ('00000000-0000-0000-0000-000000000002', 'Nigeria');

INSERT INTO city (id, name, country) VALUES ('00000000-0000-0000-0000-000000000003', 'Abuja', '00000000-0000-0000-0000-000000000002');

INSERT INTO contributor (id, user_id, is_enabled, data_joined, approved_by)
  VALUES ('00000000-0000-0000-0000-000000000004', '00000000-0000-0000-0000-000000000001', true, '2025-01-02T03:04:05Z', '00000000-0000-0000-0000-000000000001');

INSERT INTO userstats (id, user_id, no_of_trips, distance_covered, total_spent, average_time)
  VALUES ('00000000-0000-0000-0000-000000000005', '00000000-0000-0000-0000-000000000001', 3, 1000, 200, 10);

INSERT INTO place (id, name, latitude, longitude, is_active, description, city, country)
  VALUES ('00000000-0000-0000-0000-000000000006', 'Museum', 9.0, 7.0, true, 'Legacy place', '00000000-0000-0000-0000-000000000003', '00000000-0000-0000-0000-000000000002');

INSERT INTO flagplace (id, flagged_by, place_id, reason, date_flagged)
  VALUES ('00000000-0000-0000-0000-000000000007', '00000000-0000-0000-0000-000000000001', '00000000-0000-0000-0000-000000000006', 'Needs verification', '2025-02-01T00:00:00Z');
'''


def test_existing_data_survives_rename_backfills_and_head_reconciliation(postgres):
  """Verify staged migrations preserve legacy dates, durations, flags, and accounts."""
  postgres(migration_sql('74e124ce9c7c'))
  postgres(LEGACY_DATA)
  postgres(migration_sql('38ee8cc5ca4b', start='74e124ce9c7c'))
  # Reconcile databases that already applied the original last migration.
  postgres('ALTER TABLE tripstore ADD CONSTRAINT "enforce trip uniqueness" UNIQUE (id, user_id, trip_status, carried_out_at);')
  postgres(migration_sql(start='38ee8cc5ca4b'))
  postgres('''DO $$ BEGIN
    IF (SELECT total_time FROM userstats) <> 30 THEN RAISE EXCEPTION 'Lost trip duration'; END IF;
    IF (SELECT date_joined FROM contributor) <> '2025-01-02T03:04:05Z'::timestamptz THEN RAISE EXCEPTION 'Lost join date'; END IF;
    IF (SELECT status FROM flagplace) <> 'PENDING' THEN RAISE EXCEPTION 'Lost flag status'; END IF;
    IF (SELECT email FROM "user") <> 'admin@example.com' THEN RAISE EXCEPTION 'Email was not normalized'; END IF;
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'enforce trip uniqueness') THEN RAISE EXCEPTION 'Redundant trip constraint remains'; END IF;
  END $$;''')
  postgres(migration_sql('74e124ce9c7c', start='head', downgrade=True))
  postgres('''DO $$ BEGIN
    IF (SELECT average_time FROM userstats) <> 10 THEN RAISE EXCEPTION 'Lost average during downgrade'; END IF;
    IF (SELECT data_joined FROM contributor) <> '2025-01-02T03:04:05Z'::timestamptz THEN RAISE EXCEPTION 'Lost join date during downgrade'; END IF;
  END $$;''')
  postgres(migration_sql(start='74e124ce9c7c'))


def test_email_collision_stops_migration_without_changing_accounts(postgres):
  """Verify ambiguous normalized emails abort migration without changing accounts."""
  postgres(migration_sql('38ee8cc5ca4b'))
  postgres('''INSERT INTO "user" (id, email, is_active, is_superuser, hashed_password) VALUES
    ('00000000-0000-0000-0000-000000000001', 'User@example.com', true, false, 'first'),
    ('00000000-0000-0000-0000-000000000002', 'user@example.com', true, false, 'second');''')
  postgres(migration_sql(start='38ee8cc5ca4b'), expect_error='Duplicate normalized email addresses must be resolved')
  postgres('''DO $$ BEGIN
    IF (SELECT count(*) FROM "user") <> 2 THEN RAISE EXCEPTION 'Accounts were changed'; END IF;
    IF (SELECT version_num FROM alembic_version) <> '38ee8cc5ca4b' THEN RAISE EXCEPTION 'Failed migration was committed'; END IF;
  END $$;''')


@pytest.mark.parametrize('not_valid', [False, True], ids=['validated', 'not-valid'])
@pytest.mark.parametrize('condition', [
  '((time > 0) AND (time < 1e308))',
  '''"time" > 0::double precision AND "time" < ('1e308'::numeric)::double precision''',
], ids=['plain', 'explicit-casts'])
def test_existing_equivalent_check_is_preserved_and_validated(postgres, not_valid, condition):
  """Reuse an equivalent legacy check and validate it before completing the upgrade."""
  postgres(migration_sql('38ee8cc5ca4b'))
  postgres(f'''ALTER TABLE route ADD CONSTRAINT ck_route_time
    CHECK ({condition}){' NOT VALID' if not_valid else ''};

    CREATE TABLE migration_test_constraint AS SELECT oid AS constraint_oid
      FROM pg_constraint WHERE conrelid = 'route'::regclass AND conname = 'ck_route_time';''')
  postgres(migration_sql(start='38ee8cc5ca4b'))
  postgres('''DO $$ BEGIN
    IF (SELECT oid FROM pg_constraint
      WHERE conrelid = 'route'::regclass AND conname = 'ck_route_time')
      IS DISTINCT FROM (SELECT constraint_oid FROM migration_test_constraint) THEN
      RAISE EXCEPTION 'Equivalent check was replaced';
    END IF;
    IF NOT (SELECT convalidated FROM pg_constraint
      WHERE conrelid = 'route'::regclass AND conname = 'ck_route_time') THEN
      RAISE EXCEPTION 'Existing check was not validated';
    END IF;
    IF (SELECT version_num FROM alembic_version) IS DISTINCT FROM 'e7a19c4d520b'
      OR (SELECT version FROM graphrevision WHERE id = 1) IS DISTINCT FROM 1 THEN
      RAISE EXCEPTION 'Upgrade did not reach head and initialize graph revision';
    END IF;
  END $$;''')


@pytest.mark.parametrize('definition', ['CHECK (time >= 0)', 'UNIQUE (time)'], ids=['different-rule', 'different-type'])
def test_existing_conflicting_check_name_stops_upgrade_atomically(postgres, definition):
  """Reject conflicting constraints without changing their definition or committing schema changes."""
  postgres(migration_sql('38ee8cc5ca4b'))
  postgres(f'''ALTER TABLE route ADD CONSTRAINT ck_route_time {definition};

    CREATE TABLE migration_test_constraint AS SELECT oid AS constraint_oid,
      pg_get_constraintdef(oid) AS definition FROM pg_constraint
      WHERE conrelid = 'route'::regclass AND conname = 'ck_route_time';''')
  output = postgres(migration_sql(start='38ee8cc5ca4b'), expect_error='reconcile')
  assert 'ck_route_time' in output
  postgres('''DO $$ BEGIN
    IF (SELECT version_num FROM alembic_version) IS DISTINCT FROM '38ee8cc5ca4b'
      OR to_regclass('public.graphrevision') IS NOT NULL THEN
      RAISE EXCEPTION 'Failed migration committed schema changes';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN migration_test_constraint saved
      ON c.oid = saved.constraint_oid AND pg_get_constraintdef(c.oid) = saved.definition
      WHERE c.conrelid = 'route'::regclass AND c.conname = 'ck_route_time') THEN
      RAISE EXCEPTION 'Conflicting legacy constraint was changed';
    END IF;
  END $$;''')


def test_existing_unvalidated_check_with_invalid_rows_stops_upgrade_atomically(postgres):
  """Preserve invalid legacy rows and the unvalidated check when validation fails."""
  postgres(migration_sql('38ee8cc5ca4b'))
  postgres('''INSERT INTO country (id, name)
      VALUES ('00000000-0000-0000-0000-000000000001', 'Nigeria');

    INSERT INTO city (id, name, country)
      VALUES ('00000000-0000-0000-0000-000000000002', 'Abuja', '00000000-0000-0000-0000-000000000001');

    INSERT INTO stops (id, name, latitude, longitude, city, country) VALUES
      ('00000000-0000-0000-0000-000000000003', 'First', 9.0, 7.0,
        '00000000-0000-0000-0000-000000000002', '00000000-0000-0000-0000-000000000001'),
      ('00000000-0000-0000-0000-000000000004', 'Second', 9.1, 7.1,
        '00000000-0000-0000-0000-000000000002', '00000000-0000-0000-0000-000000000001');

    INSERT INTO route (id, start, "end", time, price)
      VALUES ('00000000-0000-0000-0000-000000000005',
        '00000000-0000-0000-0000-000000000003', '00000000-0000-0000-0000-000000000004', 0, 100);

    ALTER TABLE route ADD CONSTRAINT ck_route_time CHECK (time > 0 AND time < 1e308) NOT VALID;

    CREATE TABLE migration_test_constraint AS SELECT oid AS constraint_oid
      FROM pg_constraint WHERE conrelid = 'route'::regclass AND conname = 'ck_route_time';''')
  output = postgres(migration_sql(start='38ee8cc5ca4b'), expect_error='is violated by some row')
  assert 'ck_route_time' in output
  postgres('''DO $$ BEGIN
    IF (SELECT version_num FROM alembic_version) IS DISTINCT FROM '38ee8cc5ca4b'
      OR to_regclass('public.graphrevision') IS NOT NULL
      OR (SELECT time FROM route) IS DISTINCT FROM 0::double precision THEN
      RAISE EXCEPTION 'Failed validation changed legacy state';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint c JOIN migration_test_constraint saved
      ON c.oid = saved.constraint_oid WHERE c.conrelid = 'route'::regclass
      AND c.conname = 'ck_route_time' AND NOT c.convalidated) THEN
      RAISE EXCEPTION 'Failed validation changed the existing constraint';
    END IF;
  END $$;''')


MONEY_CHECKS = (
  ('route', 'ck_route_price', 'price >= 0 AND price < 1e12'),
  ('tripstore', 'ck_tripstore_price', 'price >= 0 AND price < 1e12'),
  ('userstats', 'ck_userstats_nonnegative', 'no_of_trips >= 0 AND distance_covered >= 0 AND distance_covered < 1e308 AND total_spent >= 0 AND total_spent < 1e12 AND total_time >= 0 AND total_time < 1e308'),
)


@pytest.fixture
def legacy_money_checks(postgres, request):
  """Create legacy Float money values and the checks that depend on their old type."""
  not_valid, upper_bound = getattr(request, 'param', (False, '1e12'))
  postgres(migration_sql('74e124ce9c7c'))
  postgres(LEGACY_DATA)
  postgres(migration_sql('38ee8cc5ca4b', start='74e124ce9c7c'))
  postgres('''INSERT INTO stops (id, name, latitude, longitude, city, country) VALUES
    ('00000000-0000-0000-0000-000000000010', 'First', 9.0, 7.0,
      '00000000-0000-0000-0000-000000000003', '00000000-0000-0000-0000-000000000002'),
    ('00000000-0000-0000-0000-000000000011', 'Second', 9.1, 7.1,
      '00000000-0000-0000-0000-000000000003', '00000000-0000-0000-0000-000000000002');

    INSERT INTO route (id, start, "end", time, price)
      VALUES ('00000000-0000-0000-0000-000000000012',
        '00000000-0000-0000-0000-000000000010', '00000000-0000-0000-0000-000000000011', 10, 10.125);

    INSERT INTO tripstore (id, user_id, distance, price, time, start_latitude,
      start_longitude, stop_latitude, stop_longitude, trip_status, carried_out_at)
      VALUES ('00000000-0000-0000-0000-000000000013',
        '00000000-0000-0000-0000-000000000001', 1000, 20.125, 10,
        9.0, 7.0, 9.1, 7.1, 'COMPLETED', '2025-03-01T00:00:00Z');

    UPDATE userstats SET total_spent = 30.125;''')
  for table, name, condition in MONEY_CHECKS:
    postgres(f'''ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({condition.replace('1e12', upper_bound)})
      {'NOT VALID' if not_valid else ''};''')
  return postgres


@pytest.mark.parametrize('legacy_money_checks', [
  (False, '1e12'), (True, '1e12'), (False, '1e308'), (True, '1e308'),
], indirect=True, ids=['1e12-validated', '1e12-not-valid', '1e308-validated', '1e308-not-valid'])
def test_existing_money_checks_follow_numeric_conversion(legacy_money_checks):
  """Rebuild matching Float checks for precise money without losing or misrounding rows."""
  postgres = legacy_money_checks
  postgres(migration_sql(start='38ee8cc5ca4b'))
  postgres('''DO $$ BEGIN
    IF (SELECT version_num FROM alembic_version) IS DISTINCT FROM 'e7a19c4d520b'
      OR (SELECT version FROM graphrevision WHERE id = 1) IS DISTINCT FROM 1 THEN
      RAISE EXCEPTION 'Money check upgrade did not reach head';
    END IF;
    IF (SELECT count(*) FROM information_schema.columns
      WHERE ((table_name IN ('route', 'tripstore') AND column_name = 'price')
        OR (table_name = 'userstats' AND column_name = 'total_spent'))
      AND data_type = 'numeric' AND numeric_precision = 14 AND numeric_scale = 2) <> 3 THEN
      RAISE EXCEPTION 'Money columns were not converted to Numeric(14, 2)';
    END IF;
    IF (SELECT price FROM route WHERE id = '00000000-0000-0000-0000-000000000012') IS DISTINCT FROM 10.13::numeric
      OR (SELECT price FROM tripstore WHERE id = '00000000-0000-0000-0000-000000000013') IS DISTINCT FROM 20.13::numeric
      OR (SELECT total_spent FROM userstats WHERE id = '00000000-0000-0000-0000-000000000005') IS DISTINCT FROM 30.13::numeric THEN
      RAISE EXCEPTION 'Money conversion changed row identities or rounded values incorrectly';
    END IF;
    IF (SELECT count(*) FROM pg_constraint
      WHERE conname IN ('ck_route_price', 'ck_tripstore_price', 'ck_userstats_nonnegative')
      AND contype = 'c' AND convalidated) <> 3 THEN
      RAISE EXCEPTION 'Money checks were not restored and validated';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_constraint
      WHERE conname IN ('ck_route_price', 'ck_tripstore_price', 'ck_userstats_nonnegative')
      AND pg_get_expr(conbin, conrelid) ~ '(price|total_spent)[" )]*::double precision') THEN
      RAISE EXCEPTION 'Money checks still cast money values back to Float';
    END IF;
  END $$;''')


@pytest.mark.parametrize(('table', 'name', 'column'), [
  ('route', 'ck_route_price', 'price'),
  ('tripstore', 'ck_tripstore_price', 'price'),
  ('userstats', 'ck_userstats_nonnegative', 'total_spent'),
])
def test_existing_conflicting_money_check_preserves_legacy_state(legacy_money_checks, table, name, column):
  """Reject a different money rule and roll back any checked constraints and type changes."""
  postgres = legacy_money_checks
  postgres(f'''ALTER TABLE {table} DROP CONSTRAINT {name};

    ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({column} >= 0 AND {column} < 1e10);

    CREATE TABLE migration_test_constraint AS SELECT oid AS constraint_oid,
      pg_get_constraintdef(oid) AS definition FROM pg_constraint
      WHERE conname IN ('ck_route_price', 'ck_tripstore_price', 'ck_userstats_nonnegative');''')
  output = postgres(migration_sql(start='38ee8cc5ca4b'),
    expect_error=f'Constraint {name} on {table} has a conflicting definition')
  assert 'reconcile' in output
  postgres('''DO $$ BEGIN
    IF (SELECT version_num FROM alembic_version) IS DISTINCT FROM '38ee8cc5ca4b'
      OR to_regclass('public.graphrevision') IS NOT NULL THEN
      RAISE EXCEPTION 'Conflicting money check migration committed schema changes';
    END IF;
    IF (SELECT count(*) FROM information_schema.columns
      WHERE ((table_name IN ('route', 'tripstore') AND column_name = 'price')
        OR (table_name = 'userstats' AND column_name = 'total_spent'))
      AND data_type = 'double precision') <> 3 THEN
      RAISE EXCEPTION 'Failed money migration changed legacy column types';
    END IF;
    IF (SELECT price FROM route WHERE id = '00000000-0000-0000-0000-000000000012') IS DISTINCT FROM 10.125::double precision
      OR (SELECT price FROM tripstore WHERE id = '00000000-0000-0000-0000-000000000013') IS DISTINCT FROM 20.125::double precision
      OR (SELECT total_spent FROM userstats WHERE id = '00000000-0000-0000-0000-000000000005') IS DISTINCT FROM 30.125::double precision THEN
      RAISE EXCEPTION 'Failed money migration changed legacy rows';
    END IF;
    IF (SELECT count(*) FROM pg_constraint c JOIN migration_test_constraint saved
      ON c.oid = saved.constraint_oid AND pg_get_constraintdef(c.oid) = saved.definition) <> 3 THEN
      RAISE EXCEPTION 'Failed money migration changed legacy constraints';
    END IF;
  END $$;''')


@pytest.mark.parametrize('legacy_money_checks', [(False, '1e308')], indirect=True, ids=['1e308'])
def test_existing_broad_money_check_rejects_unrepresentable_amount_atomically(legacy_money_checks):
  """Preserve an old broad rule and its data when Numeric(14, 2) cannot hold an amount."""
  postgres = legacy_money_checks
  postgres('''UPDATE route SET price = 1e12;

    CREATE TABLE migration_test_constraint AS SELECT oid AS constraint_oid,
      pg_get_constraintdef(oid) AS definition FROM pg_constraint
      WHERE conname IN ('ck_route_price', 'ck_tripstore_price', 'ck_userstats_nonnegative');''')
  postgres(migration_sql(start='38ee8cc5ca4b'), expect_error='numeric field overflow')
  postgres('''DO $$ BEGIN
    IF (SELECT version_num FROM alembic_version) IS DISTINCT FROM '38ee8cc5ca4b'
      OR to_regclass('public.graphrevision') IS NOT NULL
      OR (SELECT price FROM route) IS DISTINCT FROM 1e12::double precision THEN
      RAISE EXCEPTION 'Failed numeric conversion changed legacy state';
    END IF;
    IF (SELECT count(*) FROM information_schema.columns
      WHERE ((table_name IN ('route', 'tripstore') AND column_name = 'price')
        OR (table_name = 'userstats' AND column_name = 'total_spent'))
      AND data_type = 'double precision') <> 3 THEN
      RAISE EXCEPTION 'Failed numeric conversion changed legacy column types';
    END IF;
    IF (SELECT count(*) FROM pg_constraint c JOIN migration_test_constraint saved
      ON c.oid = saved.constraint_oid AND pg_get_constraintdef(c.oid) = saved.definition) <> 3 THEN
      RAISE EXCEPTION 'Failed numeric conversion changed legacy constraints';
    END IF;
  END $$;''')


def test_existing_unvalidated_money_check_rejects_invalid_amount_after_rounding(legacy_money_checks):
  """Reject an amount that remains invalid after conversion without changing legacy rows."""
  postgres = legacy_money_checks
  postgres('''ALTER TABLE route DROP CONSTRAINT ck_route_price;

    UPDATE route SET price = -0.01;

    ALTER TABLE route ADD CONSTRAINT ck_route_price CHECK (price >= 0 AND price < 1e12) NOT VALID;

    CREATE TABLE migration_test_constraint AS SELECT oid AS constraint_oid,
      pg_get_constraintdef(oid) AS definition FROM pg_constraint
      WHERE conname IN ('ck_route_price', 'ck_tripstore_price', 'ck_userstats_nonnegative');''')
  postgres(migration_sql(start='38ee8cc5ca4b'),
    expect_error='check constraint "ck_route_price" of relation "route" is violated by some row')
  postgres('''DO $$ BEGIN
    IF (SELECT version_num FROM alembic_version) IS DISTINCT FROM '38ee8cc5ca4b'
      OR to_regclass('public.graphrevision') IS NOT NULL
      OR (SELECT price FROM route) IS DISTINCT FROM -0.01::double precision THEN
      RAISE EXCEPTION 'Failed converted money validation changed legacy state';
    END IF;
    IF (SELECT count(*) FROM information_schema.columns
      WHERE ((table_name IN ('route', 'tripstore') AND column_name = 'price')
        OR (table_name = 'userstats' AND column_name = 'total_spent'))
      AND data_type = 'double precision') <> 3 THEN
      RAISE EXCEPTION 'Failed converted money validation changed legacy column types';
    END IF;
    IF (SELECT count(*) FROM pg_constraint c JOIN migration_test_constraint saved
      ON c.oid = saved.constraint_oid AND pg_get_constraintdef(c.oid) = saved.definition) <> 3
      OR (SELECT convalidated FROM pg_constraint WHERE conname = 'ck_route_price') THEN
      RAISE EXCEPTION 'Failed converted money validation changed legacy constraints';
    END IF;
  END $$;''')


def test_existing_unvalidated_money_check_accepts_amount_valid_after_rounding(legacy_money_checks):
  """Keep established rounding behavior while validating the final Numeric money rule."""
  postgres = legacy_money_checks
  postgres('''ALTER TABLE route DROP CONSTRAINT ck_route_price;

    UPDATE route SET price = -0.004;

    ALTER TABLE route ADD CONSTRAINT ck_route_price CHECK (price >= 0 AND price < 1e12) NOT VALID;''')
  postgres(migration_sql(start='38ee8cc5ca4b'))
  postgres('''DO $$ BEGIN
    IF (SELECT version_num FROM alembic_version) IS DISTINCT FROM 'e7a19c4d520b'
      OR (SELECT version FROM graphrevision WHERE id = 1) IS DISTINCT FROM 1 THEN
      RAISE EXCEPTION 'Rounded money upgrade did not reach head';
    END IF;
    IF (SELECT price FROM route WHERE id = '00000000-0000-0000-0000-000000000012') IS DISTINCT FROM 0.00::numeric
      OR (SELECT count(*) FROM information_schema.columns
        WHERE table_name = 'route' AND column_name = 'price'
        AND data_type = 'numeric' AND numeric_precision = 14 AND numeric_scale = 2) <> 1 THEN
      RAISE EXCEPTION 'Legacy rounding behavior was not preserved';
    END IF;
    IF (SELECT count(*) FROM pg_constraint
      WHERE conname IN ('ck_route_price', 'ck_tripstore_price', 'ck_userstats_nonnegative')
      AND contype = 'c' AND convalidated) <> 3
      OR EXISTS (SELECT 1 FROM pg_constraint
        WHERE conname IN ('ck_route_price', 'ck_tripstore_price', 'ck_userstats_nonnegative')
        AND pg_get_expr(conbin, conrelid) ~ '(price|total_spent)[" )]*::double precision') THEN
      RAISE EXCEPTION 'Rounded money upgrade did not validate Numeric money checks';
    END IF;
  END $$;''')


@pytest.fixture
def legacy_place_edit(postgres):
  """Create a linked legacy place edit at the revision before canonical storage."""
  postgres(migration_sql('74e124ce9c7c'))
  postgres(LEGACY_DATA)
  postgres(migration_sql('a23f6a1d4b90', start='74e124ce9c7c'))
  postgres('''UPDATE place SET created_by = '00000000-0000-0000-0000-000000000001';
    INSERT INTO contributorrecord (id, contributor_id, action_type, contribution_status,
      description, target_type, target_id, submitted_at)
    VALUES ('00000000-0000-0000-0000-000000000008',
      '00000000-0000-0000-0000-000000000004', 'UPDATE', 'PENDING', 'Edit museum',
      'place', '00000000-0000-0000-0000-000000000006', '2025-03-01T00:00:00Z');
    INSERT INTO pendingplace (id, place_id, record_id, submitted_by, name,
      latitude, longitude, description, city, country, place_type,
      status, submitted_at)
    VALUES ('00000000-0000-0000-0000-000000000009',
      '00000000-0000-0000-0000-000000000006', '00000000-0000-0000-0000-000000000008',
      '00000000-0000-0000-0000-000000000001', 'Updated museum', 9.1, 7.1,
      'An updated description of the museum and its public collections.',
      '00000000-0000-0000-0000-000000000003', '00000000-0000-0000-0000-000000000002',
      NULL, 'PENDING', '2025-02-28T00:00:00Z');''')
  return postgres


def test_canonical_place_edit_preserves_payload_identity_and_roundtrips(legacy_place_edit):
  """Verify a linked legacy proposal retains its ID, payload, and times across revisions."""
  postgres = legacy_place_edit
  postgres(migration_sql(start='a23f6a1d4b90'))
  postgres('''DO $$ BEGIN
    IF to_regclass('public.pendingplace') IS NOT NULL THEN
      RAISE EXCEPTION 'Duplicate proposal table remains';
    END IF;
    IF (SELECT pending_place_id FROM contributorrecord) <> '00000000-0000-0000-0000-000000000009'::uuid
      OR (SELECT proposed_changes->>'name' FROM contributorrecord) <> 'Updated museum'
      OR (SELECT proposed_changes->>'city' FROM contributorrecord) <> '00000000-0000-0000-0000-000000000003'
      OR (SELECT submitted_at FROM contributorrecord) <> '2025-02-28T00:00:00Z'::timestamptz THEN
      RAISE EXCEPTION 'Canonical proposal lost legacy data';
    END IF;
  END $$;''')
  postgres('''UPDATE contributorrecord SET contribution_status = 'ACCEPTED',
    reviewed_by = '00000000-0000-0000-0000-000000000001',
    reviewed_at = '2025-03-02T00:00:00Z';''')
  postgres(migration_sql('a23f6a1d4b90', start='head', downgrade=True))
  postgres('''DO $$ BEGIN
    IF (SELECT id FROM pendingplace) <> '00000000-0000-0000-0000-000000000009'::uuid
      OR (SELECT record_id FROM pendingplace) <> '00000000-0000-0000-0000-000000000008'::uuid
      OR (SELECT submitted_by FROM pendingplace) <> '00000000-0000-0000-0000-000000000001'::uuid
      OR (SELECT status FROM pendingplace) <> 'ACCEPTED'
      OR (SELECT reviewed_at FROM pendingplace) <> '2025-03-02T00:00:00Z'::timestamptz THEN
      RAISE EXCEPTION 'Legacy proposal reconstruction lost canonical data';
    END IF;
  END $$;''')
  postgres(migration_sql(start='a23f6a1d4b90'))


@pytest.mark.parametrize(('mutation', 'message'), [
  ('UPDATE pendingplace SET record_id = NULL', 'has no linked contribution'),
  ("UPDATE contributorrecord SET action_type = 'CREATE'", 'conflicts with contribution target or action'),
  ("UPDATE contributorrecord SET target_type = 'stop'", 'conflicts with contribution target or action'),
  ("UPDATE contributorrecord SET target_id = '00000000-0000-0000-0000-000000000007'", 'conflicts with contribution target or action'),
  ('UPDATE place SET created_by = NULL', 'has conflicting or missing ownership'),
  ("UPDATE pendingplace SET status = 'ACCEPTED'", 'has conflicting review status'),
  ('''UPDATE contributorrecord SET proposed_changes = '{"name": "Conflicting proposal"}' ''', 'differs from its recorded proposal'),
])
def test_canonical_place_edit_rejects_conflicts_without_losing_legacy_rows(legacy_place_edit, mutation, message):
  """Verify ambiguous legacy edits abort atomically without removing their stored rows."""
  postgres = legacy_place_edit
  postgres(mutation + ';')
  postgres(migration_sql(start='a23f6a1d4b90'), expect_error=message)
  postgres('''DO $$ BEGIN
    IF (SELECT count(*) FROM pendingplace) <> 1
      OR (SELECT version_num FROM alembic_version) <> 'a23f6a1d4b90'
      OR EXISTS (SELECT 1 FROM information_schema.columns
        WHERE table_name = 'contributorrecord' AND column_name = 'pending_place_id') THEN
      RAISE EXCEPTION 'Failed canonical migration changed legacy state';
    END IF;
  END $$;''')


def test_canonical_place_edit_accepts_equivalent_recorded_json(legacy_place_edit):
  """Verify JSON field ordering and equivalent numeric forms do not create false conflicts."""
  postgres = legacy_place_edit
  postgres('''UPDATE contributorrecord r SET proposed_changes = json_build_object(
    'country', p.country, 'city', p.city, 'place_type', p.place_type,
    'description', p.description, 'longitude', 7.1000, 'latitude', 9.1000, 'name', p.name)
    FROM pendingplace p WHERE p.record_id = r.id;''')
  postgres(migration_sql(start='a23f6a1d4b90'))


def test_canonical_place_edit_prefers_canonical_review_timestamp(legacy_place_edit):
  """Verify duplicate review timestamps cannot overwrite the canonical review history."""
  postgres = legacy_place_edit
  postgres('''UPDATE contributorrecord SET contribution_status = 'DENIED',
      reviewed_at = '2025-03-03T00:00:00Z';
    UPDATE pendingplace SET status = 'DENIED', reviewed_at = '2025-03-02T00:00:00Z';''')
  postgres(migration_sql(start='a23f6a1d4b90'))
  postgres('''DO $$ BEGIN
    IF (SELECT reviewed_at FROM contributorrecord) <> '2025-03-03T00:00:00Z'::timestamptz THEN
      RAISE EXCEPTION 'Canonical review history was overwritten';
    END IF;
  END $$;''')


def test_canonical_place_edit_preserves_legacy_review_time_when_missing(legacy_place_edit):
  """Verify an absent canonical review timestamp uses its linked legacy review time."""
  postgres = legacy_place_edit
  postgres('''UPDATE contributorrecord SET contribution_status = 'DENIED';
    UPDATE pendingplace SET status = 'DENIED', reviewed_at = '2025-03-02T00:00:00Z';''')
  postgres(migration_sql(start='a23f6a1d4b90'))
  postgres('''DO $$ BEGIN
    IF (SELECT reviewed_at FROM contributorrecord) <> '2025-03-02T00:00:00Z'::timestamptz THEN
      RAISE EXCEPTION 'Linked legacy review timestamp was lost';
    END IF;
  END $$;''')


def test_canonical_place_edit_rejects_conflicting_submitter(legacy_place_edit):
  """Verify an edit cannot claim a submitter different from its contributor's account."""
  postgres = legacy_place_edit
  postgres('''INSERT INTO "user" (id, email, is_active, is_superuser, hashed_password, token_version)
    VALUES ('00000000-0000-0000-0000-000000000010', 'other@example.com', true, false, 'hash', 0);
    UPDATE pendingplace SET submitted_by = '00000000-0000-0000-0000-000000000010';''')
  postgres(migration_sql(start='a23f6a1d4b90'), expect_error='has conflicting or missing ownership')


def test_canonical_place_edit_rejects_duplicate_record_bindings(legacy_place_edit):
  """Verify preexisting duplicate bindings cannot silently discard a legacy edit."""
  postgres = legacy_place_edit
  postgres('''ALTER TABLE pendingplace DROP CONSTRAINT pendingplace_record_id_key;
    INSERT INTO pendingplace SELECT name, latitude, longitude, description, city, country,
      place_type, '00000000-0000-0000-0000-000000000010'::uuid, place_id, record_id,
      submitted_by, status, submitted_at, reviewed_at FROM pendingplace;''')
  postgres(migration_sql(start='a23f6a1d4b90'), expect_error='Multiple pending place edits reference one contribution')
  postgres('''DO $$ BEGIN
    IF (SELECT count(*) FROM pendingplace) <> 2 THEN RAISE EXCEPTION 'Duplicate edit was lost'; END IF;
  END $$;''')


def test_canonical_place_edit_downgrade_rejects_invalid_proposal_atomically(legacy_place_edit):
  """Verify invalid canonical proposals abort downgrade before recreating duplicate storage."""
  postgres = legacy_place_edit
  postgres(migration_sql(start='a23f6a1d4b90'))
  postgres('''UPDATE contributorrecord SET proposed_changes = '{"name": "Incomplete"}';''')
  postgres(migration_sql('a23f6a1d4b90', start='head', downgrade=True), expect_error='has an invalid place proposal')
  postgres('''DO $$ BEGIN
    IF to_regclass('public.pendingplace') IS NOT NULL
      OR (SELECT version_num FROM alembic_version) <> 'e7a19c4d520b' THEN
      RAISE EXCEPTION 'Failed downgrade changed canonical storage';
    END IF;
  END $$;''')


def test_walking_links_upgrade_downgrade_and_geometry_type(postgres):
  """The feature adds JSONB paths and rolls back without touching existing rides."""
  postgres(migration_sql('d6e4b8a29f10'))
  postgres(migration_sql(start='d6e4b8a29f10'))
  postgres('''DO $$ BEGIN
    IF (SELECT data_type FROM information_schema.columns
      WHERE table_name = 'walkingsegment' AND column_name = 'geometry') <> 'jsonb' THEN
      RAISE EXCEPTION 'Walking paths must use JSONB';
    END IF;
    IF (SELECT count(*) FROM pg_constraint WHERE conrelid = 'walkingsegment'::regclass
      AND contype = 'f') <> 3 THEN RAISE EXCEPTION 'Missing endpoint or reviewer references'; END IF;
  END $$;''')
  postgres(migration_sql('d6e4b8a29f10', start='head', downgrade=True))
  postgres('''DO $$ BEGIN
    IF to_regclass('public.walkingsegment') IS NOT NULL THEN
      RAISE EXCEPTION 'Walking table not removed';
    END IF;
    IF to_regclass('public.route') IS NULL THEN RAISE EXCEPTION 'Rides removed'; END IF;
  END $$;''')
  postgres(migration_sql(start='d6e4b8a29f10'))


def test_ambiguous_single_stop_walking_draft_is_preserved(postgres):
  """Do not guess a second endpoint or lose an unverified legacy path."""
  postgres(migration_sql('d6e4b8a29f10'))
  postgres('CREATE TABLE walkingsegment (stop_id uuid, geometry jsonb);')
  postgres(migration_sql(start='d6e4b8a29f10'), expect_error='verified endpoint reconciliation')
  postgres('''DO $$ BEGIN
    IF (SELECT version_num FROM alembic_version) <> 'd6e4b8a29f10' THEN
      RAISE EXCEPTION 'Failed reconciliation advanced the migration';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
      WHERE table_name = 'walkingsegment' AND column_name = 'stop_id') THEN
      RAISE EXCEPTION 'Legacy draft was replaced';
    END IF;
  END $$;''')
