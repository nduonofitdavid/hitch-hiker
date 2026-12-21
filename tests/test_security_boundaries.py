"""Verify account, response, ownership and moderation security through HTTP."""

from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import event
from sqlmodel import select
from conftest import ApiClient

from app import crud, main
from app.api import deps
from app.api.lib.sage_engine import reset_routing
from app.core import security
from app.core.config import settings
from app.core.rlimiter import limiter
from app.models import User, TripStore, Country, City, Stops, Place, Contributor, ContributorRecord, Route, TransportMode
from app.schemas import UserCreate, ContributorAction, ContributionStatus, UserUpdate


@pytest.fixture
def accounts(session, monkeypatch):
  monkeypatch.setattr(limiter, "enabled", False)
  reset_routing()
  users = [crud.create_user(session=session, user_create=UserCreate(
    email=email, password="initial-password", is_superuser=admin,
  )) for email, admin in (("admin@example.com", True), ("one@example.com", False), ("two@example.com", False))]
  main.app.dependency_overrides[deps.get_db] = lambda: session


  def headers(user):
    token = security.create_access_token(user.id, timedelta(minutes=5), token_version=user.token_version)
    return {"Authorization": f"Bearer {token}"}


  yield ApiClient(main.app), users, headers
  main.app.dependency_overrides.clear()
  reset_routing()


def test_login_and_profile_have_explicit_public_responses(accounts, session):
  client, (_, user, _), headers = accounts
  response = client.post("/api/v1/auth/login/access-token", data={"username": user.email, "password": "initial-password"})
  
  assert response.status_code == 200
  response = client.post("/api/v1/user/profile/add-fullname", params={"name": "  Traveller  "}, headers=headers(user))
  
  assert response.status_code == 200, response.text
  assert response.json()["full_name"] == "Traveller"
  assert set(response.json()) == {"id", "email", "full_name", "is_active", "is_superuser", "created_at"}
  assert response.headers["cache-control"] == "no-store"
  assert response.headers["x-content-type-options"] == "nosniff"
  assert response.headers["referrer-policy"] == "no-referrer"
  assert client.post("/api/v1/user/profile/add-fullname", params={"name": "Other"}, headers=headers(user)).status_code == 409


@pytest.mark.parametrize("name", ["   ", "x" * 256])
def test_invalid_profile_names_do_not_write(accounts, session, name):
  client, (_, user, _), headers = accounts
  response = client.post("/api/v1/user/profile/add-fullname", params={"name": name}, headers=headers(user))
  
  assert response.status_code == 422
  session.refresh(user)
  assert user.full_name is None


def test_signup_rejects_privilege_injection_and_does_not_echo_secrets(accounts, session):
  client, _, _ = accounts
  secret = "s3crT"
  response = client.post("/api/v1/auth/sign-up", json={"email": "new@example.com", "password": secret, "is_superuser": True})

  assert response.status_code == 422
  assert secret not in response.text and '"input"' not in response.text
  assert crud.get_user_by_email(session=session, email="new@example.com") is None


def saved_trip(session, user):
  saved = TripStore(user_id=user.id, distance=100, price=10, time=2, start_latitude=9, start_longitude=7, stop_latitude=9.1, stop_longitude=7.1, itinerary=[{"route_position": 1, "route_geometry": [[9, 7], [9.1, 7.1]]}])
  session.add(saved)
  session.commit()
  return saved


def test_history_projection_and_detail_enforce_ownership(accounts, session):
  client, (admin, owner, other), headers = accounts
  saved = saved_trip(session, owner)
  statements = []


  def record(connection, cursor, statement, *args):
    if "FROM tripstore" in statement:
      statements.append(statement)


  engine = session.get_bind()
  event.listen(engine, "before_cursor_execute", record)
  try:
    response = client.get("/api/v1/user/trips/summary", headers=headers(owner))
  finally:
    event.remove(engine, "before_cursor_execute", record)
    
  assert response.status_code == 200, response.text
  assert "itinerary" not in response.json()[0] and "user_id" not in response.json()[0]
  assert statements and all("itinerary" not in statement for statement in statements)
  assert client.get("/api/v1/user/trips/summary", headers=headers(other)).json() == []
  
  path = f"/api/v1/user/trips/{saved.id}"

  assert client.get(path, headers=headers(owner)).json()["itinerary"]
  assert client.get(path, headers=headers(other)).status_code == 404
  assert client.post(f"/api/v1/trip/complete/{saved.id}", headers=headers(other)).status_code == 404
  assert client.get(f"/api/v1/admin/trips/{saved.id}", headers=headers(other)).status_code == 403
  assert client.get(f"/api/v1/admin/trips/{saved.id}", headers=headers(admin)).status_code == 200
  assert "itinerary" not in client.get("/api/v1/admin/trips", headers=headers(admin)).json()[0]


@pytest.mark.parametrize("path", [
  "/admin/routes", "/admin/trips", "/admin/records", "/admin/contributions",
  "/admin/contributors", "/admin/flags/stop", "/admin/walking-segments",
])
def test_admin_reads_reject_regular_and_anonymous_accounts(accounts, path):
  client, (_, user, _), headers = accounts
  assert client.get("/api/v1" + path).status_code == 401
  assert client.get("/api/v1" + path, headers=headers(user)).status_code == 403


def test_recovery_preview_never_returns_a_usable_reset_token(accounts):
  client, (admin, user, _), headers = accounts
  path = f"/api/v1/auth/password-recovery-html-content/{user.email}"
  
  assert client.post(path, headers=headers(user)).status_code == 403
  response = client.post(path, headers=headers(admin))
  
  assert response.status_code == 200
  assert "preview-only" in response.text
  assert "eyJ" not in response.text
  assert "subject" not in response.headers
  assert response.headers["cache-control"] == "no-store"


def test_access_changes_revoke_previous_tokens(accounts, session):
  client, (_, user, _), headers = accounts
  old = headers(user)
  crud.update_user(session=session, db_user=user, user_in=UserUpdate(email="new-address@example.com"))
  assert client.get("/api/v1/user/stats", headers=old).status_code == 401
  assert client.get("/api/v1/user/stats", headers=headers(user)).status_code == 200


def geography(session):
  country = Country(name="Nigeria")
  session.add(country)
  session.flush()
  
  city = City(name="Abuja", country=country.id)
  session.add(city)
  session.flush()
  return country, city


def test_lookup_schemas_omit_internal_ownership(accounts, session):
  client, (_, owner, _), headers = accounts
  country, city = geography(session)
  
  session.add(Stops(name="Stop", latitude=9, longitude=7, city=city.id, country=country.id, contributed_by=owner.id))
  session.add(Place(name="Place", latitude=9, longitude=7, city=city.id, country=country.id, description="A place description with enough information for a traveller.", is_active=True, created_by=owner.id))
  session.commit()
  
  stops = client.get("/api/v1/ye/stops", headers=headers(owner)).json()
  places = client.get("/api/v1/places/", headers=headers(owner)).json()
  assert len(stops) == len(places) == 1
  assert "contributed_by" not in stops[0] and "created_by" not in places[0]


def test_unreviewed_creations_cannot_be_edited_or_published(accounts, session):
  client, (admin, owner, _), headers = accounts
  country, city = geography(session)
  contributor = Contributor(user_id=owner.id, is_enabled=True)
  start = Stops(name="Start", latitude=9, longitude=7, city=city.id, country=country.id)
  end = Stops(name="End", latitude=9.1, longitude=7.1, city=city.id, country=country.id)
  target = Stops(name="Draft", latitude=9.2, longitude=7.2, city=city.id, country=country.id, is_active=False, contributed_by=owner.id)
  mode = TransportMode(name="Bus")
  
  session.add_all([contributor, start, end, target, mode])
  session.flush()
  
  route = Route(start=start.id, end=end.id, time=5, price=100, is_active=False, contributed_by=owner.id, transport_modes=[mode])
  place = Place(name="Draft place", latitude=9.3, longitude=7.3, city=city.id, country=country.id, description="A place description with enough information for a traveller.", is_active=False, created_by=owner.id)
  session.add_all([route, place])
  session.flush()
  
  for kind, obj in (("stop", target), ("route", route), ("place", place)):
    session.add(ContributorRecord(contributor_id=contributor.id, action_type=ContributorAction.CREATE, contribution_status=ContributionStatus.PENDING, description="Pending review", target_type=kind, target_id=obj.id))
  
  session.commit()
  auth = headers(admin)
  for path in (f"/admin/stops/active/{target.id}?is_active=true",
    f"/admin/routes/active/{route.id}?is_active=true", f"/admin/places/toggle-active/{place.id}"):
    assert client.put("/api/v1" + path, headers=auth).status_code == 409
  
  payload = {"name": "Changed", "latitude": 9.2, "longitude": 7.2, "city": str(city.id), "country": str(country.id)}
  assert client.put(f"/api/v1/admin/stops/update/{target.id}", headers=auth, json=payload).status_code == 409
  session.expire_all()
  assert not session.get(Stops, target.id).is_active
  assert all(record.contribution_status == ContributionStatus.PENDING for record in session.exec(select(ContributorRecord)))


def test_flagging_does_not_disclose_unpublished_submissions(accounts, session):
  client, (_, owner, other), headers = accounts
  country, city = geography(session)
  draft = Stops(name="Private draft", latitude=9, longitude=7, city=city.id, country=country.id, is_active=False, contributed_by=owner.id)
  
  session.add(draft)
  session.commit()
  response = client.post(f"/api/v1/contribute/stop/flag/{draft.id}", params={"reason": "This record needs to be reviewed"}, headers=headers(other))
  assert response.status_code == 404
