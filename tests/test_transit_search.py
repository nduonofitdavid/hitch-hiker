"""Compare the typed search to independently enumerated paths on small graphs."""

from decimal import Decimal
from random import Random
from uuid import UUID

import pytest
from app.api.lib.sage_engine import SageGraph
from app.schemas import CachedStop, CachedRoute, CachedWalkingSegment, OptimizerWeight, RouteBlock


def vertices(count):
  return {UUID(int=i): CachedStop(UUID(int=i), str(i), 9, 7 + i * .001, None, UUID(int=99), UUID(int=100))
    for i in range(1, count + 1)}


def all_paths(adjacency, start, end, visited=()):
  if start == end:
    yield ()
    return
  for edge in adjacency.get(start, ()):
    if edge.end not in (*visited, start):
      for suffix in all_paths(adjacency, edge.end, end, (*visited, start)):
        yield (edge, *suffix)


def reference_cost(path, weight):
  fare = sum(Decimal(str(edge.price)) for edge in path)
  duration = sum(Decimal(str(edge.time)) for edge in path)
  return (fare, duration, len(path)) if weight == OptimizerWeight.PRICE else (duration, fare, len(path))


@pytest.mark.parametrize("weight", [OptimizerWeight.PRICE, OptimizerWeight.TIME])
def test_mixed_parallel_edges_match_exhaustive_small_graphs(weight):
  random = Random(42)
  stops = vertices(5)
  ids = list(stops)
  
  for _ in range(30):
    adjacency = {}
    edge_id = 1000
    for start in ids:
      for end in ids:
        if start == end or random.random() > .35:
          continue
  
        ride = CachedRoute(UUID(int=edge_id), start, end, random.randint(1, 30), random.randint(0, 50) / 10, ("Bus",))
        adjacency.setdefault(start, []).append(ride)
        if random.random() < .5:
          # Matching UUIDs intentionally belong to distinct tables.
          walk = CachedWalkingSegment(ride.id, start, end, random.randint(1, 30), ((7, 9), (7.01, 9)), 100)
          adjacency[start].append(walk)
        edge_id += 1
  
    graph = SageGraph(stops, adjacency)
    for start in ids:
      for end in ids:
        paths = list(all_paths(adjacency, start, end))
        actual = graph.shortest_routes(start, end, weight)
        if not paths:
          assert actual is None
        else:
          assert reference_cost(actual, weight) == min(reference_cost(path, weight) for path in paths)


def test_fare_tie_cannot_discard_faster_service():
  stops = vertices(2)
  start, end = stops
  slow = CachedRoute(UUID(int=10), start, end, 30, 100, ("Bus",))
  fast = CachedRoute(UUID(int=11), start, end, 5, 100, ("Bus",))
  graph = SageGraph(stops, {start: (slow, fast)})
  assert graph.shortest_routes(start, end, OptimizerWeight.PRICE) == (fast,)


def test_response_cannot_mix_ride_and_walk_identity():
  with pytest.raises(ValueError, match="both a ride and a walking"):
    RouteBlock(route_position=1, route_geometry=[], route_id=UUID(int=1), walking_segment_id=UUID(int=1))
