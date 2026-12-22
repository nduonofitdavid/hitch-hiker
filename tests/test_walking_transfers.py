"""Exercise reviewed crossings through normal catalogue and transit APIs."""

from dataclasses import FrozenInstanceError
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlmodel import select
from conftest import ApiClient

from app.api.deps import get_db, get_current_user
from app.api.router import trip, walking, admin as admin_router
from app.api.lib.sage_engine import Loader, bump_graph_revision, reset_routing
from app.api.lib.osm_engine import RoadJourney
from app.models import User, Country, City, Stops, Route, TransportMode, WalkingSegment, TripStore
from app.schemas import WalkingSegmentIn, CachedWalkingSegment, OptimizerWeight


@pytest.fixture
def corridor(session, monkeypatch):
  """A paid ride reaches A; a directed cab leaves pickup B for C."""
  reset_routing()
  monkeypatch.setattr(trip.limiter, "enabled", False)
  admin = User(email="admin@example.com", hashed_password="unused", is_superuser=True)
  country = Country(name="Nigeria")
  session.add_all([admin, country])
  session.flush()
  
  city = City(name="Abuja", country=country.id)
  session.add(city)
  session.flush()
  
  stops = [Stops(name=name, latitude=9, longitude=7 + i * .02, city=city.id, country=country.id) for i, name in enumerate(("Origin", "Alighting A", "Pickup B", "Destination C"))]
  mode = TransportMode(name="Train")  # Stored ride shapes fall back without a road provider.
  session.add_all([*stops, mode])
  session.flush()
  
  origin, a, b, c = stops
  rides = [Route(start=x.id, end=y.id, time=t, price=p, transport_modes=[mode]) for x, y, t, p in ((origin, a, 6, 200), (a, b, 20, 0), (b, c, 5, 100))]
  session.add_all(rides)
  bump_graph_revision(session)
  session.commit()
  
  app = FastAPI()
  for router in (trip.router, walking.router, admin_router.router):
    app.include_router(router)
  app.state.routing_ready=True
  app.dependency_overrides[get_db] = lambda: session
  app.dependency_overrides[get_current_user] = lambda: admin
  payload = {"from_stop_id": str(a.id), "to_stop_id": str(b.id), "time": 4, "geometry": [[a.longitude, a.latitude], [a.longitude - .001, 9.001], [b.longitude, b.latitude]]}
  yield ApiClient(app), stops, rides, payload, admin, app
  reset_routing()


def directions(client, start, end, weight=1):
  return client.post("/trip/", params={"start_id": str(start.id), "end_id": str(end.id), "optimize_by": weight})


def test_crossing_before_and_after_is_saved_without_replacing_ride(corridor, session):
  client, (origin, a, b, c), rides, payload, _, _ = corridor
  before = directions(client, origin, c)
  
  assert before.status_code == 200
  assert sum(block["route"]["time"] for block in before.json()["route_blocks"]) == 31
  published = client.post("/admin/walking-segments", json=payload)
  
  assert published.status_code == 201, published.text
  walk_id = published.json()["id"]
  after = directions(client, origin, c)
  
  assert after.status_code == 200, after.text
  blocks = after.json()["route_blocks"]
  
  assert [block["leg_type"] for block in blocks] == ["ride", "transfer_walk", "ride"]
  assert [block["route_position"] for block in blocks] == [1, 2, 3]
  assert [block["route"]["price"] for block in blocks] == [200, 0, 100]
  assert [block["route"]["time"] for block in blocks] == [6, 4, 5]
  assert blocks[1]["walking_segment_id"] == walk_id
  assert blocks[1]["route_id"] is None
  assert blocks[1]["geometry_source"] == "reviewed_walking"
  assert blocks[1]["route_geometry"] == [[lat, lon] for lon, lat in payload["geometry"]]
  
  saved = session.get(TripStore, UUID(after.json()["trip_id"]))
  assert (saved.price, saved.time) == (300, 15)
  assert saved.itinerary == blocks
  assert saved.distance == pytest.approx(sum(block["distance"] for block in blocks))
  
  snapshot = trip.loader.ensure_current(session)
  assert rides[1].id in snapshot.routes
  assert UUID(walk_id) in snapshot.walking_segments
  assert len(snapshot.graph.edges[a.id]) == 2


def test_walk_can_finish_or_start_a_journey_and_has_no_implicit_reverse(corridor):
  client, (origin, a, b, c), _, payload, _, _ = corridor
  assert client.post("/admin/walking-segments", json=payload).status_code == 201
  for start, end, types in ((origin, b, ["ride", "transfer_walk"]),
    (a, c, ["transfer_walk", "ride"]), (a, b, ["transfer_walk"])):
    response = directions(client, start, end)
    assert response.status_code == 200
    assert [block["leg_type"] for block in response.json()["route_blocks"]] == types
  assert directions(client, b, a).status_code == 404


def test_slower_walk_loses_to_through_ride_without_altering_it(corridor):
  client, (origin, a, b, c), rides, payload, _, _ = corridor
  payload["time"] = 40
  assert client.post("/admin/walking-segments", json=payload).status_code == 201
  blocks = directions(client, origin, c).json()["route_blocks"]
  assert [block["route_id"] for block in blocks] == [str(ride.id) for ride in rides]
  assert all(block["walking_segment_id"] is None for block in blocks)


def test_same_uuid_in_distinct_tables_never_collides(corridor, session):
  client, (_, a, b, _), rides, payload, admin, _ = corridor
  shared_id = rides[1].id
  segment = WalkingSegment(id=shared_id, **WalkingSegmentIn.model_validate(payload).model_dump(), reviewed_by=admin.id)
  
  session.add(segment)
  bump_graph_revision(session)
  session.commit()
  snapshot = Loader().ensure_current(session)
  
  assert snapshot.routes[shared_id] is not snapshot.walking_segments[shared_id]
  assert len(snapshot.graph.edges[a.id]) == 2
  
  response = directions(client, a, b)
  block = response.json()["route_blocks"][0]
  
  assert block["walking_segment_id"] == str(shared_id) and block["route_id"] is None
  with pytest.raises(FrozenInstanceError):
    snapshot.walking_segments[shared_id].time = 1
  with pytest.raises(TypeError):
    snapshot.walking_segments[shared_id] = None


def test_publication_edit_and_withdrawal_refresh_other_workers(corridor, session):
  client, (_, a, b, _), _, payload, _, _ = corridor
  worker = Loader()
  original = worker.ensure_current(session)
  created = client.post("/admin/walking-segments", json=payload).json()
  current = worker.ensure_current(session)
  
  assert current.revision > original.revision
  assert isinstance(current.graph.shortest_routes(a.id, b.id, OptimizerWeight.TIME)[0], CachedWalkingSegment)
  
  payload["time"] = 30
  
  assert client.put(f'/admin/walking-segments/{created["id"]}', json=payload).status_code == 200
  assert not isinstance(worker.ensure_current(session).graph.shortest_routes(a.id, b.id, OptimizerWeight.TIME)[0], CachedWalkingSegment)
  assert client.put(f'/admin/walking-segments/{created["id"]}/activity', params={"is_active": False}).status_code == 200
  assert not worker.ensure_current(session).walking_segments
  assert len(current.walking_segments) == 1  # Old published requests remain coherent.


def test_inactive_stop_suppresses_walk_and_prevents_reactivation(corridor, session):
  client, (_, a, b, _), _, payload, _, _ = corridor
  created = client.post("/admin/walking-segments", json=payload).json()
  
  assert client.put(f"/admin/stops/active/{a.id}", params={"is_active": False}).status_code == 200
  assert not Loader().ensure_current(session).walking_segments
  assert client.put(f'/admin/walking-segments/{created["id"]}/activity', params={"is_active": True}).status_code == 422
  assert client.put(f'/admin/walking-segments/{created["id"]}/activity', params={"is_active": False}).status_code == 200


@pytest.mark.parametrize("change", [
  {"geometry": [[7, 9]]}, {"geometry": [[9, 7], [9, 7.1]]},
  {"geometry": [[181, 9], [7, 9]]}, {"time": 0}, {"price": 1},
  {"from_stop_id": str(uuid4())},
])
def test_invalid_walking_paths_are_rejected_without_publication(corridor, session, change):
  client, _, _, payload, _, _ = corridor
  payload.update(change)
  
  assert client.post("/admin/walking-segments", json=payload).status_code == 422
  assert not session.exec(select(WalkingSegment)).all()


def test_invalid_coordinates_and_endpoint_identity_rejected(corridor):
  _, _, _, payload, _, _ = corridor
  for point in ((float("nan"), 9), (7, float("inf"))):
    with pytest.raises(ValidationError):
      WalkingSegmentIn.model_validate({**payload, "geometry": [point, [7, 9]]})
  with pytest.raises(ValidationError):
    WalkingSegmentIn.model_validate({**payload, "to_stop_id": payload["from_stop_id"]})


def test_stop_move_cannot_detach_reviewed_path(corridor):
  client, (_, a, _, _), _, payload, _, _ = corridor
  assert client.post("/admin/walking-segments", json=payload).status_code == 201
  update = {"name": a.name, "latitude": 10, "longitude": a.longitude,
    "city": str(a.city), "country": str(a.country)}
  assert client.put(f"/admin/stops/update/{a.id}", json=update).status_code == 409


def test_coordinate_entry_preserves_crossing_and_actual_egress(corridor, monkeypatch):
  client, (origin, a, b, _), _, payload, _, _ = corridor
  assert client.post("/admin/walking-segments", json=payload).status_code == 201
  destination = (b.latitude + .0001, b.longitude)


  def road(start, stop, mode="walk"):
    if start == b.get_coords() and stop == destination:
      return RoadJourney((start, stop), 11, 1, 0)
    # Other nearby platforms must not become a shortcut around the reviewed crossing.
    return RoadJourney((start, stop), 100, 1, 100)


  monkeypatch.setattr(trip, "route_coordinates", road)
  response = client.post("/trip/transit", json={"start_latitude": origin.latitude, "start_longitude": origin.longitude, "stop_latitude": destination[0], "stop_longitude": destination[1]})
  
  assert response.status_code == 200, response.text
  blocks = response.json()["route_blocks"]
  assert [block["leg_type"] for block in blocks] == ["ride", "transfer_walk", "egress_walk"]
  assert blocks[-1]["route_geometry"][-1] == list(destination)
  assert sum(block["route"]["time"] for block in blocks) == 11


def test_opposite_hint_cannot_replace_missing_reviewed_walk(corridor, session):
  client, (_, a, b, _), _, _, _, _ = corridor
  a.opposite = b.id
  session.add(a)
  session.commit()
  response = client.post("/trip/transit", json={"start_latitude": b.latitude, "start_longitude": b.longitude, "stop_latitude": a.latitude, "stop_longitude": a.longitude})
  assert response.status_code == 404


def test_non_admin_cannot_publish_or_read_curated_links(corridor, session):
  client, _, _, payload, _, app = corridor
  user = User(email="regular@example.com", hashed_password="unused")
  
  session.add(user)
  session.commit()
  app.dependency_overrides[get_current_user] = lambda: user
  
  assert client.post("/admin/walking-segments", json=payload).status_code == 403
  assert client.get("/admin/walking-segments").status_code == 403


def test_same_fare_retains_faster_service_inside_search(corridor, session):
  client, (_, a, b, _), rides, _, _, _ = corridor
  rides[1].price = 100
  slow = Route(start=a.id, end=b.id, time=40, price=100, transport_modes=rides[1].transport_modes)
  
  session.add(slow)
  session.add(rides[1])
  bump_graph_revision(session)
  session.commit()
  
  selected = directions(client, a, b, weight=0).json()["route_blocks"]
  assert len(selected) == 1 and selected[0]["route_id"] == str(rides[1].id)


def test_no_onward_boarding_without_explicit_directed_ride(corridor, session):
  client, (origin, a, b, c), rides, payload, _, _ = corridor
  assert client.post("/admin/walking-segments", json=payload).status_code == 201
  rides[2].start, rides[2].end = c.id, b.id  # The available cab runs in the other direction.
  
  session.add(rides[2])
  bump_graph_revision(session)
  session.commit()
  
  assert directions(client, origin, b).status_code == 200
  assert directions(client, origin, c).status_code == 404


def test_missing_transfer_and_straight_connector_cannot_complete_a_crossing(corridor, monkeypatch):
  client, (_, a, b, _), _, _, _, _ = corridor
  monkeypatch.setattr(trip, "route_coordinates", lambda x, y, mode="walk": RoadJourney((x, y), 22, 1, 22))
  response = client.post("/trip/transit", json={"start_latitude": a.latitude + .0001, "start_longitude": a.longitude, "stop_latitude": b.latitude, "stop_longitude": b.longitude})
  assert response.status_code == 422
  assert "verified pedestrian" in response.json()["detail"]


def test_coordinate_endpoints_use_the_same_paid_crossing_itinerary(corridor):
  client, (origin, _, _, destination), _, payload, _, _ = corridor
  assert client.post("/admin/walking-segments", json=payload).status_code == 201
  response = client.post("/trip/transit", json={"start_latitude": origin.latitude,
    "start_longitude": origin.longitude, "stop_latitude": destination.latitude,
    "stop_longitude": destination.longitude})

  assert response.status_code == 200, response.text
  blocks = response.json()["route_blocks"]
  assert [block["leg_type"] for block in blocks] == ["ride", "transfer_walk", "ride"]
  assert sum(block["route"]["price"] for block in blocks) == 300
  assert sum(block["route"]["time"] for block in blocks) == 15
