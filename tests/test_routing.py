"""Test road and transit routing, graph revisions, geographic calculations, and fares."""

from dataclasses import FrozenInstanceError
from types import SimpleNamespace
import uuid

import networkx as nx
import numpy as np
import pytest
from pydantic import ValidationError

from app.api.lib.osm_engine import DirectedGraphBuilder, RoadGraph, OutsideCoverage
from app.api.lib.osm_lib import shortest_path, routing_sanity_checks, populate_edge_length
from app.api.lib.geometry import EARTH_RADIUS_M, haversine, haversine_m
from app.api.lib.sage_engine import SageGraph, Loader, bump_graph_revision
from app.api.lib.sage_lib import price_estimator, round_money
from app.schemas.routing import CachedStop, CachedRoute, OptimizerWeight, TripIn
from app.models import Country, City, Stops, Route, TransportMode


def _stop(latitude=0, longitude=0):
  """Create an immutable stop with unique IDs for routing tests."""
  return CachedStop(uuid.uuid4(), "Stop", latitude, longitude, None, uuid.uuid4(), uuid.uuid4())


def _route(start, end, *, time, price):
  """Create a train service with the requested endpoints and costs."""
  return CachedRoute(uuid.uuid4(), start.id, end.id, time, price, ("Train",))


@pytest.mark.parametrize("tags, expected", [
  ({}, {(1, 2), (2, 1), (2, 3), (3, 2)}),
  ({"oneway": "yes"}, {(1, 2), (2, 3)}),
  ({"oneway": "-1"}, {(2, 1), (3, 2)}),
  ({"junction": "roundabout"}, {(1, 2), (2, 3)}),
  ({"oneway": "no", "junction": "roundabout"}, {(1, 2), (2, 1), (2, 3), (3, 2)}),
  ({"oneway": "yes", "oneway:motorcar": "no"}, {(1, 2), (2, 1), (2, 3), (3, 2)}),
  ({"oneway": "reversible"}, set()),
])
def test_road_directions(tags, expected):
  """Verify one-way and roundabout tags produce the expected directed edges."""
  builder = DirectedGraphBuilder({"residential"}, {"residential": 1})
  builder._add_edges(SimpleNamespace(id=1, tags={"highway": "residential", **tags}), [1, 2, 3])
  assert set(builder.graph.edges()) == expected


def test_access_precedence_and_walking_direction():
  """Verify specific access overrides and walking exemptions from vehicle one-way tags."""
  builder = DirectedGraphBuilder({"residential"}, {"residential": 1})
  assert not builder._accessible({"access": "private"})
  assert builder._accessible({"access": "private", "motorcar": "yes"})
  walker = DirectedGraphBuilder({"residential"}, {"residential": 1}, mode="walk")
  walker._add_edges(SimpleNamespace(id=1, tags={"highway": "residential", "oneway": "yes"}), [1, 2])
  assert set(walker.graph.edges()) == {(1, 2), (2, 1)}


def test_penalties_choose_path_but_distance_is_physical_metres():
  """Verify penalties influence path choice without inflating reported distance."""
  graph = nx.DiGraph()
  graph.add_edge(1, 2, length_m=100, road_penalty=10)
  graph.add_edge(1, 3, length_m=150, road_penalty=1)
  graph.add_edge(3, 2, length_m=150, road_penalty=1)
  assert shortest_path(graph, 1, 2) == ([1, 3, 2], 300.0)


def test_turn_restriction_keeps_incoming_way_state():
  """Verify incoming-way state prevents a prohibited turn during path selection."""
  graph = nx.DiGraph()
  graph.add_edge(1, 2, length_m=1, way_id=10)
  graph.add_edge(2, 3, length_m=1, way_id=20)
  graph.add_edge(2, 4, length_m=2, way_id=30)
  graph.add_edge(4, 3, length_m=2, way_id=30)
  graph.graph["turn_restrictions"] = {(10, 2): [("no_right_turn", 20)]}
  assert shortest_path(graph, 1, 3) == ([1, 2, 4, 3], 5.0)


def test_snap_connectors_are_included_and_coverage_is_bounded():
  """Verify connector distances and rejection of uncovered or nonfinite coordinates."""
  graph = nx.DiGraph()
  graph.add_node(1, lat=0, lon=0)
  graph.add_node(2, lat=0, lon=0.001)
  graph.add_edge(1, 2, length_m=111.195, maxspeed="36", road_penalty=3)
  road = RoadGraph(graph, max_snap_distance_m=50)
  journey = road.traverse((0.0001, 0), (0.0001, 0.001))
  
  assert journey.coordinates[0] == (0.0001, 0)
  assert journey.coordinates[-1] == (0.0001, 0.001)
  assert journey.distance == pytest.approx(111.195 + journey.connector_distance)
  assert journey.distance < 150  # The cost multiplier is not a distance.
  
  with pytest.raises(OutsideCoverage):
    road.snap((1, 1))
  with pytest.raises(OutsideCoverage):
    road.snap((float("nan"), 0))


def test_invalid_and_empty_road_graphs_fail_clearly():
  """Verify empty graphs and invalid edge lengths raise clear validation errors."""
  with pytest.raises(ValueError, match="no routable"):
    RoadGraph(nx.DiGraph())
  graph = nx.DiGraph()
  graph.add_node(1, lat=0, lon=0)
  graph.add_node(2, lat=0, lon=1)
  graph.add_edge(1, 2, length_m=float("nan"))
  with pytest.raises(ValueError, match="road edges"):
    routing_sanity_checks(graph)


def test_parallel_services_retain_selected_route_and_reject_unsafe_heuristic():
  """Verify service identity, immutable costs, and rejection of unsafe heuristics."""
  start, stop = _stop(), _stop(longitude=0.01)
  cheap = _route(start, stop, time=20, price=100)
  fast = _route(start, stop, time=2, price=500)
  graph = SageGraph({start.id: start, stop.id: stop}, {start.id: (fast, cheap)})
  
  assert graph.shortest_routes(start.id, stop.id, OptimizerWeight.PRICE) == (cheap,)
  assert graph.shortest_routes(start.id, stop.id, OptimizerWeight.TIME) == (fast,)
  assert graph.shortest_routes(start.id, start.id, OptimizerWeight.TIME) == ()
  
  with pytest.raises(ValueError, match="overestimates"):
    graph.shortest_routes(start.id, stop.id, OptimizerWeight.TIME, lambda a, b: 100 if a != b else 0)
  with pytest.raises(FrozenInstanceError):
    cheap.time = 0


def test_graph_copies_mutable_inputs_and_freezes_adjacency():
  """Verify later caller mutations cannot alter a constructed graph or its services."""
  start, stop = _stop(), _stop(longitude=0.01)
  route = _route(start, stop, time=2, price=100)
  vertices, services = {start.id: start, stop.id: stop}, [route]
  edges = {start.id: services}
  graph = SageGraph(vertices, edges)
  vertices.clear()
  services.clear()
  edges.clear()
  
  assert graph.shortest_routes(start.id, stop.id, OptimizerWeight.PRICE) == (route,)
  with pytest.raises(TypeError):
    graph.vertices[start.id] = stop
  with pytest.raises(TypeError):
    graph.edges[start.id] = ()


def test_revision_reloads_other_worker_and_excludes_inactive_endpoints(session):
  """Verify revision refresh preserves old snapshots and excludes newly inactive stops."""
  country = Country(name="Nigeria")
  session.add(country)
  session.flush()
  city = City(name="Abuja", country=country.id)
  session.add(city)
  session.flush()

  start = Stops(name="A", latitude=9, longitude=7, city=city.id, country=country.id)
  stop = Stops(name="B", latitude=9.01, longitude=7, city=city.id, country=country.id)
  mode = TransportMode(name="Train")
  
  session.add_all([start, stop, mode])
  session.flush()
  route = Route(start=start.id, end=stop.id, time=10, price=100, transport_modes=[mode])
  session.add(route)
  bump_graph_revision(session)
  session.commit()
  
  first_worker, second_worker = Loader(), Loader()
  original = first_worker.ensure_current(session)
  
  assert original.stops is original.graph.vertices
  assert second_worker.ensure_current(session).routes[route.id].price == 100
  assert first_worker.get_route_geometry(route.id).source == "straight_line_estimate"
  assert first_worker.get_route_geometry(route.id).distance > 0
  
  stop.is_active = False
  session.add(stop)
  bump_graph_revision(session)
  
  session.commit()
  current = second_worker.ensure_current(session)
  
  assert current.revision == original.revision + 1
  assert not current.routes
  assert route.id in original.routes  # Published requests keep their original data.
  with pytest.raises(TypeError):
    original.stops[start.id] = _stop()


def test_scalar_and_vector_distances_share_geographic_boundaries():
  """Verify zero, tiny, quarter-circle, and antipodal distances in scalar and array use."""
  first = np.array([[0, 0], [0, 0], [0, 0], [90, 0]])
  second = np.array([[0, 0], [0, 1e-10], [0, 90], [-90, 180]])
  distances = haversine_m(first[:, 0], first[:, 1], second[:, 0], second[:, 1])
  
  assert np.all(np.isfinite(distances))
  assert distances[0] == 0
  assert 0 < distances[1] < 0.00002
  assert distances[2] == pytest.approx(np.pi * EARTH_RADIUS_M / 2)
  assert distances[3] == pytest.approx(np.pi * EARTH_RADIUS_M)
  assert [haversine(tuple(a), tuple(b)) for a, b in zip(first, second)] == pytest.approx(distances)
  
  graph = nx.DiGraph()
  graph.add_node(1, lat=0, lon=0)
  graph.add_node(2, lat=0, lon=90)
  graph.add_node(3, lat=0, lon=180)
  graph.add_edges_from([(1, 2), (2, 3)])
  populate_edge_length(graph)
  assert [data["length_m"] for _, _, data in graph.edges(data=True)] == pytest.approx([distances[2], distances[2]])


@pytest.mark.parametrize("first, second", [
  ((9.0765, 7.3986), (9.15, 7.45)),
  ((-45, -179.9), (45, 179.9)),
  ((89.999, 179.999), (89.998, -179.999)),
])
def test_scalar_and_numpy_distance_backends_agree(first, second):
  """Verify fast scalar and NumPy calculations agree across ordinary and wrapped coordinates."""
  scalar = haversine(first, second)
  numpy_scalar = haversine_m(*first, *second)
  assert isinstance(scalar, float)
  assert isinstance(numpy_scalar, np.floating)
  assert scalar == pytest.approx(numpy_scalar, rel=1e-9, abs=1e-7)


def test_coordinate_validation_and_fare_boundaries(monkeypatch):
  """Verify finite coordinates, antipodal distances, and started fare-band boundaries."""
  with pytest.raises(ValidationError):
    TripIn(start_latitude=float("nan"), start_longitude=0, stop_latitude=0, stop_longitude=0)
  assert haversine((0, 0), (0, 180)) > 20_000_000
  monkeypatch.setattr("app.api.lib.sage_lib.settings.BASE_PRICE", 100)
  monkeypatch.setattr("app.api.lib.sage_lib.settings.STANDARD_PRICE", 50)
  assert [price_estimator(distance) for distance in (0, 1, 100, 100.01, 200)] == [0, 100, 100, 200, 200]
  assert round_money(1.005) == 1.01
