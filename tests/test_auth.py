"""Test account authentication, token revocation, password recovery, and email delivery."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from fastapi import HTTPException
from jwt.exceptions import InvalidTokenError
from sqlmodel import Session, create_engine

from app import crud, utils
from app.api import deps
from app.api.router import auth
from app.core import security
from app.core.config import settings
from app.models import User
from app.schemas.accounts import NewPassword, UserCreate, UserRegister, UserUpdate

@pytest.fixture
def auth_session():
  """Provide an isolated account database for authentication tests."""
  engine = create_engine("sqlite://")
  User.__table__.create(engine)
  with Session(engine) as session:
    yield session
  engine.dispose()


def create_account(session, email="traveller@example.com"):
  """Create a regular account with a known test password."""
  return crud.create_user(session=session, user_create=UserCreate(email=email, password="initial-password"))


def test_email_normalization_and_duplicate_constraint(auth_session):
  """Verify normalized email lookup and rejection of duplicate accounts."""
  user = create_account(auth_session, "Traveller@EXAMPLE.COM")
  assert user.email == "traveller@example.com"
  assert crud.authenticate(session=auth_session, email=" TRAVELLER@EXAMPLE.COM ", password="initial-password").id == user.id
  with pytest.raises(HTTPException) as duplicate:
    create_account(auth_session, "TRAVELLER@example.com")
  assert duplicate.value.status_code == 409
  assert crud.get_user_by_email(session=auth_session, email=user.email).id == user.id


@pytest.mark.parametrize("change", [
  {"sub": "not-a-uuid"},
  {"purpose": "password_reset"},
  {"ver": True},
  {"ver": -1},
  {"exp": {}},
  {"exp": datetime.now(UTC) - timedelta(seconds=1)},
])
def test_access_token_rejects_invalid_claims(change):
  """Verify malformed, expired, or wrongly scoped access claims are rejected."""
  payload = {"sub": str(uuid4()), "purpose": "access", "ver": 0, "iat": datetime.now(UTC), "exp": datetime.now(UTC) + timedelta(minutes=1)}
  payload.update(change)
  token = jwt.encode(payload, settings.SECRET_KEY, algorithm=security.ALGORITHM)
  with pytest.raises(InvalidTokenError):
    security.decode_token(token, purpose="access")


@pytest.mark.parametrize("missing", ["sub", "exp", "iat", "purpose", "ver"])
def test_access_token_requires_claims(missing):
  """Verify access tokens must contain every required claim."""
  payload = {"sub": str(uuid4()), "purpose": "access", "ver": 0, "iat": datetime.now(UTC), "exp": datetime.now(UTC) + timedelta(minutes=1)}
  del payload[missing]
  token = jwt.encode(payload, settings.SECRET_KEY, algorithm=security.ALGORITHM)
  with pytest.raises(InvalidTokenError):
    security.decode_token(token, purpose="access")


def test_reset_is_single_use_and_revokes_existing_access(auth_session):
  """Verify a reset cannot be replayed and revokes earlier access tokens."""
  user = create_account(auth_session)
  user_id = user.id
  access = security.create_access_token(user_id, timedelta(minutes=1), token_version=user.token_version)
  reset = utils.generate_password_reset_token(user_id, user.token_version)
  assert deps.get_current_user(auth_session, access).id == user_id
  with pytest.raises(HTTPException) as wrong_purpose:
    deps.get_current_user(auth_session, reset)
  assert wrong_purpose.value.status_code == 401
  assert utils.verify_password_reset_token(access) is None
  auth.reset_password.__wrapped__(None, auth_session, NewPassword(token=reset, new_password="replacement-password"))
  with pytest.raises(HTTPException) as replay:
    auth.reset_password.__wrapped__(None, auth_session, NewPassword(token=reset, new_password="attacker-password"))
  assert replay.value.status_code == 400
  with pytest.raises(HTTPException) as revoked:
    deps.get_current_user(auth_session, access)
  assert revoked.value.status_code == 401
  updated = auth_session.get(User, user_id)
  assert updated.token_version == 1
  assert crud.authenticate(session=auth_session, email=user.email, password="replacement-password").id == user_id
  fresh_access = security.create_access_token(user_id, timedelta(minutes=1), token_version=updated.token_version)
  assert deps.get_current_user(auth_session, fresh_access).id == user_id


def test_inactive_account_cannot_reset_password(auth_session):
  """Verify inactive accounts cannot consume password reset tokens."""
  user = create_account(auth_session)
  reset = utils.generate_password_reset_token(user.id, user.token_version)
  user.is_active = False
  auth_session.add(user)
  auth_session.commit()
  with pytest.raises(HTTPException) as rejected:
    auth.reset_password.__wrapped__(None, auth_session, NewPassword(token=reset, new_password="replacement-password"))
  assert rejected.value.status_code == 400
  assert auth_session.get(User, user.id).token_version == 0


def test_password_update_revokes_access_without_hashing_null(auth_session):
  """Verify only a supplied password change revokes existing access tokens."""
  user = create_account(auth_session)
  access = security.create_access_token(user.id, timedelta(minutes=1))
  crud.update_user(session=auth_session, db_user=user, user_in=UserUpdate(password=None, full_name="Traveller"))
  assert deps.get_current_user(auth_session, access).full_name == "Traveller"
  crud.update_user(session=auth_session, db_user=user, user_in=UserUpdate(password="replacement-password"))
  assert user.token_version == 1
  with pytest.raises(HTTPException) as revoked:
    deps.get_current_user(auth_session, access)
  assert revoked.value.status_code == 401


def test_signup_succeeds_when_email_delivery_fails(auth_session, monkeypatch):
  """Verify SMTP failures do not roll back a completed regular signup."""
  monkeypatch.setattr(settings, "SMTP_HOST", "smtp.invalid")
  monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "sender@example.com")


  def fail_delivery(**kwargs):
    """Simulate an unavailable SMTP connection."""
    raise OSError("SMTP unavailable")


  monkeypatch.setattr(utils, "send_email", fail_delivery)
  user = auth.create_user.__wrapped__(None, auth_session, UserRegister(email="traveller@example.com", password="initial-password"))
  assert crud.get_user_by_email(session=auth_session, email=user.email).id == user.id
  assert user.is_superuser is False


def test_recovery_is_generic_with_disabled_or_failed_email(auth_session, monkeypatch):
  """Verify recovery responses hide account existence and delivery failures."""
  user = create_account(auth_session)
  monkeypatch.setattr(settings, "SMTP_HOST", None)
  existing = auth.recover_password.__wrapped__(None, auth_session, user.email)
  missing = auth.recover_password.__wrapped__(None, auth_session, "missing@example.com")
  assert existing == missing
  monkeypatch.setattr(settings, "SMTP_HOST", "smtp.invalid")
  monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "sender@example.com")


  def fail_delivery(**kwargs):
    """Simulate an unavailable SMTP connection."""
    raise OSError("SMTP unavailable")


  monkeypatch.setattr(utils, "send_email", fail_delivery)
  assert auth.recover_password.__wrapped__(None, auth_session, user.email) == missing


def test_email_templates_escape_values_and_omit_password():
  """Verify welcome emails escape user input and omit password content."""
  email = utils.generate_new_account_email("traveller@example.com", '<img src=x onerror="alert(1)">')
  assert "<img" not in email.html_content
  assert "&lt;img" in email.html_content
  assert "initial-password" not in email.html_content
  assert ">Password</span>" not in email.html_content


def test_email_delivery_retries_transient_connection_failure(monkeypatch):
  """Verify a transient SMTP connection failure receives one retry."""
  monkeypatch.setattr(settings, "SMTP_HOST", "smtp.invalid")
  monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "sender@example.com")
  attempts = []


  def deliver(**kwargs):
    """Fail the first delivery attempt and accept the second."""
    attempts.append(kwargs)
    if len(attempts) == 1:
      raise ConnectionError("Transient outage")


  monkeypatch.setattr(utils, "send_email", deliver)
  assert utils.send_email_safely(email_to="traveller@example.com")
  assert len(attempts) == 2


def test_disabled_notifications_skip_preparation(monkeypatch):
  """Verify disabled SMTP skips template preparation and token generation."""
  monkeypatch.setattr(settings, "SMTP_HOST", None)


  def prepare():
    """Fail if disabled delivery unnecessarily prepares a notification."""
    pytest.fail("Disabled notification was prepared")


  assert utils.notify_by_email(email_to="traveller@example.com", prepare=prepare) is False


def test_signup_and_recovery_survive_template_failure(auth_session, monkeypatch):
  """Verify template errors preserve signup commits and generic recovery replies."""
  monkeypatch.setattr(settings, "SMTP_HOST", "smtp.invalid")
  monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "sender@example.com")


  def fail_preparation(**kwargs):
    """Simulate an email template that cannot be rendered."""
    raise ValueError("Invalid template")


  def unexpected_delivery(**kwargs):
    """Reject delivery attempts after notification preparation fails."""
    pytest.fail("Invalid notification was delivered")


  monkeypatch.setattr(auth, "generate_new_account_email", fail_preparation)
  monkeypatch.setattr(auth, "generate_reset_password_email", fail_preparation)
  monkeypatch.setattr(utils, "send_email", unexpected_delivery)
  user = auth.create_user.__wrapped__(None, auth_session, UserRegister(email="traveller@example.com", password="initial-password"))
  assert crud.get_user_by_email(session=auth_session, email=user.email).id == user.id
  assert auth.recover_password.__wrapped__(None, auth_session, user.email) == auth.recover_password.__wrapped__(None, auth_session, "missing@example.com")


def test_cached_email_templates_keep_contexts_independent():
  """Verify cached templates reuse compilation while escaping each message's context."""
  template = utils._email_environment.get_template("new_account.html")
  first = utils.generate_new_account_email("first@example.com", "<First>")
  second = utils.generate_new_account_email("second@example.com", "Second")
  assert utils._email_environment.get_template("new_account.html") is template
  assert "&lt;First&gt;" in first.html_content
  assert "&lt;First&gt;" not in second.html_content
  assert "Second" in second.html_content
