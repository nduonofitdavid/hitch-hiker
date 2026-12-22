"""Plan road and transit trips, save itinerary snapshots, and record completed journeys."""

import uuid

from fastapi import APIRouter, HTTPException, status, Request
from sqlmodel import select
from sqlalchemy import update

from app.api.deps import SessionDep, CurrentUser
from app.models import TripStore, UserStats
from app.schemas import TripIn, OptimizerWeight, TripOut, TripStatus, RouteBlock, RouteTripOut, StopTripOut, get_datetime_utc
from app.api.lib.sage_engine import loader
from app.api.lib.geometry import haversine
from app.api.lib.sage_lib import price_estimator
from app.api.lib.osm_engine import route_coordinates, OutsideCoverage, RoutingUnavailable
from app.core.config import settings
from app.core.rlimiter import limiter

from app.services.transit_planning import select_transit_plan
from app.services.itineraries import _stop_out, _transit_blocks, _save_trip

router = APIRouter(prefix="/trip", tags=["trip"])


def _current_snapshot(session):
  """Classify refresh failures consistently across trip entry points."""
  try:
    return loader.ensure_current(session)
  except RoutingUnavailable as exc:
    raise HTTPException(status_code=503, detail="Transit data is temporarily unavailable") from exc


def _road_journey(start, stop, mode="car"):
  """Plan a road journey and translate routing failures into HTTP errors."""
  try:
    journey = route_coordinates(start, stop, mode=mode)
  except OutsideCoverage as exc:
    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
  except RoutingUnavailable as exc:
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
  if journey is None:
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No road connection was found between these locations")
  return journey

def _ensure_routing_available(request: Request):
  if not request.app.state.routing_ready: raise HTTPException(detail="The routing service is currently unavailable", status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
  

@router.post('/', response_model=TripOut, status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
def get_directions(request: Request, session: SessionDep, user: CurrentUser, start_id: uuid.UUID, end_id: uuid.UUID, optimize_by: OptimizerWeight=OptimizerWeight.PRICE):
  """Find a connection through active transport stops and recorded services."""
  _ensure_routing_available(request)
  snapshot = _current_snapshot(session)
  start_stop, end_stop = snapshot.stops.get(start_id), snapshot.stops.get(end_id)
  if start_stop is None or end_stop is None:
    raise HTTPException(detail="The start or end stop is not active or does not exist", status_code=status.HTTP_400_BAD_REQUEST)

  routes = snapshot.graph.shortest_routes(start_id, end_id, optimize_by)
  if routes is None:
    raise HTTPException(detail="No transport connection was found", status_code=status.HTTP_404_NOT_FOUND)
  return _save_trip(session, user, _transit_blocks(snapshot, routes), start_stop.get_coords(), end_stop.get_coords(), location=start_stop, optimize_by=optimize_by)


@router.post('/default', response_model=TripOut, status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
def get_direction_default(request: Request, session: SessionDep, payload: TripIn, user: CurrentUser):
  """Estimate a car journey; distances are metres, time minutes and fares NGN."""
  _ensure_routing_available(request)
  start = (payload.start_latitude, payload.start_longitude)
  stop = (payload.stop_latitude, payload.stop_longitude)
  journey = _road_journey(start, stop)
  blocks = []
  if start != stop:
    blocks.append(RouteBlock(
      route_position=1,
      route=RouteTripOut(time=journey.time, price=price_estimator(journey.distance), transport_modes=["Car"]),
      route_geometry=list(journey.coordinates), distance=journey.distance,
      geometry_source="road_approximation" if journey.connector_distance > 0.01 or journey.estimated else "road",
    ))

  snapshot = _current_snapshot(session)
  nearest = min(snapshot.stops.values(), key=lambda node: haversine(start, node.get_coords()), default=None)
  location = nearest if nearest and haversine(start, nearest.get_coords()) <= settings.MAX_SNAP_DISTANCE_M else None
  return _save_trip(session, user, blocks, start, stop, location=location)


def _candidate_stops(snapshot, coord):
  """Discover nearby platforms; an exact physical stop must not become its opposite."""
  candidates = sorted(snapshot.stops.values(), key=lambda node: (haversine(coord, node.get_coords()), str(node.id)))
  exact = [node for node in candidates if haversine(coord, node.get_coords()) < 0.01]
  if exact:
    return tuple(exact)
  return tuple(node for node in candidates if haversine(coord, node.get_coords()) <= settings.MAX_SNAP_DISTANCE_M)


def _walking_block(start, stop, *, start_node=None, stop_node=None):
  """Build a walking segment unless its endpoints are effectively identical."""
  if haversine(start, stop) < 0.01:
    return None
  journey = _road_journey(start, stop, mode="walk")
  if journey.connector_distance > 0.01:
    raise HTTPException(status_code=422, detail="No verified pedestrian attachment; choose a known stop")

  return RouteBlock(
    route_position=1,
    leg_type="access_walk" if stop_node else "egress_walk",
    start_node=_stop_out(start_node) if start_node else None,
    stop_node=_stop_out(stop_node) if stop_node else None,
    route=RouteTripOut(time=journey.time, price=0.0, transport_modes=["Walk"]),
    route_geometry=list(journey.coordinates), distance=journey.distance,
    geometry_source="walking_road_approximation" if journey.connector_distance > 0.01 or journey.estimated else "walking_road",
  )


def _walking_connectors(coord, candidates, *, to_stops):
  """Calculate each directed walking connector once, retaining errors for eligible pairs."""
  connectors = {}
  for node in candidates:
    try:
      connectors[node.id] = (
        _walking_block(coord, node.get_coords(), stop_node=node) if to_stops
        else _walking_block(node.get_coords(), coord, start_node=node)
      )
    except HTTPException as exc:
      connectors[node.id] = exc
  return connectors


@router.post('/transit', response_model=TripOut, status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
def get_direction_transit(request: Request, session: SessionDep, payload: TripIn, user: CurrentUser, optimize_by: OptimizerWeight=OptimizerWeight.PRICE):
  """Connect coordinates to nearby boarding stops with walking segments."""
  _ensure_routing_available(request)
  snapshot = _current_snapshot(session)
  start, stop = (payload.start_latitude, payload.start_longitude), (payload.stop_latitude, payload.stop_longitude)
  if not snapshot.stops:
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="No active transport stops are available")
  starts, stops = _candidate_stops(snapshot, start), _candidate_stops(snapshot, stop)
  if not starts or not stops:
    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="A location is outside transport stop coverage")
  if start == stop:
    return _save_trip(session, user, [], start, stop, location=starts[0], optimize_by=optimize_by)

  first_connectors = _walking_connectors(start, starts, to_stops=True)
  last_connectors = _walking_connectors(stop, stops, to_stops=False)
  plan = select_transit_plan(snapshot, starts, stops, first_connectors, last_connectors, optimize_by)
  blocks = ([plan.first] if plan.first else []) + _transit_blocks(snapshot, plan.edges)
  blocks += [plan.last] if plan.last else []
  return _save_trip(session, user, blocks, start, stop, location=plan.start_stop, optimize_by=optimize_by)


@router.post('/complete/{trip_id}', status_code=status.HTTP_200_OK)
@limiter.limit("5/minute")
def mark_complete(request: Request, session: SessionDep, trip_id: uuid.UUID, user: CurrentUser):
  """Complete once, updating statistics in the same database transaction."""
  _ensure_routing_available(request)
  try:
    changed = session.execute(update(TripStore).where(
      TripStore.id == trip_id, TripStore.user_id == user.id, TripStore.trip_status == TripStatus.PENDING,
    ).values(trip_status=TripStatus.COMPLETED, completed_at=get_datetime_utc())).rowcount
    if changed != 1:
      exists = session.exec(select(TripStore.id).where(TripStore.id == trip_id, TripStore.user_id == user.id)).first()
      session.rollback()
      if exists:
        raise HTTPException(detail="This trip has already been completed", status_code=status.HTTP_409_CONFLICT)
      raise HTTPException(detail="The requested trip was not found", status_code=status.HTTP_404_NOT_FOUND)
    
    trip = session.exec(select(TripStore).where(TripStore.id == trip_id)).one()
    if session.get_bind().dialect.name == "postgresql":
      from sqlalchemy.dialects.postgresql import insert
    else:
      from sqlalchemy.dialects.sqlite import insert
    
    table = UserStats.__table__
    statement = insert(table).values(
      id=uuid.uuid4(), user_id=user.id, no_of_trips=1,
      distance_covered=trip.distance, total_spent=trip.price, total_time=trip.time,
    )
    statement = statement.on_conflict_do_update(index_elements=[table.c.user_id], set_={
      "no_of_trips": table.c.no_of_trips + 1,
      "distance_covered": table.c.distance_covered + statement.excluded.distance_covered,
      "total_spent": table.c.total_spent + statement.excluded.total_spent,
      "total_time": table.c.total_time + statement.excluded.total_time,
    })
    session.execute(statement)
    session.commit()
  except Exception:
    session.rollback()
    raise
  return {"message": "success"}
