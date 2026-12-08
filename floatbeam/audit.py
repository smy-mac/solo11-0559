import copy
import json
from fractions import Fraction
from . import sim
from .inputs import ENDS, Rejected, dump
from .store import Store, TABLES

#: Batch policy: pin one committed read snapshot when evidence is acquired.
#: Every scene's full history through its pinned revision is checked; commits
#: that land after the pin are reported by a later batch call.
POLICY_PIN = 'pin-evidence'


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


def effective_profile_cell(profile, x):
    """The only profile cell beam.step reads on this beat (floor of entry x)."""
    cell = Fraction(x) // 1
    row = profile.get(str(cell), {})
    return {end: row.get(end, 0) for end in ENDS}


def settlement_key(prior, magnets, nodes, profile, payload, tick, cumulative):
    """Canonical fingerprint of the inputs that actually enter one joint beat.

    Scene id, event id, the raw report text of past beats and profile cells the
    vehicle has not reached yet are deliberately absent: they cannot change the
    independently derived beat result. Equal keys imply equal joint settlements.
    """
    return dump({
        'tick': tick,
        'prior': prior,
        'magnets': magnets,
        'nodes': nodes,
        'profile_cell': effective_profile_cell(profile, prior['x']),
        'payload': payload,
        'cumulative': cumulative,
    })


class JointSettlements:
    """Memoizing gateway at the floatbeam.sim joint-mechanics entry.

    ``settle`` is injected into each scene's replay Store. A cache miss performs
    the real joint settlement; a hit reuses the independently derived result of
    an earlier beat with identical effective inputs. Each call returns a private
    deep copy, so one scene's stored/derived values can never feed another
    scene's replay. Counters count real joint-entry invocations (misses) versus
    per-scene beat entries and shared hits.
    """

    def __init__(self):
        self._cache = {}
        self.joint_calls = 0
        self.settle_entries = 0
        self.shared_hits = 0

    def settle(self, prior, magnets, nodes, profile, payload, tick, cumulative):
        self.settle_entries += 1
        key = settlement_key(prior, magnets, nodes, profile, payload, tick, cumulative)
        cached = self._cache.get(key)
        if cached is not None:
            self.shared_hits += 1
            return copy.deepcopy(cached)
        self.joint_calls += 1
        result = sim.step(prior, magnets, nodes, profile, payload, tick, cumulative)
        self._cache[key] = result
        return copy.deepcopy(result)

    def summary(self):
        return {'joint_calls': self.joint_calls, 'settle_entries': self.settle_entries,
                'shared_hits': self.shared_hits}


def load_bundle(source, scene_id):
    """Read one scene's complete committed evidence inside the caller's view."""
    scene = dict(source.scene(scene_id))
    revision = scene['revision']
    frames = {}
    for at in range(revision + 1):
        row = source.frame(scene_id, at)
        frames[at] = {key: row[key] for key in row.keys()}
    entities = {table: {at: source.entities(table, scene_id, at)
                        for at in range(revision + 1)} for table in TABLES}
    return {'scene': scene, 'frames': frames, 'entities': entities}


def check_bundle(bundle, joint):
    """Replay one pinned scene independently and check every account item.

    The mechanics entry may be the shared gateway, but the replay Store is the
    scene's own in-memory database and every event, voucher, snapshot and receipt
    is compared against that scene's own pinned records.
    """
    scene = bundle['scene']
    scene_id = scene['scene_id']
    revision = scene['revision']

    def failure(at, obj, field):
        return dict(ok=False, scene_id=scene_id, revision=revision, tick=at,
                    object=obj, field=field)

    with Store(':memory:', settle=joint.settle) as replay:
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
        for at in range(revision + 1):
            try:
                frame = bundle['frames'][at]
            except KeyError:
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
                records[table] = bundle['entities'][table][at]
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
        if max(bundle['frames']) != revision:
            return failure(revision + 1, 'scene', 'revision')
        return dict(ok=True, scene_id=scene_id, revision=revision, tick=revision,
                    checked_ticks=revision + 1,
                    cumulative_energy=total if scene['mode'] in ('drive', 'sim') else None)


def batch_audit(source, scene_ids, *, on_evidence=None, policy=POLICY_PIN):
    """Audit several sim (or any mode) scenes against one pinned source view.

    The source is only ever read. All requested scenes' evidence is loaded inside
    a single read transaction, so the whole report corresponds to one committed
    database view; ``on_evidence(bundles)`` (test/ordering seam) runs after the
    first evidence is pinned and before any result is produced. New submissions
    during the run stay outside this receipt and are covered by the next batch.

    Each scene gets its own replay and its own result entry; one scene's first
    discrepancy does not stop the others.
    """
    if policy != POLICY_PIN:
        raise Rejected('ARGUMENT_ERROR')
    raw_ids = list(scene_ids)
    if not raw_ids or any(not isinstance(sid, str) or not sid.strip() for sid in raw_ids):
        raise Rejected('ARGUMENT_ERROR')
    ids = list(dict.fromkeys(raw_ids))
    joint = JointSettlements()
    bundles, load_errors = {}, {}
    with source.transaction(write=False):
        for sid in ids:
            try:
                bundles[sid] = load_bundle(source, sid)
            except Rejected as error:
                load_errors[sid] = str(error)
        if on_evidence is not None:
            on_evidence({sid: bundles.get(sid) for sid in ids})
        results = {}
        for sid in ids:
            if sid in load_errors:
                results[sid] = dict(ok=False, scene_id=sid, revision=None, tick=0,
                                    object='scene', field='$', reason=load_errors[sid])
            else:
                results[sid] = check_bundle(bundles[sid], joint)
    covered = {sid: bundles[sid]['scene']['revision'] for sid in ids if sid in bundles}
    return {
        'ok': all(result.get('ok') is True for result in results.values()),
        'batch': True,
        'policy': POLICY_PIN,
        'evidence_view': 'fixed-committed-snapshot',
        'commits_during_run': 'excluded-from-this-receipt',
        'scene_ids': ids,
        'covered_revisions': covered,
        'settlements': joint.summary(),
        'results': results,
    }
