import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from . import beam, coil, drive, inputs, sim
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

LINE_SCHEMA = '''
CREATE TABLE IF NOT EXISTS lines (
    line_id TEXT PRIMARY KEY,
    application TEXT NOT NULL,
    report TEXT NOT NULL,
    chosen_center TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scene_lines (
    scene_id TEXT PRIMARY KEY REFERENCES scenes(scene_id),
    line_id TEXT NOT NULL REFERENCES lines(line_id),
    start_x TEXT NOT NULL,
    interval_lo TEXT NOT NULL,
    interval_hi TEXT NOT NULL,
    sheet TEXT NOT NULL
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
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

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
            # v1 库平滑升级：仅追加核区间/标线两张表。
            for statement in LINE_SCHEMA.split(';'):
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
            binding = self.db.execute(
                'SELECT sheet FROM scene_lines WHERE scene_id=?', (scene_id,)).fetchone()
            if binding is not None:
                approved_sheet = json.loads(binding['sheet'])
                if tick <= len(approved_sheet) and dump(event['payload']) != dump(
                        approved_sheet[tick - 1]):
                    reject('LINE_SHEET_MISMATCH',
                           'lined scene: approved ticks must be submitted per the saved sheet')
            previous = self.frame(scene_id, revision)
            before = json.loads(previous['snapshot'])
            rows, vehicle, reasons = self.calculate(mode, event, before, scene)
            receipt = self.save(scene_id, mode, tick, key, canonical, rows, vehicle, before, reasons)
            self.db.execute('UPDATE scenes SET revision=? WHERE scene_id=?', (tick, scene_id))
            return receipt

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
            binding = self.db.execute(
                'SELECT sl.line_id, sl.start_x, sl.interval_lo, sl.interval_hi, '
                'l.chosen_center FROM scene_lines sl JOIN lines l ON l.line_id=sl.line_id '
                'WHERE sl.scene_id=?', (scene_id,)).fetchone()
            line = dict(binding) if binding is not None else None
            return dict(scene_id=scene_id, mode=scene['mode'], revision=scene['revision'], tick=tick,
                        seed=json.loads(scene['seed']), event=json.loads(frame['event']) if tick else None,
                        snapshot=json.loads(frame['snapshot']), receipt=json.loads(frame['receipt']),
                        line=line,
                        records={table: self.entities(table, scene_id, tick) for table in TABLES})
