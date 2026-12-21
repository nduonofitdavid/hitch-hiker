"""Reference Dijkstra search retaining typed parallel ride and walking edges."""

from decimal import Decimal
import heapq
import itertools
import math

from app.schemas import CachedWalkingSegment, OptimizerWeight


def edge_identity(edge):
  """A UUID belongs to its record type, not to a shared edge namespace."""
  return ("walk" if isinstance(edge, CachedWalkingSegment) else "ride", str(edge.id))


def edge_cost(edge, weight):
  """Carry both objectives and a final hop-count tie breaker through every label."""
  fare = int(Decimal(str(edge.price)) * 100)
  duration = Decimal(str(edge.time))
  primary = (fare, duration) if weight == OptimizerWeight.PRICE else (duration, fare)
  return (*primary, 1)


def add_cost(first, second):
  return tuple(a + b for a, b in zip(first, second))


def validated_estimates(graph, destination, weight, heuristic):
  """Only admit consistent time heuristics across rides and walks alike."""
  if heuristic is None:
    return {}
  if weight != OptimizerWeight.TIME:
    raise ValueError("Heuristics can only optimize time")
  target = graph.vertices[destination].get_coords()
  estimates = {node: float(heuristic(stop.get_coords(), target)) for node, stop in graph.vertices.items()}
  if any(not math.isfinite(value) or value < 0 for value in estimates.values()) or estimates[destination] != 0:
    raise ValueError("A routing heuristic must be finite, nonnegative and zero at the destination")
  for node, edges in graph.edges.items():
    if any(edge.end in estimates and estimates[node] > edge.time + estimates[edge.end] for edge in edges):
      raise ValueError("The heuristic overestimates a recorded connection; use Dijkstra")
  return estimates


def reconstruct(previous, start, destination):
  """Follow selected edge objects, preserving their type and independent identities."""
  result, node = [], destination
  while node != start:
    edge = previous[node]
    result.append(edge)
    node = edge.start
  return tuple(reversed(result))


def valid_edge(graph, edge):
  return (
    edge.end in graph.vertices and math.isfinite(edge.time) and edge.time > 0
    and math.isfinite(edge.price) and edge.price >= 0
  )


def shortest_edges(graph, start, destination, weight, heuristic=None):
  """Select one deterministic path using the same fare/time objective at every edge."""
  if start not in graph.vertices or destination not in graph.vertices:
    return None
  if start == destination:
    return ()
  estimates = validated_estimates(graph, destination, weight, heuristic)
  labels, previous, counter = {start: (0, 0, 0)}, {}, itertools.count()
  heap = [((0, 0, 0), next(counter), (0, 0, 0), start)]
  while heap:
    _, _, cost, node = heapq.heappop(heap)
    if cost != labels.get(node):
      continue
    if node == destination:
      return reconstruct(previous, start, destination)
    for edge in graph.edges.get(node, ()):
      if not valid_edge(graph, edge):
        continue
      candidate = add_cost(cost, edge_cost(edge, weight))
      if edge.end in labels and candidate >= labels[edge.end]:
        continue
      labels[edge.end], previous[edge.end] = candidate, edge
      estimate = Decimal(str(estimates.get(edge.end, 0)))
      priority = (candidate[0] + estimate, *candidate[1:])
      heapq.heappush(heap, (priority, next(counter), candidate, edge.end))
  return None
