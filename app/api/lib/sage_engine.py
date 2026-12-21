"""Load revisioned transit graphs, select cheapest or fastest services, and cache route geometry."""

from collections import OrderedDict, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import logging
import math
from threading import RLock
from types import MappingProxyType
import uuid

from sqlmodel import select, Session
from sqlalchemy.orm import selectinload

from app.models import Stops, Route, GraphRevision, WalkingSegment
from app.schemas import OptimizerWeight, CachedRoute, CachedStop, CachedWalkingSegment
from app.api.lib.geometry import haversine
from app.api.lib.osm_engine import initialize_road_graph, reset_road_graph, route_coordinates, OutsideCoverage, RoutingUnavailable

from app.api.lib.transit_search import edge_identity, shortest_edges
from app.services.walking import cached_walking


class SageGraph:
  """A directed graph whose path reconstruction retains the chosen service."""

  def __init__(
    self, vertices: Mapping[uuid.UUID, CachedStop],
    edges: Mapping[uuid.UUID, Sequence[CachedRoute | CachedWalkingSegment]],
  ):
    """Copy stops and outgoing services into read-only graph mappings."""
    self.vertices = MappingProxyType(dict(vertices))
    self.edges = MappingProxyType({key: tuple(sorted(routes, key=edge_identity)) for key, routes in edges.items()})

  def shortest_routes(self, start, destination, weight, heuristic=None):
    """Find a directed sequence of paid rides and reviewed walks."""
    return shortest_edges(self, start, destination, weight, heuristic)


@dataclass(frozen=True)
class RoutingSnapshot:
  revision: int
  routes: Mapping[uuid.UUID, CachedRoute]
  graph: SageGraph
  walking_segments: Mapping[uuid.UUID, CachedWalkingSegment] = field(default_factory=lambda: MappingProxyType({}))

  @property
  def stops(self) -> Mapping[uuid.UUID, CachedStop]:
    """Return the immutable stops owned by this snapshot's graph."""
    return self.graph.vertices


@dataclass(frozen=True)
class RouteGeometry:
  coordinates: tuple[tuple[float, float], ...]
  distance: float
  source: str

  @property
  def estimated(self) -> bool:
    """Indicate whether geometry differs from an unqualified road path."""
    return self.source not in {"road", "reviewed_walking"}


def bump_graph_revision(session: Session) -> None:
  """Publish graph changes in the same transaction as the changed records."""
  dialect = session.get_bind().dialect.name
  if dialect == "postgresql":
    from sqlalchemy.dialects.postgresql import insert
  elif dialect == "sqlite":
    from sqlalchemy.dialects.sqlite import insert
  else:
    raise ValueError("Graph revision updates require PostgreSQL or SQLite")
  
  table = GraphRevision.__table__
  statement = insert(table).values(id=1, version=1)
  statement = statement.on_conflict_do_update(index_elements=[table.c.id], set_={"version": table.c.version + 1})
  session.execute(statement)


class Loader:
  """Swap complete immutable graph snapshots; compute geometry only on demand."""

  def __init__(self):
    """Initialize an empty transit snapshot, synchronization lock, and geometry cache."""
    self._snapshot = RoutingSnapshot(-1, MappingProxyType({}), SageGraph({}, {}))
    self._lock = RLock()
    self._geometry_cache = OrderedDict()

  def _revision(self, session: Session) -> int:
    """Read the database graph revision, treating a missing row as revision zero."""
    return session.exec(select(GraphRevision.version).where(GraphRevision.id == 1)).first() or 0

  def _build(self, session: Session, revision: int) -> RoutingSnapshot:
    """Publish rides and walks in one complete snapshot, retaining every alternative."""
    stops = self._active_stops(session)
    routes, walks = self._ride_edges(session, stops), self._walking_edges(session, stops)
    adjacency = defaultdict(list)
    for edge in (*routes.values(), *walks.values()):
      adjacency[edge.start].append(edge)
    return RoutingSnapshot(
      revision, MappingProxyType(routes), SageGraph(stops, adjacency), MappingProxyType(walks),
    )

  def _active_stops(self, session):
    """Detach active platform values from ORM objects before publishing."""
    query = select(Stops).where(Stops.is_active).execution_options(populate_existing=True)
    return {
      stop.id: CachedStop(
        id=stop.id, name=stop.name, latitude=stop.latitude, longitude=stop.longitude,
        opposite=stop.opposite, city=stop.city, country=stop.country,
      ) for stop in session.exec(query)
    }

  def _ride_edges(self, session, stops):
    """Keep each directed paid ride by its service UUID, not its endpoint pair."""
    routes = {}
    query = select(Route).where(Route.is_active).options(selectinload(Route.transport_modes))
    for route in session.exec(query.execution_options(populate_existing=True)):
      if route.start not in stops or route.end not in stops:
        logging.warning("Ignoring active route %s with inactive endpoints", route.id)
        continue
      invalid = (
        route.start == route.end or not math.isfinite(route.time) or route.time <= 0
        or not math.isfinite(route.price) or route.price < 0
      )
      if invalid:
        logging.warning("Ignoring route %s with invalid costs or endpoints", route.id)
        continue
      routes[route.id] = CachedRoute(
        id=route.id, start=route.start, end=route.end, time=route.time, price=float(route.price),
        transport_modes=tuple(mode.name for mode in route.transport_modes),
      )
    return routes

  def _walking_edges(self, session, stops):
    """Load verified active paths without replacing any ride with the same endpoints."""
    walks = {}
    query = select(WalkingSegment).where(WalkingSegment.is_active)
    for segment in session.exec(query.execution_options(populate_existing=True)):
      if segment.from_stop_id not in stops or segment.to_stop_id not in stops:
        continue
      try:
        walks[segment.id] = cached_walking(segment, stops)
      except (ValueError, TypeError, KeyError):
        logging.warning("Ignoring invalid walking segment %s", segment.id)
    return walks

  def snapshot(self, session: Session | None=None) -> RoutingSnapshot:
    """Return the published snapshot, refreshing if a supplied session detects changes."""
    if session is None:
      return self._snapshot
    revision = self._revision(session)
    if revision == self._snapshot.revision:
      return self._snapshot
    return self.refresh(session)

  def ensure_current(self, session: Session) -> RoutingSnapshot:
    """Return a snapshot checked against the current database graph revision."""
    return self.snapshot(session)

  def refresh(self, session: Session) -> RoutingSnapshot:
    """Publish a complete snapshot after confirming its database revision stayed stable."""
    with self._lock:
      # Queued readers should reuse a revision already built by another thread.
      for _ in range(3):
        revision = self._revision(session)
        if revision == self._snapshot.revision:
          return self._snapshot
        snapshot = self._build(session, revision)
        if self._revision(session) == revision:
          self._snapshot = snapshot
          return snapshot
      raise RoutingUnavailable("Transit data changed while loading; retry the request")

  def get_route_geometry(
    self, route: CachedRoute | CachedWalkingSegment | uuid.UUID,
    snapshot: RoutingSnapshot | None=None,
  ) -> RouteGeometry:
    """Cache service geometry with physical distance and an explicit approximation source."""
    snapshot = snapshot or self._snapshot
    if isinstance(route, CachedWalkingSegment):
      coords = tuple((lat, lon) for lon, lat in route.geometry)
      return RouteGeometry(coords, route.distance, "reviewed_walking")
    if isinstance(route, uuid.UUID):
      route = snapshot.routes[route]
    start, stop = snapshot.stops[route.start], snapshot.stops[route.end]
    key = (snapshot.revision, route.id, start.get_coords(), stop.get_coords(), route.transport_modes)
    with self._lock:
      cached = self._geometry_cache.get(key)
      if cached is not None:
        self._geometry_cache.move_to_end(key)
        return cached
      
    geometry = None
    modes = {mode.casefold() for mode in route.transport_modes}
    if modes & {"car", "bus", "taxi", "minibus", "motorcycle", "tricycle"}:
      try:
        journey = route_coordinates(start.get_coords(), stop.get_coords())
        if journey is not None:
          source = "road" if modes <= {"car", "taxi"} and journey.connector_distance < 0.01 and not journey.estimated else "road_approximation"
          geometry = RouteGeometry(journey.coordinates, journey.distance, source)
      except (OutsideCoverage, RoutingUnavailable):
        pass
    if geometry is None:
      coords = (start.get_coords(), stop.get_coords())
      return RouteGeometry(coords, haversine(*coords), "straight_line_estimate")

    with self._lock:
      self._geometry_cache[key] = geometry
      self._geometry_cache.move_to_end(key)
      while len(self._geometry_cache) > 10000:
        self._geometry_cache.popitem(last=False)
    return geometry


loader = Loader()


def initialize_routing(session: Session | None=None) -> RoutingSnapshot:
  """Initialize car and walking road graphs and load the active transit snapshot."""
  initialize_road_graph()
  initialize_road_graph(mode="walk")
  if session is not None:
    return loader.refresh(session)
  from app.core.db import engine
  with Session(engine) as startup_session:
    return loader.refresh(startup_session)


def reset_routing() -> None:
  """Clear process caches during shutdown or isolated tests."""
  with loader._lock:
    loader._snapshot = RoutingSnapshot(-1, MappingProxyType({}), SageGraph({}, {}))
    loader._geometry_cache.clear()
  reset_road_graph()
