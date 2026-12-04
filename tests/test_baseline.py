import copy
import json
from pathlib import Path
import sqlite3
from contextlib import redirect_stdout
from io import StringIO
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest

from floatbeam import audit, beam, coil, drive, sim, store, inputs
from floatbeam.demo import cases, demo
from floatbeam.__main__ import main


ROOT = Path(__file__).resolve().parents[1]


class Baseline(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'fixture.sqlite'
        self.store = store.Store(self.path)
        self.addCleanup(self.store.db.close)
        self.store.init()
        self.cases = cases()

    def run_case(self, name, amount=None):
        fixture = self.cases[name]
        seed = fixture['seed']
        self.store.seed(seed)
        receipts = [self.store.step(seed['mode'], event) for event in fixture['steps'][:amount]]
        for receipt in receipts:
            saved = self.store.show(seed['scene_id'], receipt['tick'])
            self.assertEqual(saved['snapshot'], receipt['snapshot'])
            self.assertEqual(saved['receipt'], receipt)
            for table, evidence in receipt['evidence'].items():
                self.assertEqual(saved['records'][table], evidence)
                for entity in evidence:
                    self.assertEqual(receipt['entities'][table][entity],
                                     [seed['scene_id'], receipt['tick'], entity])
        self.assertTrue(audit.audit(self.store, seed['scene_id'])['ok'])
        return receipts

    def pair(self, receipt, table, field):
        return tuple(receipt['evidence'][table][end][field] for end in 'AB')

    def bus(self, receipt, *fields):
        return tuple(receipt['evidence']['bus']['main'][key] for key in fields)

    def vehicle(self, receipt, *fields):
        return tuple(receipt['snapshot']['vehicle'][key] for key in fields)

    def test_overlap_dropout_and_budget(self):
        first, second = self.run_case('overlap')
        self.assertEqual(self.pair(first, 'segments', 'w'), ('1/2', '1/2'))
        self.assertEqual(self.pair(first, 'segments', 'actual_current'), (4, 4))
        self.assertEqual(self.bus(first, 'power', 'Q'), (24, 6))
        self.assertEqual(self.vehicle(first, 'x', 'v'), ('23/2', '5/2'))
        self.assertEqual(self.pair(second, 'beam_ledger', 'L'), (1, 7))
        self.assertEqual(self.pair(second, 'beam_ledger', 'g'), ('11/2', '5/2'))
        self.assertEqual(self.pair(second, 'beam_ledger', 'q_tick'), (1, 1))
        first, second = self.run_case('dropout')
        self.assertEqual(self.pair(first, 'segments', 'w'), ('1/2', '1/2'))
        self.assertEqual(self.pair(first, 'segments', 'actual_current'), (4, 0))
        self.assertEqual(self.bus(first, 'power', 'Q'), (12, 3))
        self.assertEqual(self.vehicle(first, 'x', 'v'), ('43/4', '7/4'))
        self.assertEqual(self.pair(second, 'beam_ledger', 'L'), ('5/2', '11/2'))
        self.assertEqual(self.pair(second, 'beam_ledger', 'g'), ('19/4', '13/4'))
        self.assertEqual(self.pair(second, 'segments', 'w'), (0, 1))
        self.assertEqual(self.bus(second, 'Q', 'power', 'cumulative_energy'), (0, 0, 12))
        self.assertEqual(self.vehicle(second, 'v', 'x'), ('3/4', '23/2'))
        self.assertIn('INTERRUPTED', second['reasons'])
        first, = self.run_case('budget')
        self.assertEqual(self.pair(first, 'segments', 'actual_current'), (2, 2))
        self.assertEqual(self.bus(first, 'Q', 'power'), (2, 12))
        self.assertIn('BUS_LIMIT', first['reasons'])
        new = copy.deepcopy(self.cases['dropout']['steps'][1])
        new.update(event_id='recover', tick=3, expected_revision=2)
        new['payload']['available']['B'] = True
        recovered = self.store.step('sim', new)
        self.assertEqual(self.pair(recovered, 'beam_ledger', 'L'), (4, 4))
        self.assertEqual(self.bus(recovered, 'Q'), ('29/4',))

    def test_heat_latch_feedback_and_reopen(self):
        first, second = self.run_case('cold')
        self.assertEqual(self.pair(first, 'coil_ledger', 'F')[0], 4)
        self.assertEqual(self.pair(first, 'coil_ledger', 'J')[0], 8)
        self.assertEqual(self.pair(first, 'coil_ledger', 'H_next')[0], 5)
        self.assertEqual(self.bus(first, 'Q'), (4,))
        self.assertEqual(self.pair(second, 'beam_ledger', 'L'), (2, 6))
        self.assertEqual(self.pair(second, 'beam_ledger', 'g'), (5, 3))
        self.assertEqual(self.pair(second, 'coil_ledger', 'H_next')[0], '13/2')
        self.assertEqual(self.pair(second, 'coil_ledger', 'thermal')[0], 'COOL')
        first, = self.run_case('hot', 1)
        self.assertEqual(self.pair(first, 'coil_ledger', 'F')[0], 4)
        self.assertEqual(self.pair(first, 'coil_ledger', 'J')[0], 8)
        self.assertEqual(self.pair(first, 'coil_ledger', 'H_next')[0], 9)
        self.assertEqual(self.bus(first, 'candidate_thrust', 'Q'), (4, 0))
        self.assertIn('THERMAL_INTERLOCK', first['reasons'])
        with store.Store(self.path) as reopened:
            for index, event in enumerate(self.cases['hot']['steps'][1:]):
                receipt = reopened.step('sim', event)
                self.assertEqual(self.pair(receipt, 'beam_ledger', 'L'), (4, 4))
                self.assertEqual(self.pair(receipt, 'beam_ledger', 'g'), (4, 4))
                self.assertEqual(self.pair(receipt, 'coil_ledger', 'J')[0], [6, 4, 2, 0][index])
                self.assertEqual(self.pair(receipt, 'coil_ledger', 'H_next')[0], ['21/2', '19/2', 7, 4][index])
                self.assertEqual(receipt['snapshot']['coil']['A']['hot'], index < 3)
            self.assertEqual(audit.audit(reopened, 'demo-hot')['cumulative_energy'], 0)

    def test_touchdown_unload_verify_fault_and_restart(self):
        smooth = self.run_case('smooth')
        self.assertEqual(self.pair(smooth[1], 'beam_ledger', 'g'), (6, 2))
        first, second, third, *_ = self.run_case('restart', 5)
        self.assertEqual(self.bus(first, 'Q'), (8,))
        self.assertEqual(self.vehicle(first, 'x', 'v'), (1, 1))
        self.assertEqual(self.pair(second, 'beam_ledger', 'L'), (0, 8))
        self.assertEqual(self.pair(second, 'beam_ledger', 'g'), (6, 1))
        self.assertEqual(self.pair(second, 'beam_ledger', 'b_next'), (-1, 1))
        self.assertEqual(self.pair(second, 'beam_ledger', 'r_next'), (-1, 1))
        self.assertEqual(self.vehicle(second, 'state', 'x', 'v'), ('LATCHED', 1, 0))
        self.assertEqual(self.bus(second, 'Q', 'power'), (0, 0))
        self.assertEqual(self.pair(third, 'beam_ledger', 'g'), (7, 4))
        self.assertEqual(third['evidence']['unloads']['vehicle'], {'W_before': 8, 'W_after': 0})
        calls = []

        def fault(table, tick, entity):
            calls.append((table, tick, entity))
            if table == 'coil_ledger':
                raise sqlite3.OperationalError('injected write failure')

        fixture = self.cases['restart']
        with store.Store(self.path, fault=fault) as failing:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'injected'):
                failing.step('sim', fixture['steps'][5])
        self.assertEqual(calls[-1], ('coil_ledger', 6, 'A'))
        with store.Store(self.path) as reopened:
            state = reopened.show('demo-restart')
            self.assertEqual((state['revision'], state['snapshot']['vehicle']['count']), (5, 0))
            for table in store.TABLES:
                self.assertEqual(reopened.entities(table, 'demo-restart', 6), {})
            sixth = reopened.step('sim', fixture['steps'][5])
            self.assertEqual(reopened.step('sim', fixture['steps'][5]), sixth)
            seventh = reopened.step('sim', fixture['steps'][6])
            eighth = reopened.step('sim', fixture['steps'][7])
            self.assertEqual(self.vehicle(seventh, 'state', 'x', 'qualifying_ticks'), ('ARMED', 1, [6, 7]))
            self.assertEqual(self.vehicle(eighth, 'state', 'W', 'x', 'count'), ('RUNNING', 0, 2, 0))
            self.assertEqual(self.bus(eighth, 'Q', 'cumulative_energy'), (8, 16))
            self.assertTrue(audit.audit(reopened, 'demo-restart')['ok'])
        for tick, vibration, count in zip(range(4, 8),
                [('-1/2', '-3/2'), (0, -1), ('1/4', '-1/4'), ('1/4', '1/4')], [0, 0, 1, 2]):
            row = self.store.show('demo-restart', tick)['receipt']
            self.assertEqual(self.pair(row, 'beam_ledger', 'r_next'), tuple(vibration))
            self.assertEqual(self.vehicle(row, 'count'), (count,))

    def test_hold_and_illegal_actions(self):
        receipts = self.run_case('hold-reset')
        self.assertEqual([self.vehicle(r, 'count')[0] for r in receipts[5:]], [1, 0, 1])
        fixture = self.cases['restart']
        self.run_case('restart', 2)
        event = copy.deepcopy(fixture['steps'][2])
        event['payload']['action'] = 'RUN'
        with self.assertRaisesRegex(inputs.Rejected, 'ACTION_NOT_ALLOWED'):
            self.store.step('sim', event)
        self.assertEqual(self.store.show(event['scene_id'])['revision'], 2)

    def test_independent_coil_drive_and_beam(self):
        cold, = self.run_case('coil-cold')
        hot, = self.run_case('coil-hot')
        for row in (cold, hot):
            self.assertEqual(tuple(row['evidence']['coil_ledger']['A'][key] for key in ('J','F','margin')), (8,4,0))
        self.assertEqual(self.pair(hot, 'coil_ledger', 'H_next')[0], 8)
        self.assertEqual(self.pair(hot, 'coil_ledger', 'hot_next')[0], True)
        good, = self.run_case('drive-ok')
        bad, = self.run_case('drive-dropout')
        emf, = self.run_case('drive-back-emf')
        zero, = self.run_case('drive-zero')
        self.assertEqual(self.bus(good, 'Q', 'power'), (6, 24))
        self.assertEqual(self.bus(bad, 'Q', 'power'), (3, 12))
        self.assertEqual(self.pair(emf, 'segments', 'c'), (1, 1))
        self.assertEqual(self.bus(emf, 'Q', 'power'), (0, 6))
        self.assertIn('BACK_EMF', emf['reasons'])
        self.assertEqual(self.bus(zero, 'Q', 'power'), (0, 0))
        for name, gap, contact in [('beam-ok', 2, False), ('beam-contact', 1, True)]:
            row, = self.run_case(name)
            self.assertEqual(self.pair(row, 'beam_ledger', 'g'), (6, gap))
            self.assertEqual('CONTACT' in row['reasons'], contact)
        event = copy.deepcopy(self.cases['coil-hot']['steps'][0])
        event.update(event_id='ground', expected_revision=1, tick=2)
        event['payload']['g']['B'] = 0
        row = self.store.step('coil', event)
        self.assertEqual(self.pair(row, 'coil_ledger', 'J'), (0, 0))
        self.assertEqual(self.pair(row, 'coil_ledger', 'g'), (4, 0))
        self.assertIn('THERMAL_DERATE', row['reasons'])

    def test_idempotency_revision_and_mode(self):
        fixture = copy.deepcopy(self.cases['drive-ok'])
        seed, (event,) = fixture['seed'], fixture['steps']
        initial = self.store.seed(seed)
        first = self.store.step('drive', event)
        self.assertEqual(self.store.seed(seed), initial)
        event['payload']['x'] = '18/2'
        self.assertEqual(self.store.step('drive', event), first)
        event['payload']['P'] = 1
        with self.assertRaisesRegex(inputs.Rejected, 'IDEMPOTENCY_CONFLICT'):
            self.store.step('drive', event)
        event['event_id'] = 'late'
        for revision, tick in [(1, 1), (1, 3), (0, 2)]:
            event.update(expected_revision=revision, tick=tick)
            with self.assertRaisesRegex(inputs.Rejected, 'REVISION_CONFLICT'):
                self.store.step('drive', event)
        other = copy.deepcopy(self.cases['beam-ok']['steps'][0])
        other['scene_id'] = event['scene_id']
        with self.assertRaisesRegex(inputs.Rejected, 'WRONG_MODE'):
            self.store.step('beam', other)
        seed['scene_id'] = 'other'
        with self.assertRaisesRegex(inputs.Rejected, 'IDEMPOTENCY_CONFLICT'):
            self.store.seed(seed)

    def test_competing_connections(self):
        fixture = self.cases['drive-ok']
        self.store.seed(fixture['seed'])
        barrier = Barrier(2, timeout=5)
        answers = []

        def submit(index):
            with store.Store(self.path) as connection:
                barrier.wait()
                event = dict(fixture['steps'][0], event_id=f'competition-{index}')
                try:
                    answers.append(connection.step('drive', event)['revision'])
                except inputs.Rejected as error:
                    answers.append(str(error))

        threads = [Thread(target=submit, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(8)
        self.assertCountEqual(answers, [1, 'REVISION_CONFLICT'])
        self.assertTrue(audit.audit(self.store, fixture['seed']['scene_id'])['ok'])

    def test_end_history_and_audit_pollution(self):
        fixture = copy.deepcopy(self.cases['overlap'])
        fixture['seed']['state'].update(x=19, v=4)
        self.store.seed(fixture['seed'])
        first = self.store.step('sim', fixture['steps'][0])
        self.assertEqual(self.vehicle(first, 'x', 'v', 'state'), (20, 0, 'END'))
        self.assertEqual(self.bus(first, 'power', 'Q'), (24, '4/5'))
        self.assertEqual(self.store.step('sim', fixture['steps'][0]), first)
        with self.assertRaisesRegex(inputs.Rejected, 'TERMINAL'):
            self.store.step('sim', fixture['steps'][1])
        self.assertEqual(self.store.show('demo-overlap', 0)['snapshot']['vehicle']['x'], 19)
        self.assertEqual(self.store.show('demo-overlap', 0)['revision'], 1)
        snapshot = first['snapshot']
        snapshot['vehicle']['x'] = 19
        self.store.db.execute('UPDATE frames SET snapshot=? WHERE scene_id=? AND tick=1',
                              (inputs.dump(snapshot), 'demo-overlap'))
        self.assertTrue(audit.audit(self.store, 'demo-overlap', 0)['ok'])
        result = audit.audit(self.store, 'demo-overlap')
        self.assertEqual((result['ok'], result['tick'], result['object'], result['field']),
                         (False, 1, 'snapshot', 'vehicle.x'))
        self.assertEqual(self.store.show('demo-overlap')['snapshot']['vehicle']['x'], 19)

    def test_strict_input_and_migration_bounds(self):
        fixture = self.cases['beam-ok']
        self.store.seed(fixture['seed'])
        for raw in ('{"a":0,"a":1}', '{"a":1.0}', '{"a":NaN}'):
            with self.assertRaises(inputs.Rejected):
                inputs.parse(raw)
        for key, value in [('a', True), ('a', '10001/10000'), ('a', '1/0'), ('a', '1/-2'),
                           ('x', 21), ('W', -1), ('extra', 0)]:
            event = copy.deepcopy(fixture['steps'][0])
            event['payload'][key] = value
            with self.assertRaises(inputs.Rejected):
                self.store.step('beam', event)
        event = copy.deepcopy(fixture['steps'][0])
        del event['payload']['a']
        with self.assertRaises(inputs.Rejected):
            self.store.step('beam', event)
        first = self.store.step('beam', fixture['steps'][0])
        self.assertEqual(self.pair(first, 'beam_ledger', 'L'), (0, 8))
        event.update(event_id='empty', tick=2, expected_revision=1)
        event['payload'].update(W=0, Q=8, a=-4)
        second = self.store.step('beam', event)
        self.assertEqual(self.pair(second, 'beam_ledger', 'L'), (0, 0))
        bad_seed = self.cases['coil-hot']['seed']
        bad_seed['state']['hot']['A'] = True
        with self.assertRaisesRegex(inputs.Rejected, 'INVALID_HEAT_LOCK'):
            self.store.seed(bad_seed)

    def test_cli_demo_and_local_imports(self):
        for module in (audit, beam, coil, drive, sim, store):
            print(module.__file__)
            self.assertEqual(Path(module.__file__).resolve().parent, ROOT / 'floatbeam')
        first = demo(self.store)
        self.assertTrue(first['ok'])
        self.assertEqual(demo(self.store), first)
        def cli(*args, expected_code=0):
            output = StringIO()
            with redirect_stdout(output):
                code = main(['--db', str(self.path), *args])
            self.assertEqual(code, expected_code)
            return json.loads(output.getvalue())

        for name in ('coil-cold', 'drive-ok', 'beam-ok', 'cold'):
            with self.subTest(name=name):
                fixture = self.cases[name]
                file = self.path.with_suffix('.json')
                file.write_text(json.dumps(fixture['seed']), encoding='utf-8')
                self.assertEqual(cli('seed', '--file', str(file))['revision'], 0)
                file.write_text(json.dumps(fixture['steps'][0]), encoding='utf-8')
                result = cli(fixture['seed']['mode'], 'step', '--file', str(file))
                self.assertEqual(result, first['cases'][name]['receipts'][0])
        self.assertTrue(cli('audit', '--scene', 'demo-cold')['ok'])
        self.assertEqual(cli('show', '--scene', 'demo-cold', '--tick', '0')['tick'], 0)
        self.assertEqual(cli('show', '--scene', 'unknown', expected_code=2)['reason'], 'UNKNOWN_SCENE')

    def test_tick_cap_and_historical_idempotency(self):
        fixture = self.cases['drive-zero']
        self.store.seed(fixture['seed'])
        first = fixture['steps'][0]
        for tick in range(1, 257):
            self.store.step('drive', dict(first, tick=tick, expected_revision=tick-1, event_id=str(tick)))
        with self.assertRaisesRegex(inputs.Rejected, 'INVALID_INTEGER'):
            self.store.step('drive', dict(first, tick=257, expected_revision=256, event_id='257'))
        self.assertEqual(self.store.step('drive', dict(first, event_id='1'))['revision'], 1)
        self.assertEqual(self.store.show(first['scene_id'])['revision'], 256)

    def test_overlap_endpoints_and_commit_rollback(self):
        fixture = self.cases['drive-ok']
        self.store.seed(fixture['seed'])
        event = copy.deepcopy(fixture['steps'][0])
        event['payload'].update(x=8, available={'A': True, 'B': False})
        first = self.store.step('drive', event)
        self.assertEqual(self.pair(first, 'segments', 'w'), (1, 0))
        self.assertNotIn('SEGMENT_DOWN', first['reasons'])
        event.update(event_id='at-ten', tick=2, expected_revision=1)
        event['payload']['x'] = 10

        def defer_invalid_reference(table, tick, entity):
            if table == 'bus':
                failing.db.execute('PRAGMA defer_foreign_keys=ON')
                failing.db.execute('INSERT INTO bus VALUES (?,?,?,?)',
                                   (event['scene_id'], 3, 'orphan', '{}'))

        with store.Store(self.path, fault=defer_invalid_reference) as failing:
            with self.assertRaises(sqlite3.IntegrityError):
                failing.step('drive', event)
        self.assertEqual(self.store.show(event['scene_id'])['revision'], 1)
        self.assertEqual(self.store.entities('bus', event['scene_id'], 2), {})
        second = self.store.step('drive', event)
        self.assertEqual(self.pair(second, 'segments', 'w'), (0, 1))
        self.assertEqual(self.bus(second, 'energy', 'cumulative_energy'), (0, 24))
        self.assertIn('SEGMENT_DOWN', second['reasons'])
        self.assertTrue(audit.audit(self.store, event['scene_id'])['ok'])
