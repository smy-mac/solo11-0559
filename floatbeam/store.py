import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from . import beam, coil, docking, drive, inputs, sim
from .inputs import ENDS, dump, exact, reject

TABLES = ('coil_state', 'beam_state', 'coil_ledger', 'beam_ledger', 'segments',
          'bus', 'protection', 'unloads')
SCHEMA = '''
CREATE TABLE scenes (
    scene_id TEXT PRIMARY KEY, seed_key TEXT NOT NULL UNIQUE, mode TEXT NOT NULL,
    seed TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0 CHECK(revision BETWEEN 0 AND 256)
);
CREATE TABLE frames (
    scene_id TEXT NOT NULL REFERENCES scenes, tick INTEGER NOT NULL CHECK(tick BETWEEN 0 AND 256),
    event_key TEXT, event TEXT, snapshot TEXT NOT NULL, receipt TEXT NOT NULL,
    PRIMARY KEY(scene_id, tick), UNIQUE(scene_id, event_key),
    CHECK((tick=0 AND event_key IS NULL AND event IS NULL) OR
          (tick>0 AND event_key IS NOT NULL AND event IS NOT NULL))
);
'''
SCHEMA += '\n'.join(f'''CREATE TABLE {table} (
    scene_id TEXT NOT NULL, tick INTEGER NOT NULL, entity TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(scene_id,tick,entity), FOREIGN KEY(scene_id,tick) REFERENCES frames
);''' for table in TABLES)
DOCK_SCHEMA = '''
CREATE TABLE docks (
    scene_id TEXT NOT NULL PRIMARY KEY REFERENCES scenes,
    dock_id TEXT NOT NULL UNIQUE, slip TEXT NOT NULL, plan TEXT NOT NULL,
    baseline_energy TEXT NOT NULL, open_revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open','handed_over')),
    certificate TEXT
);
CREATE TABLE dock_events (
    scene_id TEXT NOT NULL, tick INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(scene_id, tick), FOREIGN KEY(scene_id, tick) REFERENCES frames
);
'''


class Store:
    def __init__(self, path, *, fault=None, read_only=False):
        target = Path(path).resolve().as_uri() + '?mode=ro' if read_only else str(path)
        self.db = sqlite3.connect(target, uri=read_only, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.fault = fault

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    @contextmanager
    def transaction(self, write=True):
        if getattr(self, '_in_transaction', False):
            yield
            return
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        self._in_transaction = True
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        finally:
            self._in_transaction = False

    def init(self):
        with self.transaction():
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version == 2:
                return {'schema_version': 2}
            if version not in (0, 1):
                raise sqlite3.DatabaseError('unsupported schema version')
            if version == 0:
                for statement in SCHEMA.split(';'):
                    if statement.strip():
                        self.db.execute(statement)
            for statement in DOCK_SCHEMA.split(';'):
                if statement.strip():
                    self.db.execute(statement)
            self.db.execute('PRAGMA user_version=2')
        return {'schema_version': 2}

    def scene(self, scene_id):
        row = self.db.execute('SELECT * FROM scenes WHERE scene_id=?', (scene_id,)).fetchone()
        if row is None:
            reject('UNKNOWN_SCENE')
        return row

    def frame(self, scene_id, tick):
        row = self.db.execute('SELECT * FROM frames WHERE scene_id=? AND tick=?',
                              (scene_id, tick)).fetchone()
        if row is None:
            reject('UNKNOWN_TICK')
        return row

    def entities(self, table, scene_id, tick):
        rows = self.db.execute(f'SELECT entity,data FROM {table} WHERE scene_id=? AND tick=? ORDER BY entity',
                               (scene_id, tick))
        return {row['entity']: json.loads(row['data']) for row in rows}

    def seed(self, value):
        seed = inputs.seed(value)
        scene_id, key, mode = (seed[field] for field in ('scene_id', 'event_id', 'mode'))
        canonical = dump(seed)
        with self.transaction():
            old = self.db.execute('SELECT scene_id,seed FROM scenes WHERE seed_key=?', (key,)).fetchone()
            if old:
                if old['seed'] != canonical:
                    reject('IDEMPOTENCY_CONFLICT')
                return json.loads(self.frame(old['scene_id'], 0)['receipt'])
            if self.db.execute('SELECT 1 FROM scenes WHERE scene_id=?', (scene_id,)).fetchone():
                reject('SCENE_EXISTS')
            self.db.execute('INSERT INTO scenes(scene_id,seed_key,mode,seed) VALUES (?,?,?,?)',
                            (scene_id, key, mode, canonical))
            state = seed['state']
            rows, vehicle = {}, None
            if mode in ('coil', 'sim'):
                rows['coil_state'] = {end: {key: state[key][end] for key in ('I', 'H', 'hot')} for end in ENDS}
            if mode in ('beam', 'sim'):
                rows['beam_state'] = {end: {key: state[key][end] for key in ('b', 'r')} for end in ENDS}
            if mode == 'sim':
                vehicle = {key: state[key] for key in ('x', 'v', 'W', 'Q')}
                vehicle.update(state='RUNNING', count=0, qualifying_ticks=[])
            return self.save(scene_id, mode, 0, None, None, rows, vehicle, None, [], seed_key=key)

    def save(self, scene_id, mode, tick, event_key, event, rows, vehicle, before, reasons, *, seed_key=None):
        snapshot = {'vehicle': vehicle, 'coil': rows.get('coil_state'), 'beam': rows.get('beam_state'),
                    'cumulative_energy': rows.get('bus', {}).get('main', {}).get(
                        'cumulative_energy', 0 if mode in ('drive', 'sim') else None)}
        links = {table: {entity: [scene_id, tick, entity] for entity in items}
                 for table, items in rows.items()}
        receipt = dict(scene_id=scene_id, mode=mode, tick=tick, revision=tick, event_id=seed_key if tick == 0 else event_key,
                       rules_version=1, before=before, snapshot=snapshot, reasons=sorted(set(reasons)),
                       entities=links, evidence={table: items for table, items in rows.items()
                                                 if table not in ('coil_state', 'beam_state')})
        self.db.execute('INSERT INTO frames VALUES (?,?,?,?,?,?)',
                        (scene_id, tick, event_key, event, dump(snapshot), dump(receipt)))
        for table, items in rows.items():
            for entity, data in items.items():
                self.db.execute(f'INSERT INTO {table} VALUES (?,?,?,?)',
                                (scene_id, tick, entity, dump(data)))
                if self.fault:
                    self.fault(table, tick, entity)
        return json.loads(dump(receipt))

    def step(self, mode, value):
        if mode not in inputs.MODES:
            reject('INVALID_MODE')
        event = inputs.event(mode, value)
        scene_id, key, tick = (event[field] for field in ('scene_id', 'event_id', 'tick'))
        canonical = dump({'mode': mode, **event})
        with self.transaction():
            scene = self.scene(scene_id)
            if scene['mode'] != mode:
                reject('WRONG_MODE')
            old = self.db.execute('SELECT event,receipt FROM frames WHERE scene_id=? AND event_key=?',
                                  (scene_id, key)).fetchone()
            if old:
                if old['event'] != canonical:
                    reject('IDEMPOTENCY_CONFLICT')
                return json.loads(old['receipt'])
            revision = scene['revision']
            if revision != event['expected_revision'] or tick != revision + 1:
                reject('REVISION_CONFLICT')
            previous = self.frame(scene_id, revision)
            before = json.loads(previous['snapshot'])
            rows, vehicle, reasons = self.calculate(mode, event, before, scene)
            dock_record = self._enforce_dock(scene_id, tick, event, before, rows) if mode == 'sim' else None
            receipt = self.save(scene_id, mode, tick, key, canonical, rows, vehicle, before, reasons)
            if dock_record is not None:
                self.db.execute('INSERT INTO dock_events VALUES (?,?,?)',
                                (scene_id, tick, dump(dock_record['record'])))
                if dock_record.get('certificate'):
                    self.db.execute('UPDATE docks SET status=?, certificate=? WHERE scene_id=?',
                                    ('handed_over', dump(dock_record['certificate']), scene_id))
            self.db.execute('UPDATE scenes SET revision=? WHERE scene_id=?', (tick, scene_id))
            return receipt

    # ---------------------------------------------------------------- 靠台单

    def _dock_row(self, scene_id):
        return self.db.execute('SELECT * FROM docks WHERE scene_id=?', (scene_id,)).fetchone()

    def open_dock(self, value):
        spec = docking.parse_open(value)
        scene_id = spec['scene_id']
        with self.transaction():
            scene = self.scene(scene_id)
            if scene['mode'] != 'sim':
                reject('WRONG_MODE')
            if self._dock_row(scene_id) is not None:
                reject('DOCKING_EXISTS')
            seed = json.loads(scene['seed'])
            frame = self.frame(scene_id, scene['revision'])
            snapshot = json.loads(frame['snapshot'])
            if snapshot['vehicle']['state'] != 'RUNNING':
                reject('ACTION_NOT_ALLOWED')
            profile = docking.profile_of(seed)
            baseline = exact(snapshot['cumulative_energy'] or 0)
            slip, policies = docking.open_slip(spec, snapshot, profile, baseline)
            stored = {key: slip[key] for key in ('scene_id', 'dock_id', 'line', 'energy_budget',
                                                 'a', 'U', 'P', 'beats', 'tracks')}
            self.db.execute(
                'INSERT INTO docks VALUES (?,?,?,?,?,?,?,?)',
                (scene_id, slip['dock_id'], dump(stored), dump(policies), dump(baseline),
                 scene['revision'], 'open', None))
            return self._dock_view(scene_id)

    def query_dock(self, scene_id):
        with self.transaction(write=False):
            row = self._dock_row(self.scene(scene_id)['scene_id'])
            if row is None:
                reject('DOCKING_NOT_FOUND')
            view = self._dock_view(row['scene_id'])
            if row['status'] == 'handed_over':
                view['certificate'] = json.loads(row['certificate'])
                return view
            slip = self._hydrate_slip(row)
            revision = self.scene(scene_id)['revision']
            history = self._dock_history(scene_id)
            view['posted_ticks'] = len(history)
            view['revision'] = revision
            view['history'] = history
            state = docking.snapshot_state(json.loads(self.frame(scene_id, revision)['snapshot']))
            tick = revision - slip['_open_revision'] + 1
            if tick <= len(slip['beats']):
                reveals_history = tuple(item['reveal'] for item in history)
                compatible = [track for track in slip['tracks']
                              if tuple(track['reveals'][:tick - 1]) == reveals_history]
                view['possible_reveals'] = sorted({track['reveals'][tick - 1] for track in compatible})
                view['continuation'] = {}
                for reveal in view['possible_reveals']:
                    view['continuation'][reveal] = docking.continuation(
                        slip, state, tick, reveal, reveals_history)
            remaining = self._remaining_policies(slip, history)
            view['policies'] = remaining
            view['latest_handover_tick'] = max(
                policy['guarantee']['handover_tick'] for policy in remaining)
            view['max_energy'] = max(policy['guarantee']['energy'] for policy in remaining)
            view['recommended'] = remaining[0]
            return view

    def dock_step(self, value):
        request = docking.parse_step(value)
        with self.transaction():
            row = self._dock_row(request['scene_id'])
            if row is None:
                reject('DOCKING_NOT_FOUND')
            if row['status'] != 'open':
                reject('DOCKING_CLOSED')
            slip = self._hydrate_slip(row)
            event = self._dock_event(slip, request)
            return self.step('sim', event)

    def _dock_event(self, slip, request):
        scene_id, tick = request['scene_id'], request['tick']
        return {'scene_id': scene_id, 'event_id': request['event_id'], 'tick': tick,
                'expected_revision': request['expected_revision'],
                'payload': {'action': 'RUN', 'a': slip['a'], 'U': dict(slip['U']),
                            'D': request['D'], 'P': slip['P'],
                            'available': dict(docking.REVEALS[request['reveal']])}}

    def _enforce_dock(self, scene_id, tick, event, before, rows):
        row = self._dock_row(scene_id)
        if row is None or row['status'] != 'open':
            return None
        slip = self._hydrate_slip(row)
        open_revision = slip['_open_revision']
        depth = len(slip['beats'])
        index = tick - open_revision - 1
        if not 0 <= index < depth:
            reject('DOCKING_BREACH')
        payload = event['payload']
        if payload['action'] != 'RUN' or payload['a'] != slip['a'] or payload['U'] != slip['U'] \
                or payload['P'] != slip['P']:
            reject('DOCKING_BREACH')
        reveal_name = self._reveal_name(payload['available'])
        if reveal_name is None:
            reject('DOCKING_BREACH')
        history = self._dock_history(scene_id)
        gear = payload['D']
        if gear not in slip['beats'][index]:
            reject('DOCKING_BREACH')
        compatible = [track for track in slip['tracks']
                      if tuple(track['reveals'][:index]) == tuple(item['reveal'] for item in history)]
        if not any(track['reveals'][index] == reveal_name for track in compatible):
            reject('DOCKING_BREACH')
        state = docking.snapshot_state(self._snapshot_after(rows, before))
        choices = docking.continuation(slip, docking.snapshot_state(before), index + 1,
                                       reveal_name, tuple(item['reveal'] for item in history))
        selected = next((item for item in choices if item['D'] == gear), None)
        if selected is None or not selected['feasible']:
            reject('DOCKING_NO_CONTINUATION')
        bus = rows['bus']['main']
        record = {'tick': tick, 'reveal': reveal_name, 'D': gear,
                  'event_id': event['event_id'],
                  'x': state['vehicle']['x'], 'v': state['vehicle']['v'],
                  'energy': bus['energy'],
                  'cumulative_energy': state['cum'] - slip['_baseline'],
                  'docking_status': 'in_progress'}
        result = {'record': record}
        if index == depth - 1:
            entry = docking.snapshot_state(before)
            evidence = {'D': gear, 'Q': bus['Q'], 'energy': bus['energy']}
            # 进、收拍都必须在刻线零速，且收拍两端残振绝对值 ≤ 1/4
            if (entry['vehicle']['x'] != slip['line'] or entry['vehicle']['v'] != 0
                    or not docking.inspection_ok(slip, state, evidence)):
                reject('DOCKING_NO_CONTINUATION')
            record['docking_status'] = 'handed_over'
            result['certificate'] = {'scene_id': scene_id, 'dock_id': slip['dock_id'],
                                     'handover_tick': tick, 'event_id': event['event_id'],
                                     'line': slip['line'],
                                     'energy_used': state['cum'] - slip['_baseline'],
                                     'vibration': {end: state['beam'][end]['r'] for end in ENDS}}
        return result

    @staticmethod
    def _reveal_name(available):
        for name, pair in docking.REVEALS.items():
            if available == pair:
                return name
        return None

    @staticmethod
    def _snapshot_after(rows, before):
        vehicle = rows['protection']['vehicle']['after']
        return {'vehicle': vehicle,
                'coil': rows['coil_state'], 'beam': rows['beam_state'],
                'cumulative_energy': rows['bus']['main']['cumulative_energy']}

    def _dock_history(self, scene_id):
        records = self.db.execute(
            'SELECT data FROM dock_events WHERE scene_id=? ORDER BY tick', (scene_id,)).fetchall()
        return [json.loads(row['data']) for row in records]

    def _hydrate_slip(self, row):
        slip = json.loads(row['slip'])
        seed = json.loads(self.scene(row['scene_id'])['seed'])
        slip['_profile'] = docking.profile_of(seed)
        slip['_baseline'] = exact(row['baseline_energy'])
        slip['_open_revision'] = row['open_revision']
        return slip

    def _remaining_policies(self, slip, history):
        depth = len(history)
        if depth == 0:
            return json.loads(self._dock_row(slip['scene_id'])['plan'])
        state = docking.snapshot_state(
            json.loads(self.frame(slip['scene_id'], slip['_open_revision'] + depth)['snapshot']))
        reveals_history = tuple(item['reveal'] for item in history)
        compatible = [track for track in slip['tracks']
                      if tuple(track['reveals'][:depth]) == reveals_history]
        tail = dict(slip)
        tail['beats'] = slip['beats'][depth:]
        tail['tracks'] = [{'track_id': item['track_id'], 'reveals': item['reveals'][depth:]}
                          for item in compatible]
        return docking.plan(tail, state)

    def _dock_view(self, scene_id):
        row = self._dock_row(scene_id)
        slip = json.loads(row['slip'])
        return {'ok': True, 'scene_id': scene_id, 'dock_id': row['dock_id'],
                'status': row['status'], 'slip': slip,
                'principle': 'earliest_handover_then_energy'}


    def calculate(self, mode, event, before, scene):
        scene_id, revision = scene['scene_id'], scene['revision']
        payload, tick = event['payload'], event['tick']
        rows, reasons, vehicle = {}, [], None
        if mode in ('coil', 'sim'):
            magnets = self.entities('coil_state', scene_id, revision)
            for item in magnets.values():
                item.update(I=exact(item['I']), H=exact(item['H']))
        if mode in ('beam', 'sim'):
            nodes = self.entities('beam_state', scene_id, revision)
            for item in nodes.values():
                item.update(b=exact(item['b']), r=exact(item['r']))
            raw_profile = json.loads(scene['seed'])['state']['profile']
            profile = {cell: {key: exact(value) for key, value in ends.items()}
                       for cell, ends in raw_profile.items()}
        if mode in ('drive', 'sim'):
            prior_bus = self.entities('bus', scene_id, revision)
            cumulative = prior_bus.get('main', {}).get('cumulative_energy', 0)
        if mode == 'coil':
            rows['coil_state'], rows['coil_ledger'] = coil.step(magnets, payload['g'], payload['L'], payload['U'])
        elif mode == 'beam':
            rows['beam_state'], rows['beam_ledger'] = beam.step(nodes, profile, **payload)
        elif mode == 'drive':
            rows['segments'], bus = drive.step(**payload, cumulative=cumulative)
            rows['bus'] = {'main': bus}
        else:
            prior = (self.entities('protection', scene_id, revision)['vehicle']['after']
                     if revision else before['vehicle'])
            (rows['coil_state'], rows['beam_state'], rows['coil_ledger'], rows['beam_ledger'],
             rows['segments'], bus, protection) = sim.step(prior, magnets, nodes, profile, payload, tick, cumulative)
            rows['bus'] = {'main': bus}
            rows['protection'] = {'vehicle': protection}
            vehicle = protection['after']
            if protection['action'] == 'UNLOAD':
                rows['unloads'] = {'vehicle': {'W_before': prior['W'], 'W_after': vehicle['W']}}
            reasons.extend(protection['reasons'])
        for table in ('coil_ledger', 'bus'):
            for item in rows.get(table, {}).values():
                reasons.extend(item['reasons'])
        if any(row['contact'] for row in rows.get('beam_ledger', {}).values()):
            reasons.append('CONTACT')
        return rows, vehicle, reasons

    def show(self, scene_id, tick=None):
        with self.transaction(write=False):
            scene = self.scene(scene_id)
            tick = scene['revision'] if tick is None else tick
            frame = self.frame(scene_id, tick)
            return dict(scene_id=scene_id, mode=scene['mode'], revision=scene['revision'], tick=tick,
                        seed=json.loads(scene['seed']), event=json.loads(frame['event']) if tick else None,
                        snapshot=json.loads(frame['snapshot']), receipt=json.loads(frame['receipt']),
                        records={table: self.entities(table, scene_id, tick) for table in TABLES})
