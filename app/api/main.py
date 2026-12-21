"""Assemble the application's endpoint routers into the shared API router."""

from fastapi import APIRouter

from .router import trip, user, auth, ye, admin, places, contribute, moderation, walking

api_router = APIRouter()
api_router.include_router(ye.router)
api_router.include_router(trip.router)
api_router.include_router(user.router)
api_router.include_router(auth.router)
api_router.include_router(admin.router)
api_router.include_router(places.router)
api_router.include_router(contribute.router)
api_router.include_router(moderation.router)
api_router.include_router(walking.router)
