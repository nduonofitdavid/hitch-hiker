"""Curated pedestrian links; administrator writes are reviewed publication."""

import uuid
from fastapi import APIRouter, Query, Request, HTTPException, Depends
from sqlmodel import select

from app.api.deps import AdminDep, SessionDep, get_current_superuser
from app.core.rlimiter import limiter
from app.models import WalkingSegment
from app.schemas import WalkingSegmentIn, WalkingSegmentOut, AdminAction
from app.services.walking import validate_walking_submission, publish_segment

router = APIRouter(prefix="/admin/walking-segments", tags=["walking"], dependencies=[Depends(get_current_superuser)])


@router.get("", response_model=list[WalkingSegmentOut])
@limiter.limit("10/minute")
def list_segments(request: Request, session: SessionDep, offset: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=100)):
  """List curated links, including inactive paths awaiting republication."""
  query = select(WalkingSegment).order_by(WalkingSegment.id).offset(offset).limit(limit)
  return session.exec(query).all()


@router.post("", response_model=WalkingSegmentOut, status_code=201)
@limiter.limit("10/minute")
def create_segment(request: Request, session: SessionDep, admin: AdminDep, payload: WalkingSegmentIn):
  """Record one verified direction; no reverse connection is synthesized."""
  validate_walking_submission(session, payload)
  segment = WalkingSegment(**payload.model_dump(), reviewed_by=admin.id)
  return publish_segment(session, admin, segment, payload)


@router.put("/{segment_id}", response_model=WalkingSegmentOut)
@limiter.limit("10/minute")
def update_segment(request: Request, session: SessionDep, admin: AdminDep, segment_id: uuid.UUID, payload: WalkingSegmentIn):
  """Replace or deactivate a reviewed path after validating both endpoints."""
  validate_walking_submission(session, payload)
  query = select(WalkingSegment).where(WalkingSegment.id == segment_id).with_for_update()
  segment = session.exec(query.execution_options(populate_existing=True)).first()
  
  if segment is None:
    raise HTTPException(status_code=404, detail="Walking segment not found")
  return publish_segment(session, admin, segment, payload)


@router.put("/{segment_id}/activity", response_model=WalkingSegmentOut)
@limiter.limit("10/minute")
def set_segment_activity(request: Request, session: SessionDep, admin: AdminDep, segment_id: uuid.UUID, is_active: bool):
  """Allow withdrawal even when a path's endpoints have been suspended."""
  segment = session.get(WalkingSegment, segment_id)
  if segment is None:
    raise HTTPException(status_code=404, detail="Walking segment not found")
  
  payload = WalkingSegmentIn.model_validate(segment).model_copy(update={"is_active": is_active})
  if is_active:
    validate_walking_submission(session, payload)
  
  query = select(WalkingSegment).where(WalkingSegment.id == segment_id).with_for_update()
  segment = session.exec(query.execution_options(populate_existing=True)).one()
  if segment.geometry != [list(point) for point in payload.geometry] or (
    segment.from_stop_id, segment.to_stop_id, segment.time
  ) != (payload.from_stop_id, payload.to_stop_id, payload.time):
    raise HTTPException(status_code=409, detail="Walking segment changed; retry the request")
  return publish_segment(session, admin, segment, payload)
