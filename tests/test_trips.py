"""Test journey planning, saved itineraries, and atomic trip completion statistics."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi import FastAPI, HTTPException
from sqlalchemy import event
from sqlmodel import SQLModel, Session, create_engine, select
import pytest
from conftest import ApiClient

from app.api.deps import get_db, get_current_user
from app.api.lib.sage_engine import bump_graph_revision, reset_routing
from app.api.lib.osm_engine import RoadJourney, OutsideCoverage, RoutingUnavailable
from app.api.router import trip
from app.models import User, Country, City, Stops, Route, TransportMode, TripStore, TripStatus, UserStats


@pytest.fixture
def transport(session, monkeypatch):
  """Provide an authenticated trip client with two stops and parallel train services."""
  reset_routing()
  monkeypatch.setattr(trip.limiter, "enabled", False)
  user = User(email="traveller@example.com", hashed_password="unused")
  country = Country(name="Nigeria")
  session.add_all([user, country])
  session.flush()
  city = City(name="Abuja", country=country.id)
  session.add(city)
  session.flush()
  start = Stops(name="Origin", latitude=9, longitude=7, city=city.id, country=country.id)
  stop = Stops(name="Destination", latitude=9.03, longitude=7, city=city.id, country=country.id)
  mode = TransportMode(name="Train")
  session.add_all([start, stop, mode])
  session.flush()
  cheap = Route(start=start.id, end=stop.id, time=20, price=50, transport_modes=[mode])
  fast = Route(start=start.id, end=stop.id, time=5, price=100, transport_modes=[mode])
  session.add_all([cheap, fast])
  bump_graph_revision(session)
  session.commit()
  app = FastAPI()
  app.include_router(trip.router)
  app.state.routing_ready=True
  app.dependency_overrides[get_db] = lambda: session
  app.dependency_overrides[get_current_user] = lambda: user
  with ApiClient(app) as client:
    yield client, user, start, stop, cheap, fast
  reset_routing()


def test_selected_service_and_itinerary_are_saved(transport, session):
  """Verify selected service IDs and saved itineraries survive later record edits."""
  client, user, start, stop, cheap, fast = transport
  response = client.post("/trip/", params={"start_id": str(start.id), "end_id": str(stop.id), "optimize_by": 0})
  assert response.status_code == 200, response.text
  data = response.json()
  assert data["route_count"] == 1
  block = data["route_blocks"][0]
  assert block["route_id"] == str(cheap.id)
  assert block["route_position"] == 1
  assert block["geometry_source"] == "straight_line_estimate"
  assert block["distance"] > 3000
  saved = session.get(TripStore, uuid.UUID(data["trip_id"]))
  assert saved.itinerary == data["route_blocks"]
  assert saved.city == start.city
  assert saved.distance_estimated
  assert saved.price == 50
  cheap.price = 60
  cheap.time = 30
  start.name = "Renamed"
  session.add_all([cheap, start])
  session.commit()
  session.refresh(saved)
  assert saved.itinerary[0]["route"]["price"] == 50
  assert saved.itinerary[0]["start_node"]["name"] == "Origin"
  response = client.post("/trip/", params={"start_id": str(start.id), "end_id": str(stop.id), "optimize_by": 1})
  assert response.status_code == 200
  assert response.json()["route_blocks"][0]["route_id"] == str(fast.id)


def test_same_stop_is_a_zero_length_trip(transport, session):
  """Verify a trip to its origin saves no segments and zero totals."""
  client, _, start, *_ = transport
  response = client.post("/trip/", params={"start_id": str(start.id), "end_id": str(start.id)})
  assert response.status_code == 200
  assert response.json()["route_count"] == 0
  saved = session.get(TripStore, uuid.UUID(response.json()["trip_id"]))
  assert (saved.distance, saved.price, saved.time) == (0, 0, 0)


def test_default_response_distance_time_and_coverage(transport, session, monkeypatch):
  """Verify car journeys save physical totals and reject invalid or uncovered points."""
  client, _, start, stop, *_ = transport
  payload = {"start_latitude": 9, "start_longitude": 7, "stop_latitude": 9.03, "stop_longitude": 7}
  monkeypatch.setattr(trip, "route_coordinates", lambda a, b, mode="car": RoadJourney((a, b), 200, 2.5, 0))
  response = client.post("/trip/default", json=payload)
  assert response.status_code == 200, response.text
  assert response.json()["route_blocks"][0]["distance"] == 200
  assert response.json()["route_blocks"][0]["route"]["time"] == 2.5
  saved = session.get(TripStore, uuid.UUID(response.json()["trip_id"]))
  assert saved.distance == 200
  assert saved.time == 2.5
  assert saved.city == start.city
  assert client.post("/trip/default", json={**payload, "start_latitude": 91}).status_code == 422


  def outside(*args, **kwargs):
    """Simulate a road journey outside map coverage."""
    raise OutsideCoverage("Outside map")


  monkeypatch.setattr(trip, "route_coordinates", outside)
  assert client.post("/trip/default", json=payload).status_code == 422


def test_coordinate_transit_keeps_both_walking_connectors(transport, session, monkeypatch):
  """Verify coordinate transit retains both walking legs around the selected service."""
  client, _, start, stop, cheap, _ = transport
  calls = []


  def road(a, b, mode="car"):
    """Record routing calls and return a fixed-distance synthetic journey."""
    calls.append((a, b, mode))
    return RoadJourney((a, b), 50, 0.6, 0)


  monkeypatch.setattr(trip, "route_coordinates", road)
  payload = {"start_latitude": 9.0001, "start_longitude": 7, "stop_latitude": 9.0301, "stop_longitude": 7}
  response = client.post("/trip/transit", json=payload)
  assert response.status_code == 200, response.text
  blocks = response.json()["route_blocks"]
  assert [block["route_position"] for block in blocks] == [1, 2, 3]
  assert [block["route"]["transport_modes"] for block in blocks] == [["Walk"], ["Train"], ["Walk"]]
  assert blocks[1]["route_id"] == str(cheap.id)
  assert blocks[0]["route_geometry"][0] == [9.0001, 7]
  assert blocks[-1]["route_geometry"][-1] == [9.0301, 7]
  assert all(call[2] == "walk" for call in calls)
  saved = session.get(TripStore, uuid.UUID(response.json()["trip_id"]))
  assert saved.time == pytest.approx(21.2)
  assert saved.price == 50


def test_coordinate_transit_searches_each_opposite_connector_once(transport, session, monkeypatch):
  """Verify six boarding candidates per end need only twelve directed walking searches."""
  client, _, start, stop, cheap, _ = transport
  start_near = [start, *(Stops(name=f"Start {index}", latitude=9 + index * 0.0003, longitude=7, city=start.city, country=start.country) for index in (1, 2))]
  end_near = [stop, *(Stops(name=f"End {index}", latitude=9.03 + index * 0.0003, longitude=7, city=stop.city, country=stop.country) for index in (1, 2))]
  start_opposites = [Stops(name=f"Start opposite {index}", latitude=9.001 + index * 0.0003, longitude=7, city=start.city, country=start.country) for index in range(3)]
  end_opposites = [Stops(name=f"End opposite {index}", latitude=9.031 + index * 0.0003, longitude=7, city=stop.city, country=stop.country) for index in range(3)]
  session.add_all(start_near + end_near + start_opposites + end_opposites)
  session.flush()
  for near, opposite in zip(start_near + end_near, start_opposites + end_opposites):
    near.opposite = opposite.id
    session.add(near)
  services = [Route(start=first.id, end=last.id, time=10, price=500, transport_modes=cheap.transport_modes) for first in start_near + start_opposites for last in end_near + end_opposites]
  chosen = services[-1]
  chosen.price = 1
  session.add_all(services)
  bump_graph_revision(session)
  session.commit()
  calls = []


  def road(a, b, mode="car"):
    """Record each connector and return an equally weighted walking leg."""
    calls.append((a, b, mode))
    return RoadJourney((a, b), 50, 0.6, 0)


  monkeypatch.setattr(trip, "route_coordinates", road)
  origin, destination = (9.0001, 7), (9.0301, 7)
  response = client.post("/trip/transit", json={"start_latitude": origin[0], "start_longitude": origin[1], "stop_latitude": destination[0], "stop_longitude": destination[1]})
  assert response.status_code == 200, response.text
  assert len(calls) == len(set(calls)) == 12
  assert {call[1] for call in calls if call[0] == origin} == {node.get_coords() for node in start_near + start_opposites}
  assert {call[0] for call in calls if call[1] == destination} == {node.get_coords() for node in end_near + end_opposites}
  assert all(call[2] == "walk" for call in calls)
  blocks = response.json()["route_blocks"]
  assert blocks[1]["route_id"] == str(chosen.id)
  assert [block["route_position"] for block in blocks] == [1, 2, 3]


@pytest.mark.parametrize("reverse, expected", [(False, 422), (True, 404)])
def test_connector_errors_apply_only_to_eligible_transit_pairs(transport, monkeypatch, reverse, expected):
  """Keep the first failing connector's status and ignore errors without a transit service."""
  client, _, start, stop, *_ = transport
  first, last = (stop, start) if reverse else (start, stop)
  origin, destination = (first.latitude + 0.0001, 7), (last.latitude + 0.0001, 7)


  def road(a, b, mode="car"):
    """Fail initial and final walking connectors with distinct HTTP status mappings."""
    if a == origin:
      raise OutsideCoverage("Initial connector is outside coverage")
    raise RoutingUnavailable("Final connector is unavailable")


  monkeypatch.setattr(trip, "route_coordinates", road)
  response = client.post("/trip/transit", json={"start_latitude": origin[0], "start_longitude": origin[1], "stop_latitude": destination[0], "stop_longitude": destination[1]})
  assert response.status_code == expected, response.text
  if not reverse:
    assert response.json()["detail"] == "Initial connector is outside coverage"


def test_coordinate_transit_requires_a_service_and_bounded_coverage(transport, monkeypatch):
  """Verify coordinate transit requires a recorded service and nearby stop coverage."""
  client, _, start, *_ = transport
  monkeypatch.setattr(trip, "route_coordinates", lambda a, b, mode="walk": RoadJourney((a, b), 50, 0.6, 0))
  payload = {"start_latitude": 9.0001, "start_longitude": 7, "stop_latitude": 9.0002, "stop_longitude": 7}
  assert client.post("/trip/transit", json=payload).status_code == 404
  payload.update(start_latitude=0, start_longitude=0, stop_latitude=0, stop_longitude=0)
  assert client.post("/trip/transit", json=payload).status_code == 422


def test_combined_fare_overflow_is_rejected_before_saving(transport, session):
  """Verify unsupported combined fares fail before a trip is persisted."""
  _, user, *_ = transport
  block = trip.RouteBlock(route_position=1, route_geometry=[], distance=1, route=trip.RouteTripOut(time=1, price=600_000_000_000, transport_modes=["Train"]))
  with pytest.raises(HTTPException) as too_large:
    trip._save_trip(session, user, [block, block], (9, 7), (9.03, 7))
  assert too_large.value.status_code == 422
  assert not session.exec(select(TripStore)).all()


def test_trip_save_copies_shared_segments_and_rounds_combined_fares(transport, session):
  """Verify segment numbering does not mutate shared connectors and fare sums round once."""
  _, user, *_ = transport
  block = trip.RouteBlock(route_position=42, route_geometry=[], distance=7, route=trip.RouteTripOut(time=1, price=3.335, transport_modes=["Train"]))
  response = trip._save_trip(session, user, [block, block], (9, 7), (9.03, 7))
  assert block.route_position == 42
  assert [segment.route_position for segment in response.route_blocks] == [1, 2]
  assert all(segment is not block for segment in response.route_blocks)
  saved = session.get(TripStore, response.trip_id)
  assert (saved.price, saved.time, saved.distance) == (6.67, 2, 14)


def test_combined_distance_overflow_is_rejected_before_saving(transport, session):
  """Verify combined distance bounds fail before attempting a database write."""
  _, user, *_ = transport
  block = trip.RouteBlock(route_position=1, route_geometry=[], distance=6e307, route=trip.RouteTripOut(time=1, price=1, transport_modes=["Train"]))
  with pytest.raises(HTTPException) as too_large:
    trip._save_trip(session, user, [block, block], (9, 7), (9.03, 7))
  assert too_large.value.status_code == 422
  assert not session.exec(select(TripStore)).all()


def test_completion_is_once_and_accumulates_all_trips(transport, session):
  """Verify completion is single-use and accumulates all trip statistics."""
  client, user, start, stop, *_ = transport
  trips = [TripStore(user_id=user.id, distance=distance, price=price, time=time, start_latitude=9, start_longitude=7, stop_latitude=9.03, stop_longitude=7) for distance, price, time in [(100, 10.10, 5), (200, 20.20, 6)]]
  session.add_all(trips)
  session.commit()
  for saved in trips:
    assert client.post(f"/trip/complete/{saved.id}").status_code == 200
    assert client.post(f"/trip/complete/{saved.id}").status_code == 409
  stats = session.exec(select(UserStats).where(UserStats.user_id == user.id)).one()
  assert stats.no_of_trips == 2
  assert stats.distance_covered == 300
  assert stats.total_spent == pytest.approx(30.30)
  assert stats.total_time == 11
  for saved in trips:
    session.refresh(saved)
    assert saved.trip_status == TripStatus.COMPLETED
    assert saved.completed_at is not None


def test_completion_rolls_back_status_when_statistics_fail(transport, session):
  """Verify statistics failures roll back trip completion in the same transaction."""
  client, user, *_ = transport
  saved = TripStore(user_id=user.id, distance=100, price=10, time=5, start_latitude=9, start_longitude=7, stop_latitude=9.03, stop_longitude=7)
  session.add(saved)
  session.commit()
  saved_id = saved.id


  def fail_stats(connection, cursor, statement, parameters, context, executemany):
    """Raise a synthetic failure when the statistics insert is executed."""
    if statement.startswith("INSERT INTO userstats"):
      raise RuntimeError("Synthetic statistics failure")


  engine = session.get_bind()
  event.listen(engine, "before_cursor_execute", fail_stats)
  try:
    with pytest.raises(RuntimeError, match="Synthetic statistics failure"):
      client.post(f"/trip/complete/{saved_id}")
  finally:
    event.remove(engine, "before_cursor_execute", fail_stats)
  session.expire_all()
  assert session.get(TripStore, saved_id).trip_status == TripStatus.PENDING
  assert not session.exec(select(UserStats)).all()


def test_simultaneous_completion_does_not_double_count(tmp_path):
  """Verify simultaneous completion attempts increment statistics exactly once."""
  engine = create_engine(f"sqlite:///{tmp_path / 'concurrent.db'}", connect_args={"check_same_thread": False, "timeout": 10})
  SQLModel.metadata.create_all(engine)
  with Session(engine) as session:
    user = User(email="concurrent@example.com", hashed_password="unused")
    session.add(user)
    session.flush()
    saved = TripStore(user_id=user.id, distance=100, price=10, time=5, start_latitude=9, start_longitude=7, stop_latitude=9.03, stop_longitude=7)
    session.add(saved)
    session.commit()
    user_id, trip_id = user.id, saved.id
  barrier = Barrier(2)


  def complete():
    """Attempt completion in an independent session after synchronizing both workers."""
    with Session(engine) as session:
      user = session.get(User, user_id)
      barrier.wait(timeout=5)
      try:
        trip.mark_complete.__wrapped__(None, session, trip_id, user)
        return 200
      except HTTPException as exc:
        return exc.status_code


  try:
    with ThreadPoolExecutor(max_workers=2) as executor:
      outcomes = list(executor.map(lambda _: complete(), range(2)))
    assert sorted(outcomes) == [200, 409]
    with Session(engine) as session:
      stats = session.exec(select(UserStats)).one()
      assert (stats.no_of_trips, stats.distance_covered, stats.total_spent, stats.total_time) == (1, 100, 10, 5)
  finally:
    engine.dispose()
