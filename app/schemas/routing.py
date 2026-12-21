"""Validated API schemas and immutable routing values, independent of ORM tables."""

from __future__ import annotations

import uuid
from datetime import datetime
from dataclasses import dataclass
from typing import Self, Literal

from sqlmodel import SQLModel, Field
from pydantic import ConfigDict, field_validator, model_validator

from app.schemas.common import Latitude, Longitude, Money, Duration, OptimizerWeight, TripStatus


@dataclass(slots=True, frozen=True)
class CachedStop:
  id: uuid.UUID
  name: str
  latitude: float
  longitude: float
  opposite: uuid.UUID | None
  city: uuid.UUID
  country: uuid.UUID

  def get_coords(self) -> tuple[float, float]:
    """Return this cached stop's coordinates as latitude and longitude."""
    return self.latitude, self.longitude


class WalkingSegmentIn(SQLModel):
  model_config = ConfigDict(extra="forbid")
  from_stop_id: uuid.UUID
  to_stop_id: uuid.UUID
  time: Duration
  geometry: list[tuple[Longitude, Latitude]] = Field(min_length=2, max_length=10000)
  is_active: bool = True

  @model_validator(mode="after")
  def distinct_stops(self) -> Self:
    """A walking transfer joins two distinct physical stops."""
    if self.from_stop_id == self.to_stop_id:
      raise ValueError("Walking endpoints must be different stops")
    return self


class WalkingSegmentOut(WalkingSegmentIn):
  id: uuid.UUID
  price: Literal[0] = 0


@dataclass(slots=True, frozen=True)
class CachedWalkingSegment:
  id: uuid.UUID
  start: uuid.UUID
  end: uuid.UUID
  time: float
  geometry: tuple[tuple[float, float], ...]
  distance: float
  price: float = 0.0
  transport_modes: tuple[str, ...] = ("Walk",)


class RouteIn(SQLModel):
  start: uuid.UUID
  end: uuid.UUID
  time: Duration
  price: Money
  transport_mode: list[uuid.UUID] = Field(min_length=1)

  @field_validator("transport_mode")
  @classmethod
  def unique_modes(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
    """Reject repeated transport mode IDs in a route submission."""
    if len(value) != len(set(value)):
      raise ValueError("Transport modes must be unique")
    return value

  @model_validator(mode="after")
  def distinct_stops(self) -> Self:
    """Reject a route whose start and end refer to the same stop."""
    if self.start == self.end:
      raise ValueError("Start and end stops must be different")
    return self


@dataclass(slots=True, frozen=True)
class CachedRoute:
  id: uuid.UUID
  start: uuid.UUID
  end: uuid.UUID
  time: float
  price: float
  transport_modes: tuple[str, ...]


class TransportModeOut(SQLModel):
  id: uuid.UUID
  name: str


class RouteOut(SQLModel):
  id: uuid.UUID
  start: uuid.UUID
  end: uuid.UUID
  time: float
  price: float
  is_active: bool
  contributed_by: uuid.UUID | None = None
  transport_modes: list[TransportModeOut]


class TripIn(SQLModel):
  start_latitude: Latitude
  start_longitude: Longitude
  stop_latitude: Latitude
  stop_longitude: Longitude


class RouteTripOut(SQLModel):
  time: float
  price: float
  transport_modes: list[str] | None


class StopTripOut(SQLModel):
  id: uuid.UUID | None = None
  name: str
  latitude: float
  longitude: float


class RouteBlock(SQLModel):
  route_position: int
  start_node: StopTripOut | None=None
  stop_node: StopTripOut | None=None
  route: RouteTripOut | None=None
  route_geometry: list[tuple[float, float]]
  route_id: uuid.UUID | None = None
  walking_segment_id: uuid.UUID | None = None
  leg_type: Literal["ride", "transfer_walk", "access_walk", "egress_walk"] = "ride"
  distance: float | None = None
  geometry_source: str = "road"

  @model_validator(mode="after")
  def distinct_edge_identity(self) -> Self:
    """Do not serialize a walking segment as an unrelated paid ride."""
    if self.route_id is not None and self.walking_segment_id is not None:
      raise ValueError("A leg cannot identify both a ride and a walking segment")
    if self.walking_segment_id is not None and self.leg_type != "transfer_walk":
      raise ValueError("A recorded walking segment requires transfer_walk type")
    return self


class TripOut(SQLModel):
  route_count: int
  route_blocks: list[RouteBlock]
  trip_id: uuid.UUID


class TripSummary(SQLModel):
  id: uuid.UUID
  distance: float
  price: float
  time: float
  start_latitude: float
  start_longitude: float
  stop_latitude: float
  stop_longitude: float
  country: uuid.UUID | None
  city: uuid.UUID | None
  trip_status: TripStatus
  carried_out_at: datetime
  completed_at: datetime | None
  optimize_by: OptimizerWeight | None
  distance_estimated: bool


class TripDetail(TripSummary):
  itinerary: list[RouteBlock]


class AdminTripSummary(TripSummary):
  user_id: uuid.UUID


class AdminTripDetail(TripDetail):
  user_id: uuid.UUID


class UserStatsOut(SQLModel):
  no_of_trips: int
  distance_covered: float
  total_spent: float
  total_time: float
  average_time: float
