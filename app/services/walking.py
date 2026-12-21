"""Validation and immutable values for administrator-reviewed pedestrian links."""

from fastapi import HTTPException
from sqlmodel import select

from app.models import Stops, WalkingSegment
from app.schemas import AdminAction, CachedWalkingSegment, WalkingSegmentIn
from app.api.lib.geometry import haversine
from app.api.validation import stage_audit, commit_changes

# Surveyed platforms and path endpoints may differ slightly due to GPS precision.
WALKING_ENDPOINT_TOLERANCE_M = 20.0


def publish_segment(session, admin, segment, payload):
  """Publish the path and its revision atomically with reviewer provenance."""
  segment.sqlmodel_update(payload.model_dump())
  segment.reviewed_by = admin.id
  session.add(segment)
  stage_audit(session, admin, f"Published walking segment {segment.id}", AdminAction.EDITED)
  commit_changes(session, graph_changed=True)
  session.refresh(segment)
  return segment


def walking_distance(geometry):
  """Measure the supplied path, without drawing additional snap connectors."""
  coordinates = [(lat, lon) for lon, lat in geometry]
  return sum(haversine(a, b) for a, b in zip(coordinates, coordinates[1:]))


def validate_walking_path(payload, start, end):
  """Validate platform alignment, geography and nonzero supplied geometry."""
  if (start.city, start.country) != (end.city, end.country):
    raise ValueError("Walking endpoints must belong to the same city and country")
  for point, stop in ((payload.geometry[0], start), (payload.geometry[-1], end)):
    if haversine((point[1], point[0]), stop.get_coords()) > WALKING_ENDPOINT_TOLERANCE_M:
      raise ValueError("Walking geometry must align with its stops within 20 metres")
  if walking_distance(payload.geometry) <= 0:
    raise ValueError("Walking geometry must have a positive length")


def validate_walking_submission(session, payload):
  """Lock endpoints before validating a curated create or edit."""
  ids = (payload.from_stop_id, payload.to_stop_id)
  query = select(Stops).where(Stops.id.in_(ids)).order_by(Stops.id).with_for_update()
  stops = {stop.id: stop for stop in session.exec(query.execution_options(populate_existing=True))}
  if len(stops) != 2 or any(not stop.is_active for stop in stops.values()):
    raise HTTPException(status_code=422, detail="Walking endpoints must be active stops")
  try:
    validate_walking_path(payload, stops[ids[0]], stops[ids[1]])
  except ValueError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc


def cached_walking(segment, stops):
  """Reject invalid stored links rather than inventing a replacement path."""
  payload = WalkingSegmentIn.model_validate(segment)
  start, end = stops[payload.from_stop_id], stops[payload.to_stop_id]
  validate_walking_path(payload, start, end)
  return CachedWalkingSegment(
    id=segment.id, start=start.id, end=end.id, time=payload.time,
    geometry=tuple(payload.geometry), distance=walking_distance(payload.geometry),
  )


def validate_stop_walking_links(session, stop, payload):
  """Prevent edits from detaching an existing reviewed path from its platforms."""
  query = select(WalkingSegment).where(
    (WalkingSegment.from_stop_id == stop.id) | (WalkingSegment.to_stop_id == stop.id),
  )
  for segment in session.exec(query):
    endpoints = {
      node_id: payload if node_id == stop.id else session.get(Stops, node_id)
      for node_id in (segment.from_stop_id, segment.to_stop_id)
    }
    try:
      # Input schemas have coordinates but do not provide the ORM convenience method.
      for point, node in zip((segment.geometry[0], segment.geometry[-1]), endpoints.values()):
        coord = (node.latitude, node.longitude)
        if haversine((point[1], point[0]), coord) > WALKING_ENDPOINT_TOLERANCE_M:
          raise ValueError("Moving this stop would detach a reviewed walking path")
      if len({(node.city, node.country) for node in endpoints.values()}) != 1:
        raise ValueError("Moving this stop would split a walking link's geography")
    except ValueError as exc:
      raise HTTPException(status_code=409, detail=str(exc)) from exc
