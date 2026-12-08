import json
from fractions import Fraction
from .inputs import Rejected
from .store import Store, TABLES


def difference(expected, actual, path=''):
    if type(expected) is not type(actual):
        return path or '$'
    if isinstance(expected, dict):
        for key in sorted(expected.keys() | actual.keys()):
            field = f'{path}.{key}' if path else key
            if key not in expected or key not in actual:
                return field
            changed = difference(expected[key], actual[key], field)
            if changed:
                return changed
    elif isinstance(expected, list):
        if len(expected) != len(actual):
            return path or '$'
        for index, (left, right) in enumerate(zip(expected, actual)):
            changed = difference(left, right, f'{path}[{index}]')
            if changed:
                return changed
    elif expected != actual:
        return path or '$'
    return None


def invariant(records, total):
    beam = records['beam_ledger']
    if beam:
        support = [Fraction(row['L']) for row in beam.values()]
        weight = Fraction(beam['A']['W'])
        if min(support) < 0 or sum(support) != weight:
            return 'beam_ledger', 'L'
    if records['bus']:
        bus = records['bus']['main']
        power, energy = Fraction(bus['power']), Fraction(bus['energy'])
        current = sum(Fraction(row['actual_current']) for row in records['segments'].values())
        if not 0 <= power <= Fraction(bus['P']) or power != Fraction(bus['E']) * current:
            return 'bus', 'main.power'
        if energy != power or Fraction(bus['cumulative_energy']) != total + energy:
            return 'bus', 'main.cumulative_energy'
        protection = records['protection'].get('vehicle')
        if protection and (protection['action'] != 'RUN' or protection['contact_ends'] or protection['hot_ends']):
            if energy or current or bus['Q'] or any(row['actual_thrust'] for row in records['segments'].values()):
                return 'bus', 'main.energy'
    problem = winding_invariant(records)
    if problem:
        return problem
    return None


def winding_invariant(records):
    """绕组账：有电流的段必有一盒独自承接，扣量等于该段实际电流，余额非负。"""
    ledger = records.get('winding_ledger')
    if not ledger:
        return None
    used = {}
    for box_id, row in ledger.items():
        draw = Fraction(row['draw'])
        if draw < 0 or Fraction(row['remaining']) < 0:
            return 'winding_ledger', f'{box_id}.remaining'
        if row['segment'] is not None:
            if row['segment'] in used:
                return 'winding_ledger', f'{box_id}.segment'
            used[row['segment']] = (box_id, draw)
        elif draw:
            return 'winding_ledger', f'{box_id}.draw'
    for end, row in records['segments'].items():
        current = Fraction(row['actual_current'])
        if current > 0:
            if end not in used or used[end][1] != current:
                return 'winding_ledger', f'{end}.draw'
        elif end in used:
            return 'winding_ledger', f'{end}.draw'
    return None


def winding_chain(source, replay, scene_id, end, seed_bank):
    """核对逐拍余额链：每盒扣后余额 = 扣前余额 − 本拍扣量，起点等于种子原余额。"""
    if not seed_bank:
        return None
    expected = {box['id']: Fraction(box['remaining']) for box in seed_bank}
    for at in range(1, end + 1):
        actual = source.entities('winding_ledger', scene_id, at)
        reference = replay.entities('winding_ledger', scene_id, at)
        for box_id, row in actual.items():
            draw = Fraction(row['draw'])
            if Fraction(row['remaining']) != expected[box_id] - draw:
                return at, 'winding_ledger', f'{box_id}.remaining'
            expected[box_id] -= draw
        changed = difference(reference, actual)
        if changed:
            return at, 'winding_ledger', changed
    return None


def audit(source, scene_id, tick=None):
    def failure(at, obj, field):
        return dict(ok=False, scene_id=scene_id, revision=revision, tick=at, object=obj, field=field)

    with source.transaction(write=False), Store(':memory:') as replay:
        scene = source.scene(scene_id)
        revision = scene['revision']
        end = revision if tick is None else tick
        if tick is not None and tick > revision:
            raise Rejected('UNKNOWN_TICK')
        replay.init()
        try:
            replay.seed(json.loads(scene['seed']))
        except (ValueError, Rejected, TypeError):
            return failure(0, 'seed', '$')
        try:
            replica_scene = replay.scene(scene_id)
        except Rejected:
            return failure(0, 'seed', 'scene_id')
        for key in ('seed', 'mode', 'seed_key'):
            if scene[key] != replica_scene[key]:
                return failure(0, 'scene', key)
        seed_bank = json.loads(scene['seed'])['state'].get('winding_bank')
        total = Fraction(0)
        for at in range(end + 1):
            try:
                frame = source.frame(scene_id, at)
            except Rejected:
                return failure(at, 'frame', 'tick')
            if at:
                try:
                    event = json.loads(frame['event'])
                    mode = event.pop('mode')
                    source_winding = source.entities('winding_ledger', scene_id, at)
                    if mode == 'sim' and source_winding:
                        prescribed = {row['segment']: box_id for box_id, row
                                      in source_winding.items() if row['segment'] is not None}
                        replay.replay_sim_with_wiring(event, prescribed)
                    else:
                        replay.step(mode, event)
                except (ValueError, KeyError, Rejected, TypeError, AttributeError):
                    return failure(at, 'event', '$')
            reference = replay.frame(scene_id, at)
            for field in ('event_key', 'event'):
                if frame[field] != reference[field]:
                    return failure(at, 'frame', field)
            records = {}
            for table in TABLES:
                try:
                    records[table] = source.entities(table, scene_id, at)
                except ValueError:
                    return failure(at, table, '$')
                changed = difference(replay.entities(table, scene_id, at), records[table])
                if changed:
                    return failure(at, table, changed)
            problem = invariant(records, total)
            if problem:
                return failure(at, *problem)
            for obj in ('snapshot', 'receipt'):
                try:
                    changed = difference(json.loads(reference[obj]), json.loads(frame[obj]))
                except ValueError:
                    changed = '$'
                if changed:
                    return failure(at, obj, changed)
            if records['bus']:
                total += Fraction(records['bus']['main']['energy'])
        chain_problem = winding_chain(source, replay, scene_id, end, seed_bank)
        if chain_problem:
            return failure(*chain_problem)
        if tick is None and source.db.execute('SELECT max(tick) FROM frames WHERE scene_id=?',
                                             (scene_id,)).fetchone()[0] != revision:
            return failure(revision + 1, 'scene', 'revision')
        return dict(ok=True, scene_id=scene_id, revision=revision, tick=end, checked_ticks=end+1,
                    cumulative_energy=total if scene['mode'] in ('drive', 'sim') else None)
