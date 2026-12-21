"""Explicit trip projections and shared history validation."""

from fastapi import HTTPException
from sqlmodel import select

from app.models import TripStore
from app.schemas import TripSummary, AdminTripSummary


def summary_query(*, admin=False):
  """Select list fields without loading itinerary JSON from the database."""
  schema = AdminTripSummary if admin else TripSummary
  return select(*(getattr(TripStore, name) for name in schema.model_fields))


def summary_rows(session, query):
  """Return named projection rows for response validation."""
  return session.execute(query).mappings().all()


def validate_date_range(start, end):
  """Reject incomparable or reversed date bounds."""
  if start is None or end is None:
    return
  if (start.tzinfo is None) != (end.tzinfo is None):
    raise HTTPException(status_code=422, detail="Date bounds must use the same timezone convention")
  if start > end:
    raise HTTPException(status_code=422, detail="start_date cannot be after end_date")


def trip_detail(session, trip_id, *, user_id=None):
  """Apply ownership in the query so another user's trip is indistinguishable from missing."""
  query = select(TripStore).where(TripStore.id == trip_id)
  if user_id is not None:
    query = query.where(TripStore.user_id == user_id)

  trip = session.exec(query).first()
  if trip is None:
    raise HTTPException(status_code=404, detail="Trip not found")
  return trip
