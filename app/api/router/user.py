"""Endpoints for the signed-in user's saved trips and aggregate travel statistics."""

from datetime import datetime
from typing import Annotated
import uuid
from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlmodel import select

from app.api.deps import SessionDep, CurrentUser
from app.models import TripStore, User, UserStats
from app.schemas import TripSummary, TripDetail, UserPublic, UserStatsOut, Name
from app.api.trip_history import summary_query, summary_rows, trip_detail, validate_date_range
from app.core.rlimiter import limiter

router = APIRouter(prefix="/user", tags=["users", "user"])


@router.get("/trips/summary", response_model=list[TripSummary])
@limiter.limit("5/minute")
def get_trips(request: Request, session: SessionDep, user: CurrentUser, start_date: datetime|None = None, end_date: datetime|None=None, country: uuid.UUID|None=None, city: uuid.UUID|None=None, offset: int=Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=100)):
  """List the signed-in user's trips within validated date and location filters."""
  validate_date_range(start_date, end_date)
  query = summary_query().where(TripStore.user_id == user.id)
  if start_date:
    query = query.where(TripStore.carried_out_at >= start_date)
  if end_date:
    query = query.where(TripStore.carried_out_at <= end_date)
  if country:
    query = query.where(TripStore.country == country)
  if city:
    query = query.where(TripStore.city == city)

  query = query.order_by(TripStore.carried_out_at.desc(), TripStore.id).offset(offset).limit(limit)
  return summary_rows(session, query)


@router.get("/trips/{trip_id}", response_model=TripDetail)
@limiter.limit("5/minute")
def get_trip(request: Request, session: SessionDep, user: CurrentUser, trip_id: uuid.UUID):
  """Return the signed-in user's complete saved itinerary."""
  return trip_detail(session, trip_id, user_id=user.id)


@router.get("/stats", response_model=UserStatsOut)
@limiter.limit("5/minute")
def get_user_stats(request: Request, session: SessionDep, user: CurrentUser):
  """Return the signed-in user's trip totals and zero-safe average duration."""
  stats = session.exec(select(UserStats).where(UserStats.user_id == user.id)).first()
  if not stats:
    return {"no_of_trips": 0, "distance_covered": 0, "total_spent": 0, "total_time": 0, "average_time": 0}
  return {"no_of_trips": stats.no_of_trips, "distance_covered": stats.distance_covered, "total_spent": stats.total_spent, "total_time": stats.total_time, "average_time": stats.total_time / stats.no_of_trips if stats.no_of_trips else 0}


@router.post("/profile/add-fullname", response_model=UserPublic)
@limiter.limit("5/minute")
def add_fullname(request: Request, session: SessionDep, current_user: CurrentUser, name: Annotated[Name, Query(max_length=255)]):
  """Add a fullname for a user if it was not created during sign-up"""
  query = select(User).where(User.id == current_user.id).with_for_update()
  current_user = session.exec(query.execution_options(populate_existing=True)).one()
  if current_user.full_name:
    raise HTTPException(detail="This user's fullname has already been set", status_code=status.HTTP_409_CONFLICT)

  current_user.full_name = name.strip()
  session.add(current_user)
  session.commit()
  session.refresh(current_user)
  return current_user
