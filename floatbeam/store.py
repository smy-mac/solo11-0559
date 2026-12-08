import json
import sqlite3
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from . import beam, coil, drive, inputs, sim, winding_bank
from .inputs import ENDS, dump, exact, reject

TABLES = ('coil_state', 'beam_state', 'coil_ledger', 'beam_ledger', 'segments',
          'bus', 'protection', 'unloads', 'winding_ledger')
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
CREATE TABLE orders (
    scene_id TEXT NOT NULL REFERENCES scenes, order_key TEXT NOT NULL,
    receipt TEXT NOT NULL, PRIMARY KEY(scene_id, order_key)
);
'''
SCHEMA += '\n'.join(f'''CREATE TABLE {table} (
    scene_id TEXT NOT NULL, tick INTEGER NOT NULL, entity TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(scene_id,tick,entity), FOREIGN KEY(scene_id,tick) REFERENCES frames
);''' for table in TABLES)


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
            if version == 1:
                self._migrate_winding_bank()
                return {'schema_version': 1}
            if version != 0:
                raise sqlite3.DatabaseError('unsupported schema version')
            for statement in SCHEMA.split(';'):
                if statement.strip():
                    self.db.execute(statement)
            self.db.execute('PRAGMA user_version=1')
        return {'schema_version': 1}

    def _migrate_winding_bank(self):
        """旧版 v1 库没有绕组账表，按需补建，已存在则不动。"""
        existing = {row['name'] for row in
                    self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'orders' not in existing:
            self.db.execute('''CREATE TABLE orders (
                scene_id TEXT NOT NULL REFERENCES scenes, order_key TEXT NOT NULL,
                receipt TEXT NOT NULL, PRIMARY KEY(scene_id, order_key))''')
        if 'winding_ledger' not in existing:
            self.db.execute('''CREATE TABLE winding_ledger (
                scene_id TEXT NOT NULL, tick INTEGER NOT NULL, entity TEXT NOT NULL,
                data TEXT NOT NULL, PRIMARY KEY(scene_id,tick,entity),
                FOREIGN KEY(scene_id,tick) REFERENCES frames)''')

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
            if 'winding_bank' in state:
                rows['winding_ledger'] = winding_bank.seed_rows(state['winding_bank'])
            return self.save(scene_id, mode, 0, None, None, rows, vehicle, None, [], seed_key=key)

    def save(self, scene_id, mode, tick, event_key, event, rows, vehicle, before, reasons, *, seed_key=None):
        winding = rows.get('winding_ledger')
        snapshot = {'vehicle': vehicle, 'coil': rows.get('coil_state'), 'beam': rows.get('beam_state'),
                    'cumulative_energy': rows.get('bus', {}).get('main', {}).get(
                        'cumulative_energy', 0 if mode in ('drive', 'sim') else None)}
        if winding is not None:
            snapshot['winding_bank'] = {box_id: row['remaining'] for box_id, row in winding.items()}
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
            rows, vehicle, reasons = self.calculate(mode, event, before, scene, revision)
            receipt = self.save(scene_id, mode, tick, key, canonical, rows, vehicle, before, reasons)
            self.db.execute('UPDATE scenes SET revision=? WHERE scene_id=?', (tick, scene_id))
            return receipt

    def calculate(self, mode, event, before, scene, revision=None):
        scene_id = scene['scene_id']
        if revision is None:
            revision = scene['revision']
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
            bank_rows = self.entities('winding_ledger', scene_id, revision)
            if bank_rows:
                boxes = winding_bank.read_boxes(bank_rows)
                demand = {end: rows['segments'][end]['actual_current'] for end in ENDS}
                assignments = winding_bank.feasible(boxes, demand)
                if not assignments:
                    reject(winding_bank.SHORTAGE)
                rows['winding_ledger'] = winding_bank.ledger_rows(boxes, demand, assignments[0])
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

    def memory_scene(self, scene):
        """以当前修订为起点构造查单/报单专用的内存联合场景。"""
        scene_id, revision = scene['scene_id'], scene['revision']
        snapshot = json.loads(self.frame(scene_id, revision)['snapshot'])
        magnets = self.entities('coil_state', scene_id, revision)
        for item in magnets.values():
            item.update(I=exact(item['I']), H=exact(item['H']))
        nodes = self.entities('beam_state', scene_id, revision)
        for item in nodes.values():
            item.update(b=exact(item['b']), r=exact(item['r']))
        raw_profile = json.loads(scene['seed'])['state']['profile']
        profile = {cell: {key: exact(value) for key, value in ends.items()}
                   for cell, ends in raw_profile.items()}
        vehicle = (self.entities('protection', scene_id, revision)['vehicle']['after']
                   if revision else snapshot['vehicle'])
        cumulative = self.entities('bus', scene_id, revision).get(
            'main', {}).get('cumulative_energy', 0)
        bank_rows = self.entities('winding_ledger', scene_id, revision)
        boxes = winding_bank.read_boxes(bank_rows) if bank_rows else None
        return winding_bank.MemoryScene(profile, magnets, nodes, vehicle,
                                        Fraction(cumulative), boxes), revision

    def _sim_events(self, scene, revision, sheet):
        """把试验单条目转成连续拍的规范 sim 事件并预检键冲突。"""
        scene_id = scene['scene_id']
        events = []
        for offset, entry in enumerate(sheet['entries']):
            tick = revision + 1 + offset
            if tick > 256:
                reject('INVALID_INTEGER')
            if self.db.execute('SELECT 1 FROM frames WHERE scene_id=? AND event_key=?',
                               (scene_id, entry['event_id'])).fetchone():
                reject('DUPLICATE_KEY')
            events.append({'scene_id': scene_id, 'event_id': entry['event_id'], 'tick': tick,
                           'expected_revision': tick - 1, 'payload': entry['payload']})
        return events

    def plan_sheet(self, sheet):
        """只读查单：不扣量、不推进场景，返回整单可行的逐拍接线建议。"""
        with self.transaction(write=False):
            scene = self.scene(sheet['scene_id'])
            if scene['mode'] != 'sim':
                reject('WRONG_MODE')
            memory, revision = self.memory_scene(scene)
            result = winding_bank.plan(memory, sheet)
            result['revision'] = revision
            return result

    def submit_order(self, sheet):
        """正式报单：按当前修订重新核定，所有拍的实绩、盒号和扣量一起生效。"""
        with self.transaction():
            scene = self.scene(sheet['scene_id'])
            if scene['mode'] != 'sim':
                reject('WRONG_MODE')
            order_key = sheet['order_id']
            prior = self.db.execute('SELECT receipt FROM orders WHERE scene_id=? AND order_key=?',
                                    (scene['scene_id'], order_key)).fetchone()
            if prior:
                return json.loads(prior['receipt'])
            revision = scene['revision']
            if revision + len(sheet['entries']) > 256:
                reject('INVALID_INTEGER')
            memory, _ = self.memory_scene(scene)
            # 先在内存里核定整单：任何一拍失败都在落库前整体退回，不留半拍。
            details = winding_bank.apply_order(memory, sheet)
            events = self._sim_events(scene, revision, sheet)
            receipts = []
            for event, detail in zip(events, details):
                receipt = self._commit_sim_event(scene, event, detail['winding_rows'])
                receipts.append(receipt)
            result = dict(ok=True, scene_id=scene['scene_id'], order_id=order_key,
                          revision=self.db.execute(
                              'SELECT revision FROM scenes WHERE scene_id=?',
                              (scene['scene_id'],)).fetchone()[0],
                          receipts=receipts)
            self.db.execute('INSERT INTO orders VALUES (?,?,?)',
                            (scene['scene_id'], order_key, dump(result)))
            return result

    def replay_sim_with_wiring(self, event, prescribed):
        """审计重放：按来源回执记录的实际盒号复算一拍 sim 账。"""
        scene_id = event['scene_id']
        scene = self.scene(scene_id)
        current = scene['revision']
        tick = event['tick']
        previous = self.frame(scene_id, current)
        before = json.loads(previous['snapshot'])
        rows, vehicle, reasons = self.calculate('sim', event, before, scene, current)
        bank_rows = self.entities('winding_ledger', scene_id, current)
        boxes = winding_bank.read_boxes(bank_rows)
        demand = {end: rows['segments'][end]['actual_current'] for end in ENDS}
        assignment = winding_bank.check_prescribed(boxes, demand, prescribed)
        rows['winding_ledger'] = winding_bank.ledger_rows(boxes, demand, assignment)
        canonical = dump({'mode': 'sim', **event})
        receipt = self.save(scene_id, 'sim', tick, event['event_id'], canonical,
                            rows, vehicle, before, reasons)
        self.db.execute('UPDATE scenes SET revision=? WHERE scene_id=?', (tick, scene_id))
        return receipt

    def _commit_sim_event(self, scene, event, winding_rows):
        """按已核定的物理结果与接线落库一拍，复用同键幂等与修订检查。"""
        scene_id = scene['scene_id']
        key = event['event_id']
        canonical = dump({'mode': 'sim', **event})
        old = self.db.execute('SELECT event,receipt FROM frames WHERE scene_id=? AND event_key=?',
                              (scene_id, key)).fetchone()
        if old:
            if old['event'] != canonical:
                reject('IDEMPOTENCY_CONFLICT')
            return json.loads(old['receipt'])
        tick = event['tick']
        current = self.db.execute('SELECT revision FROM scenes WHERE scene_id=?',
                                  (scene_id,)).fetchone()[0]
        if current != event['expected_revision'] or tick != current + 1:
            reject('REVISION_CONFLICT')
        previous = self.frame(scene_id, current)
        before = json.loads(previous['snapshot'])
        rows, vehicle, reasons = self.calculate('sim', event, before, scene, current)
        if winding_rows is not None:
            rows['winding_ledger'] = winding_rows
        receipt = self.save(scene_id, 'sim', tick, key, canonical, rows, vehicle, before, reasons)
        self.db.execute('UPDATE scenes SET revision=? WHERE scene_id=?', (tick, scene_id))
        return receipt
