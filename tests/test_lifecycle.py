"""Test application startup, readiness checks, failure handling, and shutdown cleanup."""

import asyncio
from types import SimpleNamespace

import pytest
from conftest import ApiClient

from app import main


def stub_startup(monkeypatch, *, enabled=True, failure=None):
  """Replace startup dependencies with recorded actions and optional failures."""
  events = []
  monkeypatch.setattr(main.settings, 'ROUTING_STARTUP_ENABLED', enabled)
  monkeypatch.setattr(main.app.state, 'routing_ready', False, raising=False)


  def record(stage):
    """Record a lifecycle stage and raise its configured simulated failure."""
    events.append(stage)
    if failure == stage:
      raise RuntimeError(f'{stage} failed')


  async def run_sync(function, *args, **kwargs):
    """Execute a synchronous lifecycle action directly within the test."""
    return function(*args, **kwargs)


  monkeypatch.setattr(main, 'run_in_threadpool', run_sync)
  monkeypatch.setattr(type(main.settings), 'ensure_data_files', lambda self: record('download'))
  monkeypatch.setattr(main, 'initialize_routing', lambda: record('initialize'))
  monkeypatch.setattr(main, 'reset_routing', lambda: record('reset'))
  monkeypatch.setattr(main, 'engine', SimpleNamespace(dispose=lambda: record('dispose')))
  monkeypatch.setattr(main, 'loader', SimpleNamespace(snapshot=lambda: SimpleNamespace(stops={})))
  return events


def test_lifespan_initializes_before_ready_and_cleans_up(monkeypatch):
  """Verify routing becomes ready after initialization and resets on shutdown."""
  events = stub_startup(monkeypatch)


  async def scenario():
    """Exercise successful startup, request serving, and shutdown readiness."""
    async with main.app.router.lifespan_context(main.app):
      assert main.app.state.routing_ready
      assert events == ['download', 'initialize']
      events.append('serving')
    assert not main.app.state.routing_ready


  asyncio.run(scenario())
  assert events == ['download', 'initialize', 'serving', 'reset', 'dispose']


@pytest.mark.parametrize('stage', ['download', 'initialize'])
def test_startup_failure_cleans_up_and_does_not_report_ready(monkeypatch, stage):
  """Verify failed initialization cleans up without reporting readiness."""
  events = stub_startup(monkeypatch, failure=stage)


  async def scenario():
    """Exercise startup failure without allowing the application to serve."""
    with pytest.raises(RuntimeError, match=f'{stage} failed'):
      async with main.app.router.lifespan_context(main.app):
        pytest.fail('A failed startup must not begin serving')
    assert not main.app.state.routing_ready


  asyncio.run(scenario())
  assert events[-2:] == ['reset', 'dispose']


def test_disabled_routing_does_not_provision_or_report_ready(monkeypatch):
  """Verify disabled routing skips initialization and remains unavailable."""
  events = stub_startup(monkeypatch, enabled=False)


  async def scenario():
    """Exercise a lifespan with routing initialization disabled."""
    async with main.app.router.lifespan_context(main.app):
      assert not main.app.state.routing_ready
      assert not events


  asyncio.run(scenario())
  assert events == ['reset', 'dispose']


def test_shutdown_cleanup_runs_when_application_body_fails(monkeypatch):
  """Verify a serving error still clears readiness and releases resources."""
  events = stub_startup(monkeypatch)


  async def scenario():
    """Raise an application error after successful lifecycle initialization."""
    with pytest.raises(RuntimeError, match='Application failure'):
      async with main.app.router.lifespan_context(main.app):
        raise RuntimeError('Application failure')
    assert not main.app.state.routing_ready


  asyncio.run(scenario())
  assert events[-2:] == ['reset', 'dispose']


def test_liveness_and_not_ready_do_not_access_database(monkeypatch):
  """Verify liveness and uninitialized readiness avoid database connections."""
  monkeypatch.setattr(main.app.state, 'routing_ready', False, raising=False)


  def unexpected_database(*args, **kwargs):
    """Fail if a probe unexpectedly opens a database session."""
    pytest.fail('Liveness and an uninitialized readiness probe must not connect')


  monkeypatch.setattr(main, 'Session', unexpected_database)
  client = ApiClient(main.app)
  assert client.get('/health/live').json() == {'status': 'ok'}
  response = client.get('/health/ready')
  assert response.status_code == 503
  assert response.json() == {'status': 'unavailable'}


@pytest.mark.parametrize('failure', [None, 'database', 'revision'])
def test_readiness_checks_database_and_current_graph_without_exposing_errors(monkeypatch, caplog, failure):
  """Verify readiness checks dependencies without exposing failure details."""
  calls = []
  monkeypatch.setattr(main.app.state, 'routing_ready', True, raising=False)


  class Session:
    def __init__(self, engine):
      """Accept an engine without creating a database connection."""
      pass

    def __enter__(self):
      """Return the fake session for its context manager."""
      return self

    def __exit__(self, *args):
      """Allow session context errors to propagate."""
      return False

    def execute(self, statement):
      """Record the readiness query and simulate a database failure if requested."""
      calls.append(str(statement))
      if failure == 'database':
        raise RuntimeError('Sensitive connection details')


  def ensure_current(session):
    """Record graph synchronization and simulate a revision failure if requested."""
    calls.append('revision')
    if failure == 'revision':
      raise RuntimeError('Sensitive graph details')


  monkeypatch.setattr(main, 'Session', Session)
  monkeypatch.setattr(main, 'loader', SimpleNamespace(ensure_current=ensure_current))
  response = ApiClient(main.app).get('/health/ready')
  assert response.status_code == (503 if failure else 200)
  assert response.json() == {'status': 'unavailable' if failure else 'ok'}
  assert calls == (['SELECT 1'] if failure == 'database' else ['SELECT 1', 'revision'])
  assert 'Sensitive' not in response.text
  assert 'Sensitive' not in caplog.text
