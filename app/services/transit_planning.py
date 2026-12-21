"""Compare coordinate attachments and transit paths before hydrating geometry."""

from dataclasses import dataclass
from decimal import Decimal

from fastapi import HTTPException

from app.api.lib.transit_search import add_cost, edge_cost, edge_identity
from app.schemas import OptimizerWeight, CachedStop, CachedRoute, CachedWalkingSegment, RouteBlock


@dataclass(frozen=True)
class TransitPlan:
  start_stop: CachedStop
  edges: tuple[CachedRoute | CachedWalkingSegment, ...]
  first: RouteBlock | None
  last: RouteBlock | None
  score: tuple


def itinerary_score(edges, first, last, weight):
  """Apply the graph's fare/time objective to access and egress as well."""
  cost = (0, 0, 0)
  for edge in edges:
    cost = add_cost(cost, edge_cost(edge, weight))
  walking_time = sum((Decimal(str(block.route.time)) for block in (first, last) if block), Decimal(0))
  walking_cost = (0, walking_time, 0) if weight == OptimizerWeight.PRICE else (walking_time, 0, 0)
  return add_cost(cost, walking_cost)


def candidate_plan(snapshot, start, end, first, last, weight):
  """Require an actual directed graph edge; a shared nearest stop is not a walk."""
  edges = snapshot.graph.shortest_routes(start.id, end.id, weight)
  if not edges:
    return None
  for connector in (first, last):
    if isinstance(connector, HTTPException):
      raise connector
  
  score = itinerary_score(edges, first, last, weight)
  tie = (str(start.id), str(end.id), tuple(edge_identity(edge) for edge in edges))
  return TransitPlan(start, edges, first, last, (*score, tie))


def select_transit_plan(snapshot, starts, stops, first_connectors, last_connectors, weight):
  """Keep all parallel options and materialize only the selected itinerary."""
  best, connector_error = None, None
  for start in starts:
    for end in stops:
      try:
        plan = candidate_plan(
          snapshot, start, end, first_connectors[start.id], last_connectors[end.id], weight,
        )
      except HTTPException as exc:
        connector_error = connector_error or exc
        continue
      if plan is not None and (best is None or plan.score < best.score):
        best = plan
  
  if best is not None:
    return best
  if connector_error is not None:
    raise connector_error
  raise HTTPException(status_code=404, detail="No transport connection was found between nearby stops")
