import copy
import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from floatbeam import audit, inputs, store, winding_bank
from floatbeam.__main__ import main


def bank_seed(scene_id, profile=None, x=9, v=0):
    return {'scene_id': scene_id, 'event_id': 'seed-' + scene_id, 'expected_revision': 0,
            'rules_version': 1, 'mode': 'sim',
            'state': {'x': x, 'v': v, 'W': 8, 'Q': 0,
                      'I': {'A': 0, 'B': 0}, 'H': {'A': 0, 'B': 0},
                      'hot': {'A': False, 'B': False},
                      'b': {'A': 0, 'B': 0}, 'r': {'A': 0, 'B': 0},
                      'profile': profile or {},
                      'winding_bank': [
                          {'id': 'X', 'allow': ['A'], 'remaining': 2},
                          {'id': 'Y', 'allow': ['B'], 'remaining': 2},
                          {'id': 'F', 'allow': ['A', 'B'], 'remaining': 4}]}}


BEAT1 = {'action': 'RUN', 'a': 0, 'U': {'A': 0, 'B': 0}, 'D': 4, 'P': 32,
         'available': {'A': True, 'B': True}}
SINGLE_A = {'action': 'RUN', 'a': -2, 'U': {'A': 0, 'B': 0}, 'D': 8, 'P': 32,
            'available': {'A': True, 'B': False}}
DUAL = {'action': 'RUN', 'a': -2, 'U': {'A': 0, 'B': 0}, 'D': 4, 'P': 32,
        'available': {'A': True, 'B': True}}


def entry(event_id, payload, min_thrust, wiring=None):
    item = {'event_id': event_id, 'payload': payload, 'min_thrust': min_thrust}
    if wiring is not None:
        item['wiring'] = wiring
    return item


def event(scene_id, event_id, tick, payload):
    return {'scene_id': scene_id, 'event_id': event_id, 'tick': tick,
            'expected_revision': tick - 1, 'payload': payload}


class WindingBankBase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'winding.sqlite'
        self.store = store.Store(self.path)
        self.addCleanup(self.store.db.close)
        self.store.init()

    def seed(self, scene_id='bench', **kwargs):
        self.store.seed(bank_seed(scene_id, **kwargs))
        return scene_id

    def ledger(self, scene_id, tick):
        return self.store.entities('winding_ledger', scene_id, tick)

    def assertRejects(self, fn, code=None):
        with self.assertRaises(inputs.Rejected) as caught:
            fn()
        if code is not None:
            self.assertEqual(str(caught.exception), code)
        return str(caught.exception)


class TestPlanningPrinciple(WindingBankBase):
    def test_single_beat_recommends_dedicated_boxes_and_shows_continuation(self):
        scene_id = self.seed()
        sheet = {'scene_id': scene_id, 'order_id': 'one',
                 'entries': [entry('run-1', BEAT1, 4)]}
        plan = self.store.plan_sheet(sheet)
        # 业务原则：专用盒优先，灵活盒 F 留给后续；推荐 X-A、Y-B。
        self.assertEqual(plan['recommended'], {'A': 'X', 'B': 'Y'})
        # 推荐所依据的接续能力：还能单开 A 或 B 各 4 A·s，但无法再接双段。
        self.assertEqual(plan['recommendation_basis'],
                         {'single': {'A': 4, 'B': 4}, 'dual': [0, 0]})
        options = {tuple(sorted(o['wiring'].items())): o['continuation']
                   for o in plan['first_tick_options']}
        # 三种可行接线各自的接续能力都要展示出来。
        self.assertEqual(options[(('A', 'F'), ('B', 'Y'))],
                         {'single': {'A': 2, 'B': 2}, 'dual': [2, 2]})
        self.assertEqual(options[(('A', 'X'), ('B', 'F'))],
                         {'single': {'A': 2, 'B': 2}, 'dual': [2, 2]})
        # 查单不扣量、不推进。
        self.assertEqual(self.store.show(scene_id)['revision'], 0)
        self.assertEqual(self.ledger(scene_id, 1), {})

    def test_two_beat_sheet_only_xy_completes_single_a_follow_up(self):
        scene_id = self.seed()
        sheet = {'scene_id': scene_id, 'order_id': 'two',
                 'entries': [entry('run-1', BEAT1, 4), entry('run-2', SINGLE_A, 4)]}
        plan = self.store.plan_sheet(sheet)
        self.assertEqual([tuple(t['assignment']) for t in plan['ticks']],
                         [(('A', 'X'), ('B', 'Y')), (('A', 'F'),)])
        self.assertEqual(plan['ticks'][1]['actual_current'], {'A': 4, 'B': 0})
        # 首拍改用 F-A、Y-B 会把唯一能承接第二拍 4A 的盒提前耗掉，整单退回。
        swapped = {'scene_id': scene_id, 'order_id': 'swap', 'entries': [
            entry('run-1', BEAT1, 4, {'A': 'F', 'B': 'Y'}),
            entry('run-2', SINGLE_A, 4)]}
        self.assertRejects(lambda: self.store.plan_sheet(swapped),
                           winding_bank.SHORTAGE)

    def test_dual_follow_up_needs_flexible_box_preserved(self):
        scene_id = self.seed()
        sheet = {'scene_id': scene_id, 'order_id': 'dual-next', 'entries': [
            entry('run-1', BEAT1, 4, {'A': 'F', 'B': 'Y'}),
            entry('run-2', DUAL, 4)]}
        plan = self.store.plan_sheet(sheet)
        self.assertEqual(dict(plan['ticks'][0]['assignment']), {'A': 'F', 'B': 'Y'})
        self.assertEqual(set(dict(plan['ticks'][1]['assignment']).values()), {'F', 'X'})
        # 默认推荐（X、Y）后再接双段则无盒可用。
        default_then_dual = {'scene_id': scene_id, 'order_id': 'bad-dual', 'entries': [
            entry('run-1', BEAT1, 4), entry('run-2', DUAL, 4)]}
        self.assertRejects(lambda: self.store.plan_sheet(default_then_dual),
                           winding_bank.SHORTAGE)
        self.assertEqual(self.store.show(scene_id)['revision'], 0)

    def test_totals_and_greedy_cannot_distinguish_follow_up_capability(self):
        from fractions import Fraction
        boxes = [{'id': 'X', 'allow': ('A',), 'remaining': Fraction(2)},
                 {'id': 'Y', 'allow': ('B',), 'remaining': Fraction(2)},
                 {'id': 'F', 'allow': ('A', 'B'), 'remaining': Fraction(4)}]
        demand = {'A': Fraction(2), 'B': Fraction(2)}
        options = winding_bank.feasible(boxes, demand)
        # 专用优先：默认推荐先用 X、Y，保留 F。
        self.assertEqual(options[0], (('A', 'X'), ('B', 'Y')))
        # 每种可行接法扣后总余额都相同（4 A·s），总余额无法区分接续能力。
        for assignment in options:
            remaining = winding_bank.apply_draw(boxes, assignment, demand)
            self.assertEqual(sum(box['remaining'] for box in remaining), 4)
        xy = winding_bank.continuation(
            winding_bank.apply_draw(boxes, options[0], demand))
        fy = winding_bank.continuation(
            winding_bank.apply_draw(boxes, options[-1], demand))
        self.assertEqual(xy, {'single': {'A': 4, 'B': 4}, 'dual': [0, 0]})
        self.assertEqual(fy, {'single': {'A': 2, 'B': 2}, 'dual': [2, 2]})
        # 逐段挑余量最大的盒会给 A 选 F，正好断送单开 A 4A 的接续能力。
        greedy = max((box for box in boxes if 'A' in box['allow']),
                     key=lambda box: box['remaining'])['id']
        self.assertEqual(greedy, 'F')


class TestOrderAndOrdinaryStep(WindingBankBase):
    def test_order_posts_all_ticks_together_and_is_idempotent(self):
        scene_id = self.seed()
        sheet = {'scene_id': scene_id, 'order_id': 'two',
                 'entries': [entry('run-1', BEAT1, 4), entry('run-2', SINGLE_A, 4)]}
        result = self.store.submit_order(sheet)
        self.assertTrue(result['ok'])
        self.assertEqual(result['revision'], 2)
        self.assertEqual([r['tick'] for r in result['receipts']], [1, 2])
        first, second = result['receipts']
        self.assertEqual({k: v['draw'] for k, v in first['evidence']['winding_ledger'].items()},
                         {'F': 0, 'X': 2, 'Y': 2})
        self.assertEqual({k: v['draw'] for k, v in second['evidence']['winding_ledger'].items()},
                         {'F': 4, 'X': 0, 'Y': 0})
        self.assertEqual(self.store.show(scene_id)['snapshot']['winding_bank'],
                         {'F': 0, 'X': 0, 'Y': 0})
        self.assertTrue(audit.audit(self.store, scene_id)['ok'])
        # 同单号重送只回原回执。
        self.assertEqual(self.store.submit_order(sheet), result)
        # 原首拍事件号走普通步进重送，也只回原回执且不推进修订。
        resent = self.store.step('sim', event(scene_id, 'run-1', 1, BEAT1))
        self.assertEqual(resent, first)
        self.assertEqual(self.store.show(scene_id)['revision'], 2)

    def test_ordinary_step_assigns_and_deducts_with_exact_zero_allowed(self):
        scene_id = self.seed()
        receipt = self.store.step('sim', event(scene_id, 'run-1', 1, BEAT1))
        segments = receipt['evidence']['segments']
        self.assertEqual([segments[end]['actual_current'] for end in 'AB'], [2, 2])
        ledger = receipt['evidence']['winding_ledger']
        self.assertEqual(ledger['X']['remaining'], 0)
        self.assertEqual(ledger['Y']['remaining'], 0)
        self.assertEqual(ledger['F']['remaining'], 4)
        self.assertTrue(audit.audit(self.store, scene_id)['ok'])

    def test_shortage_rejects_ordinary_step_without_half_posting(self):
        scene_id = 'short'
        broken_seed = bank_seed(scene_id)
        broken_seed['state']['winding_bank'] = [
            {'id': 'X', 'allow': ['A'], 'remaining': 1},
            {'id': 'Y', 'allow': ['B'], 'remaining': 2},
            {'id': 'F', 'allow': ['A', 'B'], 'remaining': 1}]
        self.store.seed(broken_seed)  # A 段需要 2A，没有任何盒能独自承接。
        self.assertRejects(
            lambda: self.store.step('sim', event(scene_id, 'run-1', 1, BEAT1)),
            winding_bank.SHORTAGE)
        self.assertEqual(self.store.show(scene_id)['revision'], 0)
        self.assertEqual(self.ledger(scene_id, 1), {})

    def test_zero_thrust_with_real_current_still_draws_bank(self):
        scene_id = self.seed(v=4)  # 反电势恰好抵消推力，但两段仍各取 2A。
        receipt = self.store.step('sim', event(scene_id, 'run-1', 1, BEAT1))
        self.assertEqual(receipt['evidence']['bus']['main']['Q'], 0)
        segments = receipt['evidence']['segments']
        self.assertEqual([segments[end]['actual_current'] for end in 'AB'], [2, 2])
        ledger = receipt['evidence']['winding_ledger']
        self.assertEqual(ledger['X']['draw'], 2)
        self.assertEqual(ledger['Y']['draw'], 2)
        self.assertTrue(audit.audit(self.store, scene_id)['ok'])

    def test_contact_step_posts_physics_but_no_new_winding_use(self):
        scene_id = self.seed(profile={'9': {'A': 0, 'B': -2}})
        first = self.store.step('sim', event(scene_id, 'run-1', 1, BEAT1))
        self.assertEqual(first['evidence']['bus']['main']['Q'], 4)
        contact = self.store.step('sim', event(scene_id, 'run-2', 2, {
            **SINGLE_A, 'a': 0}))
        self.assertEqual(contact['snapshot']['vehicle']['state'], 'LATCHED')
        self.assertEqual(contact['evidence']['bus']['main']['Q'], 0)
        ledger = contact['evidence']['winding_ledger']
        self.assertTrue(all(row['draw'] == 0 for row in ledger.values()))
        self.assertEqual({k: row['remaining'] for k, row in ledger.items()},
                         {'F': 4, 'X': 0, 'Y': 0})
        self.assertTrue(audit.audit(self.store, scene_id)['ok'])


class TestContactOrderRollback(WindingBankBase):
    def _contact_sheet(self):
        return {'scene_id': 'contact', 'order_id': 'oc', 'entries': [
            entry('run-1', BEAT1, 4),
            entry('run-2', {**SINGLE_A, 'a': 0}, 4)]}

    def test_plan_and_order_rejected_for_thrust_shortfall_no_half_tick(self):
        scene_id = self.seed('contact', profile={'9': {'A': 0, 'B': -2}})
        sheet = self._contact_sheet()
        self.assertRejects(lambda: self.store.plan_sheet(sheet), 'THRUST_SHORTFALL')
        self.assertRejects(lambda: self.store.submit_order(sheet), 'THRUST_SHORTFALL')
        # 整单不留半拍。
        self.assertEqual(self.store.show(scene_id)['revision'], 0)
        self.assertEqual(self.ledger(scene_id, 1), {})

    def test_same_seed_ordinary_steps_keep_contact_accounting(self):
        scene_id = self.seed('contact', profile={'9': {'A': 0, 'B': -2}})
        first = self.store.step('sim', event(scene_id, 'run-1', 1, BEAT1))
        second = self.store.step('sim', event(scene_id, 'run-2', 2, {**SINGLE_A, 'a': 0}))
        self.assertEqual(first['evidence']['bus']['main']['Q'], 4)
        self.assertEqual(second['evidence']['bus']['main']['Q'], 0)
        self.assertTrue(all(row['draw'] == 0
                            for row in second['evidence']['winding_ledger'].values()))
        self.assertTrue(audit.audit(self.store, scene_id)['ok'])


class TestReopenAndResend(WindingBankBase):
    def test_reopen_reject_incompatible_then_complete_compatible(self):
        for scene_id, wiring, incompatible, compatible in [
                ('xy', {'A': 'X', 'B': 'Y'}, DUAL, SINGLE_A),
                ('fy', {'A': 'F', 'B': 'Y'}, SINGLE_A, DUAL)]:
            path = self.path.with_name(scene_id + '.sqlite')
            with store.Store(path) as db:
                db.init()
                db.seed(bank_seed(scene_id))
                first = db.submit_order({'scene_id': scene_id, 'order_id': 'first', 'entries': [
                    entry('run-1', BEAT1, 4, wiring)]})['receipts'][0]
            # 重开账库：先试接不上的试验被退回，已交付内容仍可查，再办接得上的。
            with store.Store(path) as db:
                with self.assertRaises(inputs.Rejected):
                    db.step('sim', event(scene_id, 'run-bad', 2, incompatible))
                self.assertEqual(db.show(scene_id, 1)['receipt'], first)
                self.assertEqual(db.show(scene_id)['revision'], 1)
                follow = db.step('sim', event(scene_id, 'run-ok', 2, compatible))
                currents = {end: follow['evidence']['segments'][end]['actual_current']
                            for end in 'AB'}
                if wiring == {'A': 'X', 'B': 'Y'}:
                    self.assertEqual(currents, {'A': 4, 'B': 0})
                else:
                    self.assertEqual(currents, {'A': 2, 'B': 2})
                self.assertTrue(audit.audit(db, scene_id)['ok'])
                # 重送原首拍单号只回原回执，修订不动。
                self.assertEqual(db.step('sim', event(scene_id, 'run-1', 1, BEAT1)), first)
                self.assertEqual(db.show(scene_id)['revision'], 2)


class TestValidationAndLegacy(WindingBankBase):
    def test_sheet_bounds_and_run_only(self):
        scene_id = self.seed()
        good = inputs.sheet({'scene_id': scene_id, 'order_id': 'six', 'entries': [
            entry(f'e{i}', BEAT1, 0) for i in range(6)]})
        self.assertEqual(len(good['entries']), 6)
        with self.assertRaises(inputs.Rejected):
            inputs.sheet({'scene_id': scene_id, 'order_id': 'seven', 'entries': [
                entry(f'e{i}', BEAT1, 0) for i in range(7)]})
        with self.assertRaises(inputs.Rejected):
            inputs.sheet({'scene_id': scene_id, 'order_id': 'hold', 'entries': [
                entry('e1', {**BEAT1, 'action': 'HOLD', 'D': 0,
                             'U': {'A': 0, 'B': 0}}, 0)]})

    def test_bank_seed_validation(self):
        base = bank_seed('v')
        seven_boxes = [{'id': f'B{i}', 'allow': ['A'], 'remaining': 1} for i in range(7)]
        for mutate in (
                lambda s: s['state']['winding_bank'].extend(
                    [{'id': 'Z', 'allow': ['A'], 'remaining': 1}
                     for _ in range(7 - len(s['state']['winding_bank']))]),
                lambda s: s['state']['winding_bank'][0].update(remaining=-1),
                lambda s: s['state']['winding_bank'][0].update(allow=['C']),
                lambda s: s['state']['winding_bank'][0].update(id='F')):
            broken = copy.deepcopy(base)
            mutate(broken)
            with self.assertRaises(inputs.Rejected):
                self.store.seed(broken)
        # 六个盒是允许的上限。
        ok_seed = bank_seed('six-boxes')
        ok_seed['state']['winding_bank'] = seven_boxes[:6]
        self.store.seed(ok_seed)

    def test_legacy_scene_runs_without_bank(self):
        seed = bank_seed('legacy')
        del seed['state']['winding_bank']
        self.store.seed(seed)
        receipt = self.store.step('sim', event('legacy', 'run-1', 1, BEAT1))
        self.assertNotIn('winding_ledger', receipt['evidence'])
        self.assertNotIn('winding_bank', receipt['snapshot'])
        self.assertTrue(audit.audit(self.store, 'legacy')['ok'])
        with self.assertRaises(inputs.Rejected):
            self.store.plan_sheet({'scene_id': 'legacy', 'order_id': 'x',
                                   'entries': [entry('run-1', BEAT1, 4)]})

    def test_pre_bank_database_is_migrated(self):
        import sqlite3
        legacy_path = self.path.with_name('legacy-db.sqlite')
        old_tables = ('coil_state', 'beam_state', 'coil_ledger', 'beam_ledger',
                      'segments', 'bus', 'protection', 'unloads')
        db = sqlite3.connect(legacy_path)
        db.execute('PRAGMA user_version=1')
        db.execute('CREATE TABLE scenes (scene_id TEXT PRIMARY KEY, seed_key TEXT NOT NULL UNIQUE,'
                   ' mode TEXT NOT NULL, seed TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0)')
        db.execute('CREATE TABLE frames (scene_id TEXT NOT NULL, tick INTEGER NOT NULL,'
                   ' event_key TEXT, event TEXT, snapshot TEXT NOT NULL, receipt TEXT NOT NULL,'
                   ' PRIMARY KEY(scene_id, tick))')
        for table in old_tables:
            db.execute(f'CREATE TABLE {table} (scene_id TEXT NOT NULL, tick INTEGER NOT NULL,'
                       ' entity TEXT NOT NULL, data TEXT NOT NULL,'
                       ' PRIMARY KEY(scene_id,tick,entity))')
        db.commit()
        db.close()
        with store.Store(legacy_path) as migrated:
            migrated.init()
            names = {row['name'] for row in migrated.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn('orders', names)
            self.assertIn('winding_ledger', names)
            seed = bank_seed('migrated')
            del seed['state']['winding_bank']
            migrated.seed(seed)
            receipt = migrated.step('sim', event('migrated', 'run-1', 1, BEAT1))
            self.assertNotIn('winding_ledger', receipt['evidence'])
            self.assertTrue(audit.audit(migrated, 'migrated')['ok'])

    def test_audit_detects_tampered_ledger(self):
        scene_id = self.seed()
        self.store.step('sim', event(scene_id, 'run-1', 1, BEAT1))
        row = self.ledger(scene_id, 1)['F']
        row['remaining'] = 99
        self.store.db.execute(
            'UPDATE winding_ledger SET data=? WHERE scene_id=? AND tick=? AND entity=?',
            (inputs.dump(row), scene_id, 1, 'F'))
        result = audit.audit(self.store, scene_id)
        self.assertFalse(result['ok'])
        self.assertEqual(result['object'], 'winding_ledger')


class TestCliEntries(WindingBankBase):
    def cli(self, *args, expected_code=0):
        output = StringIO()
        with redirect_stdout(output):
            code = main(['--db', str(self.path), *args])
        self.assertEqual(code, expected_code)
        return json.loads(output.getvalue())

    def _write(self, name, value):
        path = self.path.with_name(name)
        path.write_text(json.dumps(value), encoding='utf-8')
        return path

    def test_cli_plan_order_show_audit(self):
        scene_id = 'bench'
        seed_path = self._write('seed.json', bank_seed(scene_id))
        self.cli('seed', '--file', str(seed_path))
        sheet = {'scene_id': scene_id, 'order_id': 'two',
                 'entries': [entry('run-1', BEAT1, 4), entry('run-2', SINGLE_A, 4)]}
        plan = self.cli('plan', '--scene', scene_id,
                        '--file', str(self._write('plan.json', sheet)))
        self.assertEqual(plan['recommended'], {'A': 'X', 'B': 'Y'})
        ordered = self.cli('order', '--scene', scene_id,
                           '--file', str(self._write('order.json', sheet)))
        self.assertEqual(ordered['revision'], 2)
        shown = self.cli('show', '--scene', scene_id)
        self.assertEqual(shown['snapshot']['winding_bank'], {'F': 0, 'X': 0, 'Y': 0})
        self.assertTrue(self.cli('audit', '--scene', scene_id)['ok'])
        # 场景不匹配按未知场景拒绝。
        self.cli('plan', '--scene', 'other',
                 '--file', str(self._write('other.json', sheet)), expected_code=2)


if __name__ == '__main__':
    unittest.main()
