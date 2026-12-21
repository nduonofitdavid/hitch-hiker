"""Itinerary assembly and persistence shared by the transit entry points."""

from decimal import Decimal
import math

from fastapi import HTTPException
from app.models import TripStore
from app.schemas import RouteBlock, RouteTripOut, StopTripOut, TripOut, CachedWalkingSegment
from app.api.lib.sage_engine import loader, RoutingSnapshot
from app.api.lib.sage_lib import round_money


def _stop_out(stop):
  """Serialize a stop's name and coordinates for a trip segment."""
  return StopTripOut(id=stop.id, name=stop.name, latitude=stop.latitude, longitude=stop.longitude)


def _transit_blocks(snapshot: RoutingSnapshot, routes) -> list[RouteBlock]:
  """Build ordered transit segments retaining selected service IDs and geometry."""
  blocks = []
  for route in routes:
    geometry = loader.get_route_geometry(route, snapshot)
    walking = isinstance(route, CachedWalkingSegment)
    blocks.append(RouteBlock(
      route_position=len(blocks) + 1,
      start_node=_stop_out(snapshot.stops[route.start]),
      stop_node=_stop_out(snapshot.stops[route.end]),
      route=RouteTripOut(time=route.time, price=route.price, transport_modes=list(route.transport_modes)),
      route_id=None if walking else route.id,
      walking_segment_id=route.id if walking else None,
      leg_type="transfer_walk" if walking else "ride",
      route_geometry=list(geometry.coordinates),
      distance=geometry.distance,
      geometry_source=geometry.source,
    ))
  return blocks


def _trip_totals(blocks) -> tuple[Decimal, float, float]:
  """Sum exact fares, travel minutes, and physical metres for itinerary segments."""
  total_price = sum((Decimal(str(block.route.price)) for block in blocks if block.route), Decimal("0"))
  total_time = sum(block.route.time for block in blocks if block.route)
  total_distance = sum(block.distance or 0.0 for block in blocks)
  return total_price, total_time, total_distance


def _save_trip(session, user, blocks, start, stop, *, location=None, optimize_by=None):
  """Persist itinerary segments and validated totals and return the saved trip response."""
  total_price, total_time, total_distance = _trip_totals(blocks)
  if (
    not total_price.is_finite() or not 0 <= total_price < Decimal("1e12")
    or any(not math.isfinite(value) or not 0 <= value < 1e308 for value in (total_time, total_distance))
  ):
    raise HTTPException(status_code=422, detail="The combined fare, duration, or distance exceeds the supported trip range")
  blocks = [block.model_copy(update={"route_position": position}) for position, block in enumerate(blocks, start=1)]
  trip = TripStore(
    user_id=user.id,
    distance=total_distance,
    price=round_money(total_price),
    time=total_time,
    start_latitude=start[0], start_longitude=start[1],
    stop_latitude=stop[0], stop_longitude=stop[1],
    city=location.city if location else None,
    country=location.country if location else None,
    itinerary=[block.model_dump(mode="json") for block in blocks],
    optimize_by=optimize_by,
    distance_estimated=any("estimate" in block.geometry_source or "approximation" in block.geometry_source for block in blocks),
  )
  session.add(trip)
  session.commit()
  return TripOut(route_count=len(blocks), route_blocks=blocks, trip_id=trip.id)
