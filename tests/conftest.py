"""Use only synthetic settings and in-memory databases during tests."""
import os

os.environ.update({
  "HHIKER_ENV_FILE": "",
  "PROJECT_NAME": "Hitch Hiker tests",
  "SECRET_KEY": "test-only-secret-key-never-for-production-00000000",
  "DATABASE_URL": "postgresql+psycopg://test:test@127.0.0.1:1/test",
  "FIRST_SUPERUSER": "admin@example.com",
  "FIRST_SUPERUSER_PASSWORD": "test-password-only",
  "OPTIMISTIC_SPEED": "40",
  "STANDARD_PRICE": "100",
  "BASE_PRICE": "200",
  "ROUTABLE": '["primary", "residential"]',
  "ROAD_PENALTY": '{"primary": 1.0, "residential": 1.2}',
  "RATE_LIMIT_STORAGE_URI": "memory://",
  "ROUTING_STARTUP_ENABLED": "false",
  "SMTP_HOST": "",
  "SMTP_SSL": "false",
  "SMTP_TLS": "true",
  "EMAILS_FROM_EMAIL": "",
})

import pytest
import asyncio
from contextlib import suppress
import httpx
from sqlalchemy.pool import StaticPool
from sqlalchemy import event
from sqlmodel import SQLModel, Session, create_engine
import app.models  # Register all tables before create_all.


class ApiClient:
  """Exercise the ASGI app without opening sockets or a background portal."""

  def __init__(self, app):
    """Bind the test client to an ASGI application."""
    self.app = app

  def __enter__(self):
    """Return this client for use in a context manager."""
    return self

  def __exit__(self, *args):
    """Leave the client context without suppressing exceptions."""
    return False

  def request(self, method, url, **kwargs):
    """Send an in-process ASGI request with a bounded timeout and loop wakeups."""


    async def run():
      """Send one asynchronous request and cancel its wakeup timer afterward."""


      # A timer also wakes event loops in environments that suppress thread
      # notifications from FastAPI's synchronous endpoint worker pool.
      async def pulse():
        """Periodically wake event loops with suppressed thread notifications."""
        while True:
          await asyncio.sleep(0.01)


      timer = asyncio.create_task(pulse())
      try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as client:
          return await asyncio.wait_for(client.request(method, url, **kwargs), timeout=30)
      finally:
        timer.cancel()
        with suppress(asyncio.CancelledError):
          await timer


    return asyncio.run(run())

  def get(self, url, **kwargs):
    """Send a GET request to the test application."""
    return self.request("GET", url, **kwargs)

  def post(self, url, **kwargs):
    """Send a POST request to the test application."""
    return self.request("POST", url, **kwargs)

  def put(self, url, **kwargs):
    """Send a PUT request to the test application."""
    return self.request("PUT", url, **kwargs)

  def patch(self, url, **kwargs):
    """Send a PATCH request to the test application."""
    return self.request("PATCH", url, **kwargs)

  def delete(self, url, **kwargs):
    """Send a DELETE request to the test application."""
    return self.request("DELETE", url, **kwargs)


@pytest.fixture
def session():
  """Yield a fresh in-memory database session with foreign keys enabled."""
  engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)


  @event.listens_for(engine, "connect")
  def enable_foreign_keys(connection, _):
    """Enable SQLite foreign-key enforcement on each new connection."""
    connection.execute("PRAGMA foreign_keys=ON")


  SQLModel.metadata.create_all(engine)
  with Session(engine) as session:
    yield session
  engine.dispose()
