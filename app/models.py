"""Database tables; API and routing schemas live in app.schemas."""

import uuid
from datetime import datetime
from typing import Any

from sqlmodel import SQLModel, Field, UniqueConstraint, Relationship
from sqlalchemy import DateTime, JSON, Text, CheckConstraint, Numeric, Index, func, Column, Boolean
from sqlalchemy.dialects.postgresql import JSONB

from app.schemas import UserBase, CityBase, AdminAction, OptimizerWeight, TripStatus, ContributionStatus, ContributorAction, FlagStatus, PlaceInAdmin, get_datetime_utc, Latitude, Longitude, Money, Duration, Name


class PlacesUserVisitedLink(SQLModel, table=True):
  places_id: uuid.UUID | None = Field(default=None, foreign_key="place.id", primary_key=True)
  user_id: uuid.UUID | None = Field(default=None, foreign_key="user.id", primary_key=True)


class User(UserBase, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  hashed_password: str
  token_version: int = Field(default=0)
  places_visited: list["Place"] = Relationship(back_populates="visited_users", link_model=PlacesUserVisitedLink)
  created_at: datetime | None = Field(default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)) # type: ignore


Index("ix_user_email_normalized", func.lower(User.__table__.c.email), unique=True)


class Country(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  name: Name = Field(max_length=128, unique=True, index=True)


class City(CityBase, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  name: str = Field(max_length=128, index=True)
  country: uuid.UUID = Field(foreign_key="country.id", index=True)
  __table_args__ = (UniqueConstraint("name", "country", name="uq_city_name_country"),)


class Stops(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  name: str = Field(max_length=128, index=True, unique=True)
  latitude: Latitude
  longitude: Longitude
  opposite: uuid.UUID | None = Field(default=None, foreign_key="stops.id", index=True)
  is_active: bool = Field(default=True)
  city: uuid.UUID = Field(foreign_key="city.id")
  country: uuid.UUID = Field(foreign_key="country.id")
  contributed_by: uuid.UUID | None = Field(default=None, foreign_key="user.id")

  def get_coords(self) -> tuple[float, float]:
    """Return this stored stop's coordinates as latitude and longitude."""
    return self.latitude, self.longitude

  __table_args__ = (
    CheckConstraint("latitude BETWEEN -90 AND 90", name="ck_stops_latitude"),
    CheckConstraint("longitude BETWEEN -180 AND 180", name="ck_stops_longitude"),
    UniqueConstraint(
      "latitude",
      "longitude",
      "city",
      "country",
      name="Unique location constraint"
    ),
  )


class WalkingSegment(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  from_stop_id: uuid.UUID = Field(foreign_key="stops.id", index=True)
  to_stop_id: uuid.UUID = Field(foreign_key="stops.id", index=True)
  time: Duration
  geometry: list[list[float]] = Field(sa_column=Column(JSON().with_variant(JSONB(), "postgresql"), nullable=False))
  is_active: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default="false"))
  reviewed_by: uuid.UUID = Field(foreign_key="user.id")
  __table_args__ = (
    CheckConstraint("from_stop_id <> to_stop_id", name="ck_walking_distinct_stops"),
    CheckConstraint("time > 0 AND time < 1e308", name="ck_walking_time"),
  )


class TransportModeRouteLink(SQLModel, table=True):
  transport_mode_id: uuid.UUID | None = Field(default=None, foreign_key="transportmode.id", primary_key=True)
  route_id: uuid.UUID | None = Field(default=None, foreign_key="route.id", primary_key=True)


class TransportMode(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  name: str = Field(max_length=50, unique=True)
  routes: list["Route"] = Relationship(back_populates="transport_modes", link_model=TransportModeRouteLink)


class Route(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  start: uuid.UUID = Field(foreign_key="stops.id")
  end: uuid.UUID = Field(foreign_key="stops.id")
  time: Duration
  price: Money = Field(sa_type=Numeric(14, 2, asdecimal=False))
  is_active: bool = Field(default=True)
  contributed_by: uuid.UUID | None = Field(default=None, foreign_key="user.id", index=True)
  transport_modes: list["TransportMode"] = Relationship(back_populates="routes", link_model=TransportModeRouteLink)
  __table_args__ = (
    CheckConstraint("start <> \"end\"", name="ck_route_distinct_stops"),
    CheckConstraint("time > 0 AND time < 1e308", name="ck_route_time"),
    CheckConstraint("price >= 0 AND price < 1e12", name="ck_route_price"),
  )


class Records(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  action: AdminAction 
  performed_by: uuid.UUID = Field(foreign_key="user.id")
  performed_at: datetime = Field(default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)) # type: ignore
  message: str = Field(sa_type=Text)


class TripStore(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  user_id: uuid.UUID = Field(foreign_key="user.id", index=True)
  distance: float
  price: Money = Field(sa_type=Numeric(14, 2, asdecimal=False))
  time: float = Field(default=0.0)
  start_latitude: float
  start_longitude: float
  stop_latitude: float
  stop_longitude: float
  country: uuid.UUID | None = Field(default=None, foreign_key="country.id", index=True)
  city: uuid.UUID | None = Field(default=None, foreign_key="city.id", index=True)
  trip_status: TripStatus = Field(default=TripStatus.PENDING)
  carried_out_at: datetime = Field(default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)) # type: ignore
  completed_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
  itinerary: list[dict[str, Any]] = Field(default_factory=list, sa_type=JSON)
  optimize_by: OptimizerWeight | None = None
  distance_estimated: bool = False

  __table_args__ = (
    CheckConstraint("distance >= 0 AND distance < 1e308", name="ck_tripstore_distance"),
    CheckConstraint("price >= 0 AND price < 1e12", name="ck_tripstore_price"),
    CheckConstraint("time >= 0 AND time < 1e308", name="ck_tripstore_time"),
  )


class UserStats(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  user_id: uuid.UUID = Field(foreign_key="user.id", index=True, unique=True)
  no_of_trips: int
  distance_covered: float
  total_spent: Money = Field(sa_type=Numeric(14, 2, asdecimal=False))
  total_time: float = Field(default=0.0)
  __table_args__ = (
    CheckConstraint("no_of_trips >= 0 AND distance_covered >= 0 AND distance_covered < 1e308 AND total_spent >= 0 AND total_spent < 1e12 AND total_time >= 0 AND total_time < 1e308", name="ck_userstats_nonnegative"),
  )


class GraphRevision(SQLModel, table=True):
  id: int = Field(default=1, primary_key=True)
  version: int = 0


# contributor
class Contributor(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  user_id: uuid.UUID = Field(foreign_key="user.id", unique=True, index=True)
  is_enabled: bool = False
  date_joined: datetime = Field(default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)) # type: ignore
  approved_by: uuid.UUID | None = Field(default=None, foreign_key="user.id", index=True)


class ContributorRecord(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  contributor_id: uuid.UUID = Field(foreign_key="contributor.id", index=True)
  action_type: ContributorAction
  contribution_status: ContributionStatus
  description: str = Field(sa_type=Text)
  reviewed_by: uuid.UUID | None = Field(default=None, foreign_key="user.id", index=True)
  target_type: str | None = Field(default=None, max_length=16)
  target_id: uuid.UUID | None = Field(default=None, index=True)
  proposed_changes: dict[str, Any] | None = Field(default=None, sa_type=JSON)
  pending_place_id: uuid.UUID | None = Field(default=None, unique=True, index=True)
  original_data: dict[str, Any] | None = Field(default=None, sa_type=JSON)
  submitted_at: datetime = Field(default_factory=get_datetime_utc, sa_type=DateTime(timezone=True))
  reviewed_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class FlagPlace(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  flagged_by: uuid.UUID = Field(foreign_key="user.id", index=True)
  reason: str = Field(min_length=15, max_length=128)
  place_id: uuid.UUID = Field(foreign_key="place.id", index=True)
  status: FlagStatus = Field(default=FlagStatus.PENDING)
  date_flagged: datetime = Field(default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)) # type: ignore


class FlagStop(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  flagged_by: uuid.UUID = Field(foreign_key="user.id", index=True)
  reason: str = Field(min_length=15, max_length=128)
  stop_id: uuid.UUID = Field(foreign_key="stops.id", index=True)
  status: FlagStatus = Field(default=FlagStatus.PENDING)
  date_flagged: datetime = Field(default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)) # type: ignore


class FlagRoute(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  flagged_by: uuid.UUID = Field(foreign_key="user.id", index=True)
  reason: str = Field(min_length=15, max_length=128)
  route_id: uuid.UUID = Field(foreign_key="route.id", index=True)
  status: FlagStatus = Field(default=FlagStatus.PENDING)
  date_flagged: datetime = Field(default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)) # type: ignore


# places
class PlaceType(SQLModel, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  name: str = Field(max_length=50, index=True)
  description: str = Field(min_length=25, max_length=128)


class Place(PlaceInAdmin, table=True):
  id: uuid.UUID | None = Field(default_factory=uuid.uuid4, primary_key=True)
  place_type: uuid.UUID | None = Field(default=None, foreign_key="placetype.id")
  city: uuid.UUID = Field(foreign_key="city.id", index=True)
  country: uuid.UUID = Field(foreign_key="country.id", index=True)
  visited_users: list[User] = Relationship(back_populates="places_visited", link_model=PlacesUserVisitedLink)
  created_by: uuid.UUID | None = Field(default=None, foreign_key="user.id", index=True)

  __table_args__ = (
    CheckConstraint("latitude BETWEEN -90 AND 90", name="ck_place_latitude"),
    CheckConstraint("longitude BETWEEN -180 AND 180", name="ck_place_longitude"),
    UniqueConstraint(
      "name",
      "latitude",
      "longitude",
      "city",
      "country",
      name="Unique place constraint"
    ),
  )
