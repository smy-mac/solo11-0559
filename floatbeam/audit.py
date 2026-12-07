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
    supply = records.get('supply', {}).get('main')
    if supply:
        coil_watts = Fraction(supply['coil_power'])
        actual_coil = sum(Fraction(row['J']) for row in supply['coils'].values())
        if coil_watts != actual_coil or coil_watts < 0:
            return 'supply', 'main.coil_power'
        total_power = Fraction(supply['total_power'])
        if total_power != coil_watts + Fraction(supply['traction_power']):
            return 'supply', 'main.total_power'
        if total_power > Fraction(supply['P']):
            return 'supply', 'main.P'
        for end, row in supply['coils'].items():
            if Fraction(row['J']) != Fraction(records['coil_ledger'][end]['J']):
                return 'supply', f'main.coils.{end}.J'
            if Fraction(row['margin']) != Fraction(records['coil_ledger'][end]['margin']):
                return 'supply', f'main.coils.{end}.margin'
        if supply['outcome'] == 'supply_hold':
            if total_power or Fraction(records['bus']['main']['Q']) or actual_coil:
                return 'supply', 'main.outcome'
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
        if tick is None and source.db.execute('SELECT max(tick) FROM frames WHERE scene_id=?',
                                             (scene_id,)).fetchone()[0] != revision:
            return failure(revision + 1, 'scene', 'revision')
        return dict(ok=True, scene_id=scene_id, revision=revision, tick=end, checked_ticks=end+1,
                    cumulative_energy=total if scene['mode'] in ('drive', 'sim') else None)
