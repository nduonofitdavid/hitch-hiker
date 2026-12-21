"""Test settings validation, import safety, and atomic data-file provisioning."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event
import os
import subprocess
import sys

import pytest
from pydantic import ValidationError

from app.core import config


def settings(**overrides):
  """Build settings from synthetic environment values and explicit overrides."""
  return config.Settings(_env_file=None, **overrides)


@pytest.mark.parametrize('routable,penalties', [
  ('["primary", "residential"]', '{"primary": 1.0, "residential": 1.2}'),
  ("{'primary', 'residential'}", "{'primary': 1.0, 'residential': 1.2}"),
])
def test_json_and_legacy_routing_configuration(routable, penalties):
  """Verify JSON and legacy literals produce equivalent routing settings."""
  value = settings(ROUTABLE=routable, ROAD_PENALTY=penalties)
  assert value.ROUTABLE == {'primary', 'residential'}
  assert value.ROAD_PENALTY == {'primary': 1.0, 'residential': 1.2}


@pytest.mark.parametrize('overrides', [
  {'ROUTABLE': '[]'},
  {'ROUTABLE': '[" "]'},
  {'ROUTABLE': '["primary"]', 'ROAD_PENALTY': '{}'},
  {'ROAD_PENALTY': '{"primary": 0, "residential": 1}'},
  {'ROAD_PENALTY': '{"primary": -1, "residential": 1}'},
  {'ROAD_PENALTY': '{"primary": Infinity, "residential": 1}'},
  {'ROAD_PENALTY': '{"primary": NaN, "residential": 1}'},
  {'ROAD_PENALTY': 'not a dictionary'},
  {'OPTIMISTIC_SPEED': 0},
  {'MAX_SNAP_DISTANCE_M': float('inf')},
  {'BASE_PRICE': -1},
  {'SMTP_SSL': True, 'SMTP_TLS': True},
])
def test_invalid_configuration_is_rejected_without_provisioning(overrides, monkeypatch):
  """Verify invalid settings fail validation without downloading data."""


  def unexpected_io(*args, **kwargs):
    """Fail if settings validation attempts to provision files."""
    raise AssertionError('Configuration validation must not provision files')


  monkeypatch.setattr(config.Settings, '_download_file', unexpected_io)
  with pytest.raises(ValidationError):
    settings(**overrides)


def test_application_import_does_not_download_connect_or_read_environment_file():
  """Verify importing the application performs no provisioning or database I/O."""
  code = '''
from pathlib import Path
import builtins
import io
import httpx
from sqlalchemy.engine import Engine

def fail(*args, **kwargs):
  raise AssertionError("Import attempted provisioning or a database connection")

def guard(original):
  def open_file(file, *args, **kwargs):
    if not isinstance(file, int) and (Path(file).name == '.env' or Path(file).name.startswith('.env.')):
      raise AssertionError("Import attempted to read an environment file")
    return original(file, *args, **kwargs)
  return open_file

builtins.open = guard(builtins.open)
io.open = guard(io.open)
Path.mkdir = fail
httpx.Client = fail
Engine.connect = fail
import app.main
from app.api.lib import osm_engine
assert app.main.loader.snapshot().revision == -1
assert osm_engine._road_graphs == {}
'''
  result = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[1], env=os.environ.copy(), capture_output=True, text=True, timeout=30)
  assert result.returncode == 0, result.stderr


def mock_download_client(monkeypatch, chunks):
  """Replace HTTP downloads with recorded requests and controlled byte chunks."""
  calls = []


  class Client:
    def __init__(self, **kwargs):
      """Accept HTTP client options without opening a connection."""
      pass

    def __enter__(self):
      """Return the fake client for its context manager."""
      return self

    def __exit__(self, *args):
      """Allow client context errors to propagate."""
      return False

    @contextmanager
    def stream(self, method, url, **kwargs):
      """Record a request and yield a controlled streaming response."""
      calls.append((method, url))


      class Response:
        def raise_for_status(self):
          """Treat the fake response as a successful HTTP status."""
          pass

        def iter_bytes(self):
          """Yield byte chunks from the configured download producer."""
          yield from chunks()


      yield Response()


  monkeypatch.setattr(config.httpx, 'Client', Client)
  return calls


def download_settings(tmp_path):
  """Build download settings with synthetic credentials and a temporary path."""
  return settings(SUPABASE_URL='https://storage.invalid', SUPABASE_SERVICE_ROLE_KEY='synthetic-test-key', BUCKET_STR='test-data', OSM_DATA_PATH=str(tmp_path / 'map.pbf'))


def test_failed_download_removes_partial_file_and_can_be_retried(tmp_path, monkeypatch):
  """Verify interrupted downloads leave no partial file and allow a retry."""
  destination = tmp_path / 'map.pbf'
  value = download_settings(tmp_path)


  def interrupted():
    """Yield incomplete data before simulating an interrupted download."""
    yield b'partial'
    raise RuntimeError('Interrupted download')


  mock_download_client(monkeypatch, interrupted)
  with pytest.raises(RuntimeError, match='Interrupted'):
    value.ensure_data_files()
  assert not destination.exists()
  assert sorted(path.name for path in tmp_path.iterdir()) == ['map.pbf.lock']
  mock_download_client(monkeypatch, lambda: iter([b'complete', b' map']))
  value.ensure_data_files()
  assert destination.read_bytes() == b'complete map'


def test_empty_download_is_rejected_without_publishing(tmp_path, monkeypatch):
  """Verify empty downloads are rejected without publishing a data file."""
  value = download_settings(tmp_path)
  mock_download_client(monkeypatch, lambda: iter([]))
  with pytest.raises(ValueError, match='empty'):
    value.ensure_data_files()
  assert not Path(value.OSM_DATA_PATH).exists()
  assert sorted(path.name for path in tmp_path.iterdir()) == ['map.pbf.lock']


def test_concurrent_downloads_publish_once_and_preserve_complete_files(tmp_path, monkeypatch):
  """Verify concurrent download requests publish one complete shared file."""
  value = download_settings(tmp_path)
  destination = Path(value.OSM_DATA_PATH)
  barrier = Barrier(2)
  started, finish = Event(), Event()


  def chunks():
    """Delay complete download bytes until concurrent requests are waiting."""
    started.set()
    assert finish.wait(timeout=5)
    yield b'complete map'


  calls = mock_download_client(monkeypatch, chunks)


  def download():
    """Synchronize a worker before requesting the shared data file."""
    barrier.wait(timeout=5)
    value.ensure_data_files()


  with ThreadPoolExecutor(max_workers=2) as pool:
    futures = [pool.submit(download) for _ in range(2)]
    try:
      assert started.wait(timeout=5)
      assert not destination.exists()
    finally:
      finish.set()
    for future in futures:
      future.result(timeout=5)
  assert destination.read_bytes() == b'complete map'
  assert len(calls) == 1
  value.ensure_data_files()
  assert len(calls) == 1
