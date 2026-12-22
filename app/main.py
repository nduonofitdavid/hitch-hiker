"""Create the FastAPI app, manage routing startup, and expose health checks."""

import asyncio
from contextlib import asynccontextmanager
import logging
from time import perf_counter
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool
from sqlmodel import Session
from sqlalchemy import text
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from typing import Callable

from app.core.config import settings, Settings
from app.core.rlimiter import limiter
from app.api.main import api_router
from app.api.lib.sage_engine import initialize_routing, reset_routing, loader
from app.core.db import engine

logger = logging.getLogger(__name__)

async def initialize_routing_data_bg(app: FastAPI, settings: Settings, initialize_func: Callable[[], None]):
  """Download and initialize graph in the background"""
  try:
    await run_in_threadpool(settings.ensure_data_files)
    await run_in_threadpool(initialize_func)
    app.state.routing_ready = True
    app.state.routing_error = None
    logger.info("Routing initialized with %d active stops", len(loader.snapshot().stops))
  except Exception as exc:
    app.state.routing_ready = False
    app.state.routing_error = type(exc).__name__
    logger.exception("Routing initialization failed!")


@asynccontextmanager
async def lifespan(app: FastAPI):
  """Initialize routing at startup and release graphs and database connections on exit."""
  app.state.routing_ready = False
  app.state.routing_error = None
  app.state.routing_initialization_task = None
  
  initialization_task: asyncio.Task[None] | None = None
  try:
    if settings.ROUTING_STARTUP_ENABLED:
      initialization_task = asyncio.create_task(initialize_routing_data_bg(app, settings, initialize_routing), name="routing-initialization")
      app.state.routing_initialization_task = initialization_task
    yield
  finally:
    app.state.routing_ready = False
    if initialization_task is not None:
      try: await initialization_task
      except asyncio.CancelledError: logging.warning("Routing initialization task was cancelled")
    
    app.state.routing_ready = False
    try: reset_routing()
    finally: engine.dispose()


app = FastAPI(title=settings.PROJECT_NAME, lifespan=lifespan)
app.state.limiter = limiter
app.add_middleware(
  CORSMiddleware,
  allow_origins=[settings.FRONTEND_HOST],
  allow_credentials=True,
  allow_methods=["*"],
  allow_headers=["*"],
)
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.include_router(api_router, prefix=settings.API_V1_STR)


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
  """Report field errors without echoing passwords, tokens or submitted values."""
  errors = [{key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()]
  return JSONResponse(status_code=422, content={"detail": errors})


@app.middleware("http")
async def log_request(request, call_next):
  """Log response status and duration using route templates that omit request values."""
  started = perf_counter()
  response = await call_next(request)
  response.headers["X-Content-Type-Options"] = "nosniff"
  response.headers["Referrer-Policy"] = "no-referrer"
  if request.url.path.startswith(settings.API_V1_STR + "/"):
    response.headers["Cache-Control"] = "no-store"
  route = request.scope.get("route")
  # Log route templates, excluding tokens, email path values and query strings.
  logger.info("%s %s status=%d duration_ms=%.1f", request.method, getattr(route, "path", "unmatched"), response.status_code, (perf_counter() - started) * 1000)
  return response


@app.get("/health/live", include_in_schema=False)
def liveness():
  """Report that the HTTP process can respond without checking external services."""
  return {"status": "ok"}


@app.get("/health/ready", include_in_schema=False)
def readiness():
  """Report readiness only when routing is initialized and database checks succeed."""
  if not getattr(app.state, "routing_ready", False):
    return JSONResponse(status_code=503, content={"status": "unavailable", "routing_error": getattr(app.state, "routing_error", None)})
  try:
    with Session(engine) as session:
      session.execute(text("SELECT 1"))
      loader.ensure_current(session)
  except Exception as exc:
    logger.warning("Readiness failed (%s)", type(exc).__name__)
    return JSONResponse(status_code=503, content={"status": "unavailable"})
  return {"status": "ok"}
