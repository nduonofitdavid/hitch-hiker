"""Test administrator catalogue changes, validation, audit records, and graph revisions."""

from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from conftest import ApiClient
from sqlalchemy import update
from sqlmodel import select

from app.api import deps
from app.api.router import admin
from app.core.rlimiter import limiter
from app.models import AdminAction, City, Country, GraphRevision, Place, Records, Route, Stops, TransportMode, TripStore, User


@pytest.fixture
def catalogue(session):
  """Create administrator, geography, stops, and mode fixtures for catalogue tests."""
  user = User(email="admin@example.com", hashed_password="test-only", is_superuser=True)
  country = Country(name="Nigeria")
  other_country = Country(name="Ghana")
  session.add_all([user, country, other_country])
  session.flush()
  city = City(name="Abuja", country=country.id)
  session.add(city)
  session.flush()
  start = Stops(name="Central", latitude=9.0, longitude=7.0, city=city.id, country=country.id)
  end = Stops(name="Market", latitude=9.01, longitude=7.01, city=city.id, country=country.id)
  inactive = Stops(name="Closed", latitude=9.02, longitude=7.02, city=city.id, country=country.id, is_active=False)
  mode = TransportMode(name="Bus")
  session.add_all([start, end, inactive, mode])
  session.commit()
  return {"user": user, "country": country, "other_country": other_country,
    "city": city, "start": start, "end": end, "inactive": inactive, "mode": mode}


@pytest.fixture
def client(session, catalogue, monkeypatch):
  """Provide an authenticated administrator client with rate limiting disabled."""
  monkeypatch.setattr(limiter, "enabled", False)
  app = FastAPI()
  app.include_router(admin.router)
  app.dependency_overrides[deps.get_db] = lambda: session
  app.dependency_overrides[deps.get_current_superuser] = lambda: catalogue["user"]
  with ApiClient(app) as client:
    yield client


def route_payload(catalogue, **overrides):
  """Build a valid route request with optional field overrides."""
  payload = {"start": str(catalogue["start"].id), "end": str(catalogue["end"].id),
    "time": 5, "price": 0, "transport_mode": [str(catalogue["mode"].id)]}
  payload.update(overrides)
  return payload


def test_route_create_returns_modes_and_publishes_revision(client, session, catalogue):
  """Verify route creation returns its modes and atomically publishes a graph revision."""
  response = client.post("/admin/routes/add", json=route_payload(catalogue))
  assert response.status_code == 201, response.text
  data = response.json()
  assert data["transport_modes"] == [{"id": str(catalogue["mode"].id), "name": "Bus"}]
  assert data["price"] == 0
  assert session.get(GraphRevision, 1).version == 1
  assert client.get("/admin/routes", params={"transport_modes": str(catalogue["mode"].id)}).json()[0]["id"] == data["id"]


def test_route_update_rejects_inactive_or_missing_endpoints(client, session, catalogue):
  """Verify invalid endpoint updates leave the route and graph revision unchanged."""
  created = client.post("/admin/routes/add", json=route_payload(catalogue)).json()
  for end_id in (catalogue["inactive"].id, uuid4()):
    response = client.put(f'/admin/routes/update/{created["id"]}', json=route_payload(catalogue, end=str(end_id)))
    assert response.status_code == 400
  
  stored = session.get(Route, UUID(created["id"]))
  assert stored.end == catalogue["end"].id
  assert session.get(GraphRevision, 1).version == 1


def test_missing_route_returns_not_found_before_endpoint_validation(client, catalogue):
  """Verify a missing route is reported before invalid endpoint validation."""
  response = client.put(f"/admin/routes/update/{uuid4()}", json=route_payload(catalogue, end=str(uuid4())))
  assert response.status_code == 404


def test_route_enable_rejects_an_endpoint_change_during_validation(client, session, catalogue, monkeypatch):
  """Verify route activation rejects an endpoint change during validation."""
  created = client.post("/admin/routes/add", json=route_payload(catalogue)).json()
  route_id = UUID(created["id"])
  assert client.put(f"/admin/routes/active/{route_id}", params={"is_active": False}).status_code == 200
  replacement = catalogue["inactive"]
  replacement.is_active = True
  session.add(replacement)
  session.commit()
  original_validate = admin.validate_route


  def validate_then_change_route(session, payload):
    """Validate the payload, then simulate a concurrent route endpoint change."""
    modes = original_validate(session, payload)
    # Simulate another writer replacing the endpoint after the initial read.
    session.execute(update(Route).where(Route.id == route_id).values(end=replacement.id).execution_options(synchronize_session=False))
    return modes


  monkeypatch.setattr(admin, "validate_route", validate_then_change_route)
  response = client.put(f"/admin/routes/active/{route_id}", params={"is_active": True})
  assert response.status_code == 409
  session.expire_all()
  assert session.get(Route, route_id).is_active is False


@pytest.mark.parametrize("changes", [
  {"transport_mode": []}, {"time": 0}, {"time": 1e308}, {"price": -1}, {"price": 0.001},
])
def test_invalid_route_values_rejected(client, catalogue, changes):
  """Verify invalid durations, fares, and transport mode lists are rejected."""
  assert client.post("/admin/routes/add", json=route_payload(catalogue, **changes)).status_code == 422


def test_stop_geography_must_match_and_conflicts_rollback(client, session, catalogue):
  """Verify stop geography validation and rollback of conflicting catalogue writes."""
  payload = {"name": "New stop", "latitude": 9.1, "longitude": 7.1, "city": str(catalogue["city"].id), "country": str(catalogue["other_country"].id)}
  assert client.post("/admin/stops/add", json=payload).status_code == 400
  payload["country"] = str(catalogue["country"].id)
  assert client.post("/admin/stops/add", json=payload).status_code == 201
  assert client.post("/admin/stops/add", json=payload).status_code == 409
  assert session.get(GraphRevision, 1).version == 1
  assert len(session.exec(select(Records)).all()) == 1
  assert client.get("/admin/routes").status_code == 200


def test_city_country_move_with_references_is_rejected(client, catalogue):
  """Verify cities with linked records cannot move to another country."""
  response = client.put(f'/admin/city/update/{catalogue["city"].id}', json={
    "name": "Abuja", "country": str(catalogue["other_country"].id)})
  assert response.status_code == 409


def test_place_type_is_optional_and_creator_is_preserved(client, session, catalogue):
  """Verify an administrator can create an untyped place with recorded ownership."""
  payload = {"name": "Museum", "latitude": 9.3, "longitude": 7.3,
    "city": str(catalogue["city"].id), "country": str(catalogue["country"].id),
    "description": "A useful place description with enough detail for a visitor.", "is_active": True}
  
  response = client.post("/admin/places/add", json=payload)
  assert response.status_code == 201, response.text
  place = session.get(Place, UUID(response.json()["id"]))
  assert place.place_type is None
  assert place.created_by == catalogue["user"].id


def test_soft_disable_preserves_route_and_blocks_reactivation_with_closed_stop(client, session, catalogue):
  """Verify disabling records preserves history and prevents unsafe route reactivation."""
  created = client.post("/admin/routes/add", json=route_payload(catalogue)).json()
  assert client.put(f'/admin/stops/active/{catalogue["start"].id}', params={"is_active": False}).status_code == 200
  assert client.put(f'/admin/routes/active/{created["id"]}', params={"is_active": False}).status_code == 200
  assert client.put(f'/admin/routes/active/{created["id"]}', params={"is_active": True}).status_code == 400
  session.expire_all()
  assert session.get(Route, UUID(created["id"])).is_active is False
  assert session.get(GraphRevision, 1).version == 3


def test_admin_trip_filters_accept_zero(client, session, catalogue):
  """Verify zero fare and distance values remain effective administrative filters."""
  common = {"user_id": catalogue["user"].id, "start_latitude": 9, "start_longitude": 7,
    "stop_latitude": 9, "stop_longitude": 7, "time": 0}
  zero = TripStore(distance=0, price=0, **common)
  paid = TripStore(distance=100, price=100, **common)
  session.add_all([zero, paid])
  session.commit()
  response = client.get("/admin/trips", params={"price": 0, "distance": 0})
  
  assert response.status_code == 200
  assert [trip["id"] for trip in response.json()] == [str(zero.id)]


def test_lookup_management_uses_exact_names_and_rejects_duplicates(client):
  """Verify lookup management trims names and rejects case-insensitive duplicates."""
  response = client.post("/admin/transport-modes/add", json={"name": " Taxi "})
  assert response.status_code == 201
  assert response.json()["name"] == "Taxi"
  assert client.post("/admin/transport-modes/add", json={"name": "taxi"}).status_code == 409
  assert client.post("/admin/country/add/%25").status_code == 201
  assert client.post("/admin/country/add/%20").status_code == 422
  place_type = {"name": "Museum", "description": "Buildings containing public historical collections."}
  assert client.post("/admin/place-types/add", json=place_type).status_code == 201
  assert client.post("/admin/place-types/add", json={**place_type, "name": "museum"}).status_code == 409


@pytest.mark.parametrize("params", [{"offset": -1}, {"limit": 0}, {"limit": 101}])
def test_admin_pagination_bounds(client, params):
  """Verify administrative lists reject invalid pagination bounds."""
  for path in ("/admin/routes", "/admin/trips", "/admin/records"):
    assert client.get(path, params=params).status_code == 422


def test_stop_update_changes_only_input_fields_and_keeps_audit(client, session, catalogue):
  """Verify stop updates preserve identity, ownership, boarding links, and availability."""
  stop = catalogue["start"]
  stop.is_active = False
  stop.opposite = catalogue["end"].id
  stop.contributed_by = catalogue["user"].id
  
  session.add(stop)
  session.commit()
  
  response = client.put(f"/admin/stops/update/{stop.id}", json={
    "name": "Renamed central", "latitude": 9.1, "longitude": 7.1,
    "city": str(catalogue["city"].id), "country": str(catalogue["country"].id),
    "id": str(uuid4()), "is_active": True, "contributed_by": None, "opposite": None})
  
  assert response.status_code == 200, response.text
  session.refresh(stop)
  assert (stop.name, stop.latitude, stop.longitude) == ("Renamed central", 9.1, 7.1)
  assert stop.is_active is False
  assert stop.opposite == catalogue["end"].id
  assert stop.contributed_by == catalogue["user"].id
  audit = session.exec(select(Records)).one()
  assert (audit.action, audit.performed_by, audit.message) == (AdminAction.EDITED, catalogue["user"].id, f"Edited stop {stop.id}")
  assert session.get(GraphRevision, 1).version == 1


def test_place_update_preserves_creator_and_records_action(client, session, catalogue):
  """Verify place input updates preserve ownership and the existing audit semantics."""
  place = Place(name="Museum", latitude=9.3, longitude=7.3, city=catalogue["city"].id, country=catalogue["country"].id, is_active=True, description="A useful place description with enough detail for a visitor.", created_by=catalogue["user"].id)
  session.add(place)
  session.commit()
  
  response = client.put(f"/admin/places/update/{place.id}", json={
    "name": "Updated museum", "latitude": 9.4, "longitude": 7.4,
    "city": str(catalogue["city"].id), "country": str(catalogue["country"].id),
    "description": "An updated museum description with enough detail for visitors.",
    "is_active": False, "place_type": None, "created_by": None, "id": str(uuid4())})
  
  assert response.status_code == 200, response.text
  session.refresh(place)
  assert (place.name, place.latitude, place.longitude, place.is_active) == ("Updated museum", 9.4, 7.4, False)
  assert place.created_by == catalogue["user"].id
  audit = session.exec(select(Records)).one()
  assert (audit.action, audit.performed_by, audit.message) == (AdminAction.EDITED, catalogue["user"].id, "Edited place Updated museum")


def test_stop_search_matches_partial_names_and_filters_activity(client, catalogue):
  """Search names case-insensitively and keep inactive restoration explicit."""
  result = client.get("/admin/stops/search", params={"name": " ENTR ", "is_active": True})
  assert result.status_code == 200
  assert [item["id"] for item in result.json()] == [str(catalogue["start"].id)]
  assert client.get("/admin/stops/search", params={"name": "Clos", "is_active": True}).json() == []
  inactive = client.get("/admin/stops/search", params={"name": "clos", "is_active": False}).json()
  assert [item["id"] for item in inactive] == [str(catalogue["inactive"].id)]


def test_stop_search_resolves_inactive_saved_endpoints(client, catalogue):
  """Resolve a saved stop regardless of activity without exposing ORM-only fields."""
  result = client.get("/admin/stops/search", params={"stop_id": str(catalogue["inactive"].id)})
  assert result.status_code == 200
  assert result.json()[0]["name"] == "Closed"
  assert result.json()[0]["is_active"] is False
  assert "contributed_by" not in result.json()[0]


def test_stop_search_treats_wildcards_literally_and_pages_stably(client, session, catalogue):
  """User percent/underscore characters must not broaden a database search."""
  for index, name in enumerate(["Bay 20%", "Bay 200", "Bay _A", "Bay AA"]):
    session.add(Stops(name=name, latitude=9.1 + index / 100, longitude=7.1,
      city=catalogue["city"].id, country=catalogue["country"].id))
  session.commit()
  
  assert [item["name"] for item in client.get("/admin/stops/search", params={"name": "20%"}).json()] == ["Bay 20%"]
  assert [item["name"] for item in client.get("/admin/stops/search", params={"name": "_A"}).json()] == ["Bay _A"]
  
  all_items = client.get("/admin/stops/search", params={"name": "Bay"}).json()
  second = client.get("/admin/stops/search", params={"name": "Bay", "offset": 1, "limit": 1}).json()
  assert second == all_items[1:2]


@pytest.mark.parametrize("params", [{}, {"name": " "}, {"name": "a"}, {"name": "  "}, {"name": "a" * 129}, {"name": "Bay", "limit": 21}, {"name": "Bay", "offset": -1}])
def test_stop_search_rejects_unbounded_or_invalid_queries(client, params):
  """Autocomplete must be bounded and reject blank or too-short names."""
  assert client.get("/admin/stops/search", params=params).status_code == 422


def test_stop_search_requires_administrator(session, catalogue, monkeypatch):
  """Both anonymous callers and ordinary users are denied private stop search."""
  monkeypatch.setattr(limiter, "enabled", False)
  app = FastAPI()
  app.include_router(admin.router)
  app.dependency_overrides[deps.get_db] = lambda: session
  
  with ApiClient(app) as caller:
    assert caller.get("/admin/stops/search", params={"name": "Central"}).status_code == 401
    account = User(email="reader@example.com", hashed_password="test-only", is_superuser=False)
    app.dependency_overrides[deps.get_current_user] = lambda: account
    assert caller.get("/admin/stops/search", params={"name": "Central"}).status_code == 403
