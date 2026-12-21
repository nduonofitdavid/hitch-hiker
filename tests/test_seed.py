"""Test seed validation, repeatable transit imports, and atomic failure recovery."""

import json

import pytest
from sqlmodel import select

from app.core.db import add_nodes
from app.models import City, Country, GraphRevision, Route, Stops, TransportMode


def seed_files(tmp_path, *, price=100):
  """Write a two-stop seed dataset with a configurable bidirectional fare."""
  stops = tmp_path / 'stops.json'
  routes = tmp_path / 'routes.json'
  stops.write_text(json.dumps([
    {'id': 1, 'name': 'First stop', 'latitude': 9.0, 'longitude': 7.0},
    {'id': 2, 'name': 'Second stop', 'latitude': 9.1, 'longitude': 7.1},
  ]))
  routes.write_text(json.dumps([
    {'start': 1, 'end': 2, 'price': price, 'time': 10, 'bi_directional': True},
  ]))
  return str(stops), str(routes)


def test_seed_is_repeatable_and_only_revises_changed_graph(session, tmp_path):
  """Verify repeated imports reuse records without advancing the graph revision."""
  stops, routes = seed_files(tmp_path, price=0)
  add_nodes(session, stops, routes)
  
  assert len(session.exec(select(Stops)).all()) == 2
  assert len(session.exec(select(Route)).all()) == 2
  assert session.get(GraphRevision, 1).version == 1
  
  session.rollback()
  add_nodes(session, stops, routes)
  
  assert len(session.exec(select(Country)).all()) == 1
  assert len(session.exec(select(City)).all()) == 1
  assert len(session.exec(select(TransportMode)).all()) == 1
  assert len(session.exec(select(Route)).all()) == 2
  assert session.get(GraphRevision, 1).version == 1


def test_seed_conflict_rolls_back_every_record_and_can_be_retried(session, tmp_path):
  """Verify a conflicting import rolls back and succeeds after the conflict is fixed."""
  country = Country(name='Nigeria')
  
  session.add(country)
  session.flush()
  
  city = City(name='Abuja', country=country.id)
  
  session.add(city)
  session.flush()
  session.add(Stops(name='Different stop name', latitude=9.1, longitude=7.1, city=city.id, country=country.id))
  session.commit()
  
  stops, routes = seed_files(tmp_path)
  with pytest.raises(ValueError, match='Name conflicts'):
    add_nodes(session, stops, routes)
  
  assert len(session.exec(select(Stops)).all()) == 1
  assert not session.exec(select(TransportMode)).all()
  assert not session.exec(select(Route)).all()
  assert session.get(GraphRevision, 1) is None
  
  stored = session.exec(select(Stops)).one()
  stored.name = 'Second stop'
  
  session.add(stored)
  session.commit()
  
  add_nodes(session, stops, routes)
  assert len(session.exec(select(Stops)).all()) == 2
  assert len(session.exec(select(Route)).all()) == 2


@pytest.mark.parametrize('price', [-1, 0.001, float('nan'), float('inf'), 1e12])
def test_invalid_seed_money_does_not_create_partial_data(session, tmp_path, price):
  """Verify invalid fares are rejected before any seed records are created."""
  stops, routes = seed_files(tmp_path, price=price)
  with pytest.raises(ValueError):
    add_nodes(session, stops, routes)
  assert not session.exec(select(Country)).all()


def test_invalid_endpoint_does_not_create_partial_data(session, tmp_path):
  """Verify unknown route endpoints cannot produce a partial seed import."""
  stops, routes = seed_files(tmp_path)
  data = json.loads(open(routes).read())
  data[0]['end'] = 99
  
  with open(routes, 'w') as stream:
    json.dump(data, stream)
  with pytest.raises(ValueError, match='endpoint'):
    add_nodes(session, stops, routes)
  assert not session.exec(select(Country)).all()


def test_duplicate_stop_names_at_distinct_locations_are_repeatable(session, tmp_path):
  """Verify distinct stop locations can share names across repeated imports."""
  stops, routes = seed_files(tmp_path)
  
  with open(stops) as stream:
    data = json.load(stream)
  data[1]['name'] = data[0]['name']
  with open(stops, 'w') as stream:
    json.dump(data, stream)
  
  add_nodes(session, stops, routes)
  add_nodes(session, stops, routes)
  assert len(session.exec(select(Stops)).all()) == 2
  assert len(session.exec(select(Route)).all()) == 2


@pytest.mark.parametrize('duration', [0, 1e308, float('inf'), float('nan')])
def test_invalid_seed_duration_does_not_create_partial_data(session, tmp_path, duration):
  """Verify invalid durations are rejected before any seed records are created."""
  stops, routes = seed_files(tmp_path)
  
  with open(routes) as stream:
    data = json.load(stream)
  data[0]['time'] = duration
  with open(routes, 'w') as stream:
    json.dump(data, stream)
  with pytest.raises(ValueError):
    add_nodes(session, stops, routes)
  
  assert not session.exec(select(Country)).all()


@pytest.mark.parametrize(('filename', 'field', 'value'), [
  ('stops', 'id', True),
  ('stops', 'latitude', True),
  ('stops', 'latitude', '9.0'),
  ('stops', 'longitude', float('nan')),
  ('routes', 'start', True),
  ('routes', 'price', True),
  ('routes', 'price', '100'),
  ('routes', 'time', False),
  ('routes', 'bi_directional', 1),
  ('routes', 'bi_directional', 'true'),
])
def test_seed_parser_keeps_strict_types_and_rejects_coercion(session, tmp_path, filename, field, value):
  """Verify seed parsing rejects booleans and strings where numeric types are required."""
  stops, routes = seed_files(tmp_path)
  path = stops if filename == 'stops' else routes
  
  with open(path) as stream:
    data = json.load(stream)
  data[0][field] = value
  with open(path, 'w') as stream:
    json.dump(data, stream)
  with pytest.raises(ValueError):
    add_nodes(session, stops, routes)
  assert not session.exec(select(Country)).all()


def test_seed_reuses_parallel_car_route_and_ignores_other_modes(session, tmp_path):
  """Verify existing non-Car services do not block Car imports or repeat runs."""
  stops, routes = seed_files(tmp_path)
  add_nodes(session, stops, routes)
  forward = session.exec(select(Route)).first()
  bus = TransportMode(name='Bus')
  parallel = Route(start=forward.start, end=forward.end, price=50, time=5, transport_modes=[bus])
  
  session.add(parallel)
  session.commit()
  
  add_nodes(session, stops, routes)
  assert len(session.exec(select(Route)).all()) == 3
  session.rollback()
  
  with open(routes) as stream:
    data = json.load(stream)
  data[0]['price'] = 50
  data[0]['time'] = 5
  with open(routes, 'w') as stream:
    json.dump(data, stream)
  with pytest.raises(ValueError, match='existing Car route'):
    add_nodes(session, stops, routes)
  assert len(session.exec(select(Route)).all()) == 3


def test_seed_deduplicates_matching_directed_routes_and_rejects_conflicts(session, tmp_path):
  """Verify repeated directed entries collapse only when their fare and duration agree."""
  stops, routes = seed_files(tmp_path)
  
  with open(routes) as stream:
    data = json.load(stream)
  data.append({'start': 2, 'end': 1, 'price': 100, 'time': 10, 'bi_directional': False})
  with open(routes, 'w') as stream:
    json.dump(data, stream)
  
  add_nodes(session, stops, routes)
  assert len(session.exec(select(Route)).all()) == 2
  session.rollback()
  data[1]['price'] = 101
  
  with open(routes, 'w') as stream:
    json.dump(data, stream)
  with pytest.raises(ValueError, match='Conflicting fares or times'):
    add_nodes(session, stops, routes)
  assert len(session.exec(select(Route)).all()) == 2


@pytest.mark.parametrize('duplicate', ['id', 'coordinates'])
def test_seed_rejects_duplicate_stop_identity_before_writing(session, tmp_path, duplicate):
  """Verify duplicate IDs or coordinates never create partial seed records."""
  stops, routes = seed_files(tmp_path)
  with open(stops) as stream:
    data = json.load(stream)
  
  if duplicate == 'id':
    data[1]['id'] = data[0]['id']
  else:
    for field in ('latitude', 'longitude'):
      data[1][field] = data[0][field]
  
  with open(stops, 'w') as stream:
    json.dump(data, stream)
  with pytest.raises(ValueError):
    add_nodes(session, stops, routes)
  assert not session.exec(select(Country)).all()


def test_initialization_downloads_only_when_explicitly_requested(monkeypatch):
  """Verify initialization downloads data only when the CLI requests provisioning."""
  from app import initial_data
  calls = []


  class FakeSession:
    def __init__(self, engine):
      """Accept an unused engine in the initialization test's session stub."""
      pass

    def __enter__(self):
      """Return the stub session without opening a database connection."""
      return self

    def __exit__(self, *args):
      """Exit the stub session without suppressing exceptions."""
      return False


  monkeypatch.setattr(initial_data, 'Session', FakeSession)
  monkeypatch.setattr(initial_data, 'init_db', lambda session: calls.append('admin'))
  monkeypatch.setattr(initial_data, 'add_nodes', lambda *args, **kwargs: calls.append('seed'))
  monkeypatch.setattr(type(initial_data.settings), 'ensure_data_files', lambda self, **kwargs: calls.append(('download', kwargs)))
  initial_data.init()
  assert calls == ['admin']
  calls.clear()
  initial_data.main(['--download-data', '--seed-transit'])
  assert calls == [('download', {'include_seed': True}), 'admin', 'seed']
