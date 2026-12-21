"""Use a disposable PostgreSQL server to verify password reset/login locking."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
import os
import shutil
import subprocess
import time

import pytest
from fastapi.security import OAuth2PasswordRequestForm
from sqlmodel import Session, create_engine
from sqlalchemy import text
from pwdlib.hashers.bcrypt import BcryptHasher

from app import crud
from app.api.router import auth
from app.core import security
from app.models import User


@pytest.fixture
def online_postgres():
  """Bind only a temporary Unix socket; never use the configured application DB."""
  binary = shutil.which('postgres')
  if binary is None:
    candidates = sorted(Path('/usr/lib/postgresql').glob('*/bin/postgres'))
    binary = str(candidates[-1]) if candidates else None
  
  if binary is None or os.geteuid() == 0:
    pytest.skip('PostgreSQL binaries and a non-root user are required')
  
  pg_bin = Path(binary).parent
  with TemporaryDirectory(prefix='hhiker-auth-') as folder:
    root = Path(folder)
    cluster, log = root / 'data', root / 'postgres.log'
    subprocess.run([str(pg_bin / 'initdb'), '-D', str(cluster), '-A', 'trust', '--no-locale', '--encoding=UTF8'], check=True, capture_output=True, text=True)
    result = subprocess.run([str(pg_bin / 'pg_ctl'), '-D', str(cluster), '-l', str(log), '-o', f"-F -h '' -k {root} -p 55497", '-w', 'start'], capture_output=True, text=True)
  
    assert result.returncode == 0, log.read_text()
    engine = create_engine(f'postgresql+psycopg:///postgres?host={root}&port=55497')
  
    try:
      User.__table__.create(engine)
      yield engine
    finally:
      engine.dispose()
      subprocess.run([str(pg_bin / 'pg_ctl'), '-D', str(cluster), '-m', 'fast', '-w', 'stop'], check=True, capture_output=True, text=True)


def test_reset_waits_for_login_upgrade_and_revokes_its_token(online_postgres, monkeypatch):
  """Force the original race and prove PostgreSQL blocks reset behind login's lock."""
  engine = online_postgres
  with Session(engine) as session:
    user = User(email='legacy@example.com', hashed_password=BcryptHasher().hash('old-password'))
    session.add(user)
    session.commit()
    user_id = user.id
  
  upgrading, release, resetting = Event(), Event(), Event()
  original_verify = crud.verify_password


  def paused_verify(password, hashed):
    result = original_verify(password, hashed)
    if result[1]:
      upgrading.set()
      assert release.wait(10)
    return result


  monkeypatch.setattr(crud, 'verify_password', paused_verify)
  pids = {}


  def login():
    with Session(engine) as session:
      pids['login'] = session.execute(text('SELECT pg_backend_pid()')).scalar_one()
      form = OAuth2PasswordRequestForm(username='legacy@example.com', password='old-password')
      return auth.login_user.__wrapped__(None, session, form).access_token


  def reset():
    with Session(engine) as session:
      pids['reset'] = session.execute(text('SELECT pg_backend_pid()')).scalar_one()
      resetting.set()
      return crud.reset_password(session=session, user_id=user_id, token_version=0, new_password='replacement-password')


  with ThreadPoolExecutor(max_workers=2) as pool:
    logged_in = pool.submit(login)
    try:
      assert upgrading.wait(10)
      changed = pool.submit(reset)
      assert resetting.wait(10)
      
      blocked = False
      deadline = time.monotonic() + 5
      with engine.connect() as connection:
        while time.monotonic() < deadline:
          blockers = connection.execute(text('SELECT pg_blocking_pids(:pid)'), {'pid': pids['reset']}).scalar_one()
          if pids['login'] in blockers:
            blocked = True
            break
          time.sleep(.02)
      
      assert blocked, 'Reset did not wait for the login row lock'
    finally:
      release.set()
    
    token = logged_in.result(10)
    assert changed.result(10)
  
  claims = security.decode_token(token, purpose='access')
  with Session(engine) as session:
    current = session.get(User, user_id)
    assert current.token_version == 1 and claims['ver'] == 0
    assert security.verify_password('replacement-password', current.hashed_password)[0]
    assert not security.verify_password('old-password', current.hashed_password)[0]


def test_migrated_postgres_matches_registered_metadata(online_postgres):
  """Exercise online Alembic and verify schema extraction sees the application tables."""
  from alembic import command
  from alembic.config import Config
  from alembic.autogenerate import compare_metadata
  from alembic.migration import MigrationContext
  from sqlmodel import SQLModel
  
  engine = online_postgres
  User.__table__.drop(engine)
  config = Config(str(Path(__file__).resolve().parents[1] / 'app/alembic.ini'))
  
  with engine.begin() as connection:
    config.attributes['connection'] = connection
    command.upgrade(config, 'head')
    context = MigrationContext.configure(connection, opts={'compare_type': True})
    differences = compare_metadata(context, SQLModel.metadata)
    assert not differences, differences
