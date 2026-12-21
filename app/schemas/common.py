"""Validated API schemas and immutable routing values, independent of ORM tables."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import IntEnum
from typing import Annotated

from pydantic import Field as ValidationField, StringConstraints


def get_datetime_utc() -> datetime:
  """Return the current timezone-aware UTC timestamp."""
  return datetime.now(UTC)


Latitude = Annotated[float, ValidationField(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, ValidationField(ge=-180, le=180, allow_inf_nan=False)]
Money = Annotated[float, ValidationField(ge=0, lt=1e12, allow_inf_nan=False, multiple_of=0.01)]
Duration = Annotated[float, ValidationField(gt=0, lt=1e308, allow_inf_nan=False)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class AdminAction(IntEnum):
  CREATED=0
  DELETED=1
  EDITED=2
  DISABLED=3


class OptimizerWeight(IntEnum):
  PRICE=0
  TIME=1


class TripStatus(IntEnum):
  PENDING=0
  COMPLETED=1


class ContributionStatus(IntEnum):
  ACCEPTED=0
  PENDING=1
  DENIED=2


class ContributorAction(IntEnum):
  CREATE=0
  UPDATE=2
  REQUEST_DELETION=3


class FlagStatus(IntEnum):
  PENDING=0
  RESOLVED=1
