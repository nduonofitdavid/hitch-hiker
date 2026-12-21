"""Test contributor ownership, submission review, moderation, and preserved provenance."""

import uuid
import pytest
from fastapi import FastAPI
from conftest import ApiClient
from sqlmodel import select

from app.api.deps import get_db, get_current_user
from app.api.router import contribute, moderation, admin as admin_router
from app.core.rlimiter import limiter
from app.models import User, Country, City, Contributor, ContributorRecord, ContributionStatus, Place, Stops, Route, TransportMode, FlagStatus, GraphRevision
from app.schemas.catalogue import PendingPlaceOut


@pytest.fixture
def catalogue(session, monkeypatch):
  """Create accounts, geography, and authenticated clients for contribution tests."""
  monkeypatch.setattr(limiter, "enabled", False)
  admin = User(email="admin@example.com", hashed_password="unused", is_superuser=True)
  user = User(email="contributor@example.com", hashed_password="unused")

  session.add(admin)
  session.add(user)

  country = Country(name="Nigeria")
  foreign = Country(name="Ghana")
  
  session.add(country)
  session.add(foreign)
  session.commit()

  city = City(name="Abuja", country=country.id)
  mode = TransportMode(name="Car")
  session.add(city)

  session.add(mode)
  session.commit()
  application = FastAPI()

  application.include_router(contribute.router)
  application.include_router(moderation.router)
  application.include_router(admin_router.router)
  application.dependency_overrides[get_db] = lambda: session


  def client(actor):
    """Create a client authenticated as the selected test actor."""
    application.dependency_overrides[get_current_user] = lambda: actor
    return ApiClient(application)


  return client, admin, user, country, foreign, city, mode


def activate(session, user, admin):
  """Create an enabled contributor profile approved by the test administrator."""
  contributor = Contributor(user_id=user.id, is_enabled=True, approved_by=admin.id)
  session.add(contributor)
  session.commit()
  return contributor


def place_payload(country, city):
  """Build a valid place proposal for the supplied geography."""
  return {"name": "A useful place", "latitude": 9.06, "longitude": 7.49, "description": "A useful and well described place for travellers visiting the city.", "city": str(city.id), "country": str(country.id)}


def latest_record(session):
  """Return the most recently submitted contribution record."""
  return session.exec(select(ContributorRecord).order_by(ContributorRecord.submitted_at.desc())).first()


def test_registration_is_owned_and_requires_admin_activation(session, catalogue):
  """Verify contributor registration enforces ownership and administrative activation."""
  client, admin, user, country, _, city, _ = catalogue
  assert client(user).post(f"/contribute/register/{admin.id}").status_code == 404
  response = client(user).post("/contribute/register")

  assert response.status_code == 200
  assert response.json()["user_id"] == str(user.id)
  assert response.json()["is_enabled"] is False
  assert client(user).post("/contribute/place/add", json=place_payload(country, city)).status_code == 403
  profile_id = response.json()["id"]

  assert client(user).put(f"/admin/contributors/{profile_id}/activation", json={"is_enabled": True}).status_code == 403
  approved = client(admin).put(f"/admin/contributors/{profile_id}/activation", json={"is_enabled": True})

  assert approved.status_code == 200
  assert approved.json()["approved_by"] == str(admin.id)
  assert client(user).post("/contribute/place/add", json=place_payload(country, city)).status_code == 201


def test_long_submission_description_and_review_provenance(session, catalogue):
  """Verify long proposals retain provenance and can be reviewed only once."""
  client, admin, user, country, _, city, _ = catalogue
  activate(session, user, admin)
  payload = place_payload(country, city)
  payload["name"] = "N" * 128
  response = client(user).post("/contribute/place/add", json=payload)
  assert response.status_code == 201, response.text

  target_id = uuid.UUID(response.json()["id"])
  record = latest_record(session)
  assert len(record.description) > 128
  assert record.target_id == target_id
  assert record.proposed_changes["name"] == payload["name"]
  reviewed = client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": True})

  assert reviewed.status_code == 200, reviewed.text
  assert reviewed.json()["contribution_status"] == ContributionStatus.ACCEPTED
  session.expire_all()
  
  assert session.get(Place, target_id).is_active
  assert record.reviewed_by == admin.id
  assert record.reviewed_at is not None
  assert client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": True}).status_code == 409


def test_geo_membership_checked_before_submission(session, catalogue):
  """Verify invalid city-country membership creates no contribution record."""
  client, admin, user, country, foreign, city, _ = catalogue
  activate(session, user, admin)
  payload = place_payload(foreign, city)
  assert client(user).post("/contribute/place/add", json=payload).status_code == 400
  assert session.exec(select(ContributorRecord)).all() == []


def test_pending_place_edit_keeps_public_data_then_applies_atomically(session, catalogue):
  """Verify place edits remain pending until their recorded review applies them."""
  client, admin, user, country, _, city, _ = catalogue
  activate(session, user, admin)
  payload = place_payload(country, city)
  created = client(user).post("/contribute/place/add", json=payload).json()
  first = latest_record(session)
  assert client(admin).post(f"/admin/contributions/{first.id}/review", json={"accept": True}).status_code == 200

  payload["name"] = "A revised name"
  pending_response = client(user).put(f"/contribute/place/update/{created['id']}", json=payload)
  assert pending_response.status_code == 200, pending_response.text

  data = pending_response.json()
  record = session.get(ContributorRecord, uuid.UUID(data["record_id"]))
  assert str(record.pending_place_id) == data["id"]
  assert data["submitted_by"] == str(user.id)
  assert set(data) == {"id", "place_id", "record_id", "submitted_by", "status", "submitted_at", "reviewed_at", "place_type", *payload}
  assert record.proposed_changes == payload | {"place_type": None}
  place = session.get(Place, uuid.UUID(created["id"]))

  assert place.name == "A useful place"
  response = client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": True})

  assert response.status_code == 200, response.text
  session.expire_all()

  assert place.name == "A revised name"
  assert PendingPlaceOut.from_record(record, user.id).status == ContributionStatus.ACCEPTED


def test_stale_place_edit_is_not_applied(session, catalogue):
  """Verify a stale proposal cannot overwrite a newer place edit."""
  client, admin, user, country, _, city, _ = catalogue
  activate(session, user, admin)
  payload = place_payload(country, city)
  place = Place.model_validate(payload, update={"is_active": True, "created_by": user.id})
  session.add(place)
  session.commit()

  payload["name"] = "Proposed name"
  pending = client(user).put(f"/contribute/place/update/{place.id}", json=payload)

  assert pending.status_code == 200, pending.text
  
  place.name = "New administrator name"
  session.add(place)
  session.commit()
  response = client(admin).post(f"/admin/contributions/{pending.json()['record_id']}/review", json={"accept": True})

  assert response.status_code == 409
  session.expire_all()
  assert place.name == "New administrator name"


def test_stop_acceptance_publishes_graph_revision_and_flag_archives_routes(session, catalogue):
  """Verify stop acceptance and archival update routing revisions and connected routes."""
  client, admin, user, country, _, city, mode = catalogue
  activate(session, user, admin)
  payload = {"name": "New stop", "latitude": 9.07, "longitude": 7.5, "country": str(country.id), "city": str(city.id)}
  stop_response = client(user).post("/contribute/stop/add", json=payload)
  
  assert stop_response.status_code == 201, stop_response.text
  record = latest_record(session)
  assert session.get(GraphRevision, 1) is None
  assert client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": True}).status_code == 200
  assert session.get(GraphRevision, 1).version == 1
  
  stop = session.get(Stops, uuid.UUID(stop_response.json()["id"]))
  other = Stops(name="Other stop", latitude=9.1, longitude=7.6, country=country.id, city=city.id)
  session.add(other)
  session.commit()
  route = Route(start=stop.id, end=other.id, price=0, time=5, transport_modes=[mode])
  session.add(route)
  session.commit()
  flag = client(user).post(f"/contribute/stop/flag/{stop.id}", params={"reason": "This stop is permanently closed"})
  
  assert flag.status_code == 201
  response = client(admin).post(f"/admin/flags/stop/{flag.json()['id']}/resolve", json={"accept": True})
  assert response.status_code == 200, response.text
  assert response.json()["status"] == FlagStatus.RESOLVED
  session.expire_all()
  assert not stop.is_active and not route.is_active
  assert session.get(GraphRevision, 1).version == 2


def test_rejected_submission_stays_inactive(session, catalogue):
  """Verify rejected place submissions remain unpublished."""
  client, admin, user, country, _, city, _ = catalogue
  activate(session, user, admin)
  response = client(user).post("/contribute/place/add", json=place_payload(country, city))
  record = latest_record(session)
  rejected = client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": False})
  
  assert rejected.status_code == 200
  assert rejected.json()["contribution_status"] == ContributionStatus.DENIED
  assert not session.get(Place, uuid.UUID(response.json()["id"])).is_active


def test_disabled_contributor_cannot_have_submission_accepted(session, catalogue):
  """Verify disabled contributors' submissions can be rejected but not accepted."""
  client, admin, user, country, _, city, _ = catalogue
  profile = activate(session, user, admin)
  client(user).post("/contribute/place/add", json=place_payload(country, city))
  record = latest_record(session)
  profile.is_enabled = False
  
  session.add(profile)
  session.commit()
  
  assert client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": True}).status_code == 409
  assert client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": False}).status_code == 200


def test_changed_create_proposal_cannot_be_approved(session, catalogue):
  """Verify a modified submission cannot be approved against its original proposal."""
  client, admin, user, country, _, city, _ = catalogue
  activate(session, user, admin)
  response = client(user).post("/contribute/place/add", json=place_payload(country, city))
  record = latest_record(session)
  target = session.get(Place, uuid.UUID(response.json()["id"]))
  target.name = "Changed before review"
  
  session.add(target)
  session.commit()
  
  reviewed = client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": True})
  assert reviewed.status_code == 409
  session.expire_all()
  assert not target.is_active
  assert record.contribution_status == ContributionStatus.PENDING


def test_invalid_canonical_payload_cannot_replace_public_data(session, catalogue):
  """Verify an invalid canonical proposal is rejected without changing its target."""
  client, admin, user, country, _, city, _ = catalogue
  activate(session, user, admin)
  payload = place_payload(country, city)
  target = Place.model_validate(payload, update={"is_active": True, "created_by": user.id})
  
  session.add(target)
  session.commit()
  
  payload["name"] = "Submitted change"
  response = client(user).put(f"/contribute/place/update/{target.id}", json=payload)
  record = session.get(ContributorRecord, uuid.UUID(response.json()["record_id"]))
  record.proposed_changes = None
  
  session.add(record)
  session.commit()
  reviewed = client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": True})
  
  assert reviewed.status_code == 409
  session.expire_all()
  assert target.name == "A useful place"


def test_zero_fare_route_proposal_returns_modes_and_can_be_reviewed(session, catalogue):
  """Verify a zero-fare route retains modes and becomes active after review."""
  client, admin, user, country, _, city, mode = catalogue
  activate(session, user, admin)
  stops = [Stops(name=name, latitude=latitude, longitude=7.5, country=country.id, city=city.id) for name, latitude in [("First", 9.01), ("Second", 9.02)]]
  
  session.add_all(stops)
  session.commit()
  
  response = client(user).post("/contribute/route/add", json={"start": str(stops[0].id), "end": str(stops[1].id), "price": 0, "time": 2, "transport_mode": [str(mode.id)]})
  assert response.status_code == 201, response.text
  assert response.json()["transport_modes"] == [{"id": str(mode.id), "name": "Car"}]
  
  record = latest_record(session)
  reviewed = client(admin).post(f"/admin/contributions/{record.id}/review", json={"accept": True})
  
  assert reviewed.status_code == 200, reviewed.text
  session.expire_all()
  assert session.get(Route, uuid.UUID(response.json()["id"])).is_active
  assert session.get(GraphRevision, 1).version == 1


def test_deletion_request_checks_ownership_and_preserves_history(session, catalogue):
  """Verify archival requests enforce ownership and preserve stored records."""
  client, admin, user, country, _, city, _ = catalogue
  activate(session, user, admin)
  target = Place.model_validate(place_payload(country, city), update={"is_active": True, "created_by": user.id})
  other = Place.model_validate({**place_payload(country, city), "name": "Administrator's place", "latitude": 9.08}, update={"is_active": True, "created_by": admin.id})
  
  session.add_all([target, other])
  session.commit()
  
  reason = {"reason": "The location is permanently closed"}
  
  assert client(user).post(f"/contribute/place/{other.id}/request-deletion", params=reason).status_code == 403
  
  requested = client(user).post(f"/contribute/place/{target.id}/request-deletion", params=reason)
  assert requested.status_code == 201
  assert target.is_active
  
  reviewed = client(admin).post(f"/admin/contributions/{requested.json()['id']}/review", json={"accept": True})
  
  assert reviewed.status_code == 200
  session.expire_all()
  assert session.get(Place, target.id) is target
  assert not target.is_active
  assert session.get(Place, other.id).is_active


def test_dismissing_a_flag_keeps_target_active(session, catalogue):
  """Verify dismissing a flag preserves its target and prevents repeat resolution."""
  client, admin, user, country, _, city, _ = catalogue
  target = Place.model_validate(place_payload(country, city), update={"is_active": True, "created_by": admin.id})
  
  session.add(target)
  session.commit()
  
  flag = client(user).post(f"/contribute/place/flag/{target.id}", params={"reason": "Description needs administrator attention"})
  resolved = client(admin).post(f"/admin/flags/place/{flag.json()['id']}/resolve", json={"accept": False})
  
  assert resolved.status_code == 200
  assert resolved.json()["status"] == FlagStatus.RESOLVED
  session.expire_all()
  assert target.is_active
  assert client(admin).post(f"/admin/flags/place/{flag.json()['id']}/resolve", json={"accept": False}).status_code == 409


def test_pending_edit_geography_blocks_city_moves_after_review(session, catalogue):
  """Preserve city-country consistency for canonical proposals and their review history."""
  client, admin, user, country, foreign, city, _ = catalogue
  activate(session, user, admin)
  destination = City(name="Destination", country=country.id)
  target = Place.model_validate(place_payload(country, city), update={"is_active": True, "created_by": user.id})
  
  session.add_all([destination, target])
  session.commit()
  
  proposed = place_payload(country, destination)
  pending = client(user).put(f"/contribute/place/update/{target.id}", json=proposed)
  assert pending.status_code == 200, pending.text
  move = {"name": destination.name, "country": str(foreign.id)}
  
  assert client(admin).put(f"/admin/city/update/{destination.id}", json=move).status_code == 409
  reviewed = client(admin).post(f"/admin/contributions/{pending.json()['record_id']}/review", json={"accept": False})
  
  assert reviewed.status_code == 200
  assert client(admin).put(f"/admin/city/update/{destination.id}", json=move).status_code == 409
  session.expire_all()
  assert destination.country == country.id
