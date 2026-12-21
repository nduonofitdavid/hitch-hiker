"""Validated API schemas and immutable routing values, independent of ORM tables."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlmodel import SQLModel, Field
from pydantic import ConfigDict, EmailStr


class UserBase(SQLModel):
  email: EmailStr = Field(unique=True, index=True, max_length=255)
  is_active: bool = True
  is_superuser: bool = False
  full_name: str | None = Field(default=None, max_length=255)


class UserCreate(UserBase):
  password: str = Field(min_length=8, max_length=128)


class UserRegister(SQLModel):
  model_config = ConfigDict(extra="forbid")
  email: EmailStr = Field(max_length=255)
  password: str = Field(min_length=8, max_length=128)
  full_name: str | None = Field(default=None, max_length=255)


class UserUpdate(SQLModel):
  email: EmailStr | None = Field(default=None, max_length=255)
  is_active: bool | None = None
  is_superuser: bool | None = None
  full_name: str | None = Field(default=None, max_length=255)
  password: str | None = Field(default=None, min_length=8, max_length=128)


class UserPublic(UserBase):
  id: uuid.UUID
  created_at: datetime | None = None


class UsersPublic(SQLModel):
  data: list[UserPublic]
  count: int


class Message(SQLModel):
  message: str


class Token(SQLModel):
  access_token: str
  token_type: str = "bearer"


class TokenPayload(SQLModel):
  sub: str | None = None


class NewPassword(SQLModel):
  token: str = Field(min_length=1, max_length=4096)
  new_password: str = Field(min_length=8, max_length=128)
