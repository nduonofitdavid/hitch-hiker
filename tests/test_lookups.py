"""Test geography and catalogue lookups, pagination, and user trip summaries."""

import pytest
from fastapi import FastAPI
from conftest import ApiClient

from app.api import deps
from app.api.router import places, user, ye
from app.core.rlimiter import limiter
from app.models import City, Country, PlaceType, TransportMode, User, UserStats


@pytest.fixture
def lookup_client(session, monkeypatch):
  """Provide an authenticated client for lookup and user-summary endpoints."""
  monkeypatch.setattr(limiter, "enabled", False)
  account = User(email="traveller@example.com", hashed_password="test-only")
  
  session.add(account)
  session.commit()
  
  app = FastAPI()
  for router in (places.router, user.router, ye.router):
    app.include_router(router)
  
  app.dependency_overrides[deps.get_db] = lambda: session
  app.dependency_overrides[deps.get_current_user] = lambda: account
  with ApiClient(app) as client:
    yield client, account


def test_country_lookup_treats_wildcards_literally(lookup_client, session):
  """Verify country names use literal case-insensitive matching."""
  client, _ = lookup_client
  session.add_all([Country(name="Nigeria"), Country(name="100% literal")])
  session.commit()
  assert client.get("/ye/country", params={"name": "%"}).json() == []
  data = client.get("/ye/country", params={"name": " NIGERIA "}).json()
  assert [item["name"] for item in data] == ["Nigeria"]


def test_city_names_are_scoped_to_country(lookup_client, session):
  """Verify identically named cities can be selected within their countries."""
  client, _ = lookup_client
  countries = [Country(name="One"), Country(name="Two")]
  
  session.add_all(countries)
  session.flush()
  session.add_all([City(name="Springfield", country=country.id) for country in countries])
  session.commit()
  
  result = client.get("/ye/city", params={"name": "springfield", "country_id": str(countries[0].id)})
  assert len(result.json()) == 1


def test_lookups_list_modes_and_place_types_in_name_order(lookup_client, session):
  """Verify lookup endpoints return transport modes and place types in name order."""
  client, _ = lookup_client
  session.add_all([TransportMode(name="Train"), TransportMode(name="Bus"),
    PlaceType(name="Museum", description="A place containing historical collections.")])
  session.commit()
  
  assert [mode["name"] for mode in client.get("/ye/transport-modes").json()] == ["Bus", "Train"]
  assert client.get("/ye/place-types").json()[0]["name"] == "Museum"


def test_zero_trip_statistics_are_safe(lookup_client, session):
  """Verify empty trip totals produce a zero average without division errors."""
  client, account = lookup_client
  session.add(UserStats(user_id=account.id, no_of_trips=0, distance_covered=0, total_spent=0, total_time=0))
  session.commit()
  response = client.get("/user/stats")
  
  assert response.status_code == 200
  assert response.json()["average_time"] == 0


def test_reversed_or_incompatible_date_ranges_rejected(lookup_client):
  """Verify trip summaries reject reversed or timezone-incompatible date bounds."""
  client, _ = lookup_client
  assert client.get("/user/trips/summary", params={"start_date": "2026-02-02", "end_date": "2026-02-01"}).status_code == 422
  assert client.get("/user/trips/summary", params={"start_date": "2026-02-02T00:00:00Z", "end_date": "2026-02-03"}).status_code == 422


@pytest.mark.parametrize("params", [{"offset": -1}, {"limit": 0}, {"limit": 101}])
def test_lookup_pagination_bounds(lookup_client, params):
  """Verify lookup and trip-summary endpoints reject invalid pagination bounds."""
  client, _ = lookup_client
  for path in ("/ye/stops", "/ye/city", "/ye/country", "/ye/transport-modes", "/ye/place-types", "/places/", "/user/trips/summary"):
    assert client.get(path, params=params).status_code == 422
