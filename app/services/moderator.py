from fastapi import HTTPException, status
from sqlmodel import select, or_
from app.schemas import RouteIn, StopsIn, PlaceInUser
from app.api.validation import stage_audit, commit_changes
from app.models import Route, Place, ContributionStatus, get_datetime_utc, Stops


def archive(session, target):
  """Stage target deactivation and disable connected routes for an archived stop."""
  target.is_active = False
  if isinstance(target, Stops):
    for route in session.exec(select(Route).where(or_(Route.start == target.id, Route.end == target.id)).order_by(Route.id).with_for_update()).all():
      route.is_active = False
      session.add(route)
  session.add(target)


def proposal_payload(record):
  """Validate a recorded proposal against its target's input schema."""
  schema = {"stop": StopsIn, "route": RouteIn, "place": PlaceInUser}[record.target_type]
  try:
    return schema.model_validate(record.proposed_changes)
  except ValueError as exc:
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Contribution proposal needs reconciliation") from exc


def comparable_payload(payload):
  """Serialize a proposal with sorted transport modes for order-independent comparison."""
  data = payload.model_dump(mode="json")
  if "transport_mode" in data:
    data["transport_mode"] = sorted(data["transport_mode"])
  return data


def review_creation(target, proposal, accept: bool):
  """Accept an unchanged unpublished proposal or leave a rejected target inactive."""
  if target.is_active:
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Contribution target is already active")
  if accept:
    if isinstance(target, Route):
      current = RouteIn(start=target.start, end=target.end, time=target.time, price=target.price, transport_mode=[mode.id for mode in target.transport_modes])
    elif isinstance(target, Place):
      current = PlaceInUser.model_validate(target)
    else:
      current = StopsIn.model_validate(target)
    if comparable_payload(current) != comparable_payload(proposal):
      raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Submission changed since its proposal was recorded; reconcile it before acceptance")
    target.is_active = True


def review_place_edit(record, target, proposal, accept: bool):
  """Apply a canonical place proposal only if its original published data is current."""
  if not isinstance(target, Place) or record.pending_place_id is None:
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Pending place edit is missing")
  if accept:
    current = PlaceInUser.model_validate(target).model_dump(mode="json")
    if record.original_data != current:
      raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Place changed since this edit was submitted; submit a new edit")
    target.sqlmodel_update(proposal.model_dump())


def finish_review(session, admin, record, target, accept: bool):
  """Commit the decision, target change, audit entry, and optional graph revision together."""
  record.contribution_status = ContributionStatus.ACCEPTED if accept else ContributionStatus.DENIED
  record.reviewed_by = admin.id
  record.reviewed_at = get_datetime_utc()
  session.add(record)
  session.add(target)
  stage_audit(session, admin, f"Contribution {record.id} {record.contribution_status.name.lower()}")
  commit_changes(session, graph_changed=accept and isinstance(target, (Stops, Route)))
  session.refresh(record)
  return record
