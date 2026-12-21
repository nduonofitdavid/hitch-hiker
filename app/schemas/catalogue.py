"""Validated API schemas and immutable routing values, independent of ORM tables."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Self

from sqlmodel import SQLModel, Field

from app.schemas.common import Latitude, Longitude, Name, ContributionStatus


class CityBase(SQLModel):
  name: Name = Field(max_length=128)
  country: uuid.UUID


class StopsIn(SQLModel):
  name: Name = Field(max_length=128)
  latitude: Latitude
  longitude: Longitude
  city: uuid.UUID
  country: uuid.UUID


class StopsOut(SQLModel):
  id: uuid.UUID
  name: str = Field(max_length=128)
  city: uuid.UUID
  country: uuid.UUID
  latitude: float
  longitude: float
  opposite: uuid.UUID | None = None
  is_active: bool


class Coordinates(SQLModel):
  latitude: Latitude
  longitude: Longitude


class PlaceInUser(SQLModel):
  name: Name = Field(max_length=128)
  latitude: Latitude
  longitude: Longitude
  description: str = Field(min_length=50, max_length=256)
  place_type: uuid.UUID | None = None
  city: uuid.UUID
  country: uuid.UUID


class PlaceInAdmin(PlaceInUser):
  is_active: bool


class PlacePublic(PlaceInAdmin):
  id: uuid.UUID


class PendingPlaceOut(PlaceInUser):
  id: uuid.UUID
  place_id: uuid.UUID
  record_id: uuid.UUID
  submitted_by: uuid.UUID | None
  status: ContributionStatus
  submitted_at: datetime
  reviewed_at: datetime | None

  @classmethod
  def from_record(cls, record: Any, submitted_by: uuid.UUID) -> Self:
    """Project a canonical contribution into the existing pending-edit response shape."""
    return cls.model_validate({
      **(record.proposed_changes or {}),
      "id": record.pending_place_id,
      "place_id": record.target_id,
      "record_id": record.id,
      "submitted_by": submitted_by,
      "status": record.contribution_status,
      "submitted_at": record.submitted_at,
      "reviewed_at": record.reviewed_at,
    })


class ReviewDecision(SQLModel):
  accept: bool


class ContributorActivation(SQLModel):
  is_enabled: bool


class LookupName(SQLModel):
  name: Name = Field(max_length=50)


class PlaceTypeIn(LookupName):
  description: str = Field(min_length=25, max_length=128)
