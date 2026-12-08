import json
import unittest
from fractions import Fraction
from io import StringIO
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from floatbeam import docking, inputs, store
from floatbeam.__main__ import main
from floatbeam.inputs import Rejected


def seed_doc(scene, profile=None, x=7, v=2):
    return {'scene_id': scene, 'event_id': 'seed-' + scene, 'expected_revision': 0,
            'rules_version': 1, 'mode': 'sim',
            'state': {'x': x, 'v': v, 'W': 8, 'Q': 0,
                      'I': {'A': 0, 'B': 0}, 'H': {'A': 0, 'B': 0},
                      'hot': {'A': False, 'B': False},
                      'b': {'A': 0, 'B': 0}, 'r': {'A': 0, 'B': 0},
                      'profile': profile or {}}}


def flat_doc(scene, dock='d1', budget=12):
    return {'scene_id': scene, 'dock_id': dock, 'line': 9, 'energy_budget': budget,
            'a': 0, 'U': {'A': 0, 'B': 0}, 'P': 32,
            'beats': [{'D': [0, 4]}, {'D': [0, 4]}, {'D': [0, 8]}, {'D': [0]}, {'D': [0]}],
            'tracks': [{'track_id': 't0', 'reveals': ['both'] * 5}]}


def step_doc(scene, tick, revision, gear, reveal='both', dock='d1', eid=None):
    return {'scene_id': scene, 'dock_id': dock, 'event_id': eid or f'e{tick}',
            'tick': tick, 'expected_revision': revision, 'D': gear, 'reveal': reveal}


class DockingTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'dock.sqlite'
        self.store = store.Store(self.path)
        self.addCleanup(self.store.db.close)
        self.store.init()

    def guarantees(self, scene):
        return [tuple(sorted(p['guarantee'].items())) for p in self.store.query_dock(scene)['policies']]

    def test_flat_slip_two_pareto_policies(self):
        self.store.seed(seed_doc('flat'))
        self.store.open_dock(flat_doc('flat'))
        query = self.store.query_dock('flat')
        # 早交台 tick4/能耗12 与 省能 tick5/能耗8 互不支配，默认先保交台时刻
        self.assertEqual(self.guarantees('flat'),
                         [(('energy', 12), ('handover_tick', 4)),
                          (('energy', 8), ('handover_tick', 5))])
        self.assertEqual(query['latest_handover_tick'], 5)
        self.assertEqual(query['max_energy'], 12)
        self.assertEqual(query['recommended']['guarantee'],
                         {'handover_tick': 4, 'energy': 12})
        early, late = query['policies']
        self.assertEqual([r['D'] for r in early['maneuvers']['t0']], [4, 0, 0, 0, 0])
        self.assertEqual([r['D'] for r in late['maneuvers']['t0']], [0, 0, 8, 0, 0])
        # 查询不推进台账
        self.assertEqual(self.store.show('flat')['revision'], 0)
        # 稳定原则：先保交台时刻（先让接班台架尽早腾台），再为下一组省能量
        self.assertEqual(query['principle'], 'earliest_handover_then_energy')
        ticks = [p['guarantee']['handover_tick'] for p in query['policies']]
        self.assertEqual(ticks, sorted(ticks))
        self.assertEqual(query['policies'][0]['guarantee']['handover_tick'], min(ticks))

    def test_profile_contact_removes_early_policy(self):
        profile = {'8': {'A': 0, 'B': '-5/2'}}
        self.store.seed(seed_doc('prof8', profile=profile))
        self.store.open_dock(flat_doc('prof8'))
        query = self.store.query_dock('prof8')
        self.assertEqual(self.guarantees('prof8'),
                         [(('energy', 8), ('handover_tick', 5))])
        # 早交台首拍仍到 17/2，但第二拍 B 端气隙恰为 1 触地
        slip = self.store._hydrate_slip(self.store._dock_row('prof8'))
        root = docking.snapshot_state(self.store.show('prof8', 0)['snapshot'])
        state1, evidence1 = docking.settle(slip, docking._copy_state(root), 4, 'both')
        self.assertEqual(state1['vehicle']['x'], Fraction(17, 2))
        state2, evidence2 = docking.settle(slip, docking._copy_state(state1), 0, 'both')
        self.assertIsNone(state2)
        self.assertTrue(evidence2['contact'])

    def test_rejected_beat_does_not_advance_ledger(self):
        self.store.seed(seed_doc('flat'))
        self.store.open_dock(flat_doc('flat'))
        first = self.store.dock_step(step_doc('flat', 1, 0, 0))
        self.assertEqual((first['snapshot']['vehicle']['x'], first['snapshot']['vehicle']['v']), (8, 1))
        # 第二拍 D=4 单独合法但无续报：报零停在 35/4，报 8 越线且耗尽额度
        with self.assertRaisesRegex(Rejected, 'DOCKING_NO_CONTINUATION'):
            self.store.dock_step(step_doc('flat', 2, 1, 4, eid='bad'))
        self.assertEqual(self.store.show('flat')['revision'], 1)
        # 原首拍回执与修订仍可查询，成功请求重送取回原回执
        self.assertEqual(self.store.dock_step(step_doc('flat', 1, 0, 0)), first)
        # 改报零后走完 8,0,0
        self.store.dock_step(step_doc('flat', 2, 1, 0))
        self.store.dock_step(step_doc('flat', 3, 2, 8))
        fourth = self.store.dock_step(step_doc('flat', 4, 3, 0))
        self.assertEqual((fourth['snapshot']['vehicle']['x'],
                          fourth['snapshot']['vehicle']['v']), (9, 0))
        # 第四拍结束已停稳但靠台单仍在办理中
        self.assertEqual(self.store.query_dock('flat')['status'], 'open')
        history = self.store._dock_history('flat')
        self.assertEqual(history[-1]['docking_status'], 'in_progress')
        # 第五拍落账后才可查到交台与累计实耗 8
        self.store.dock_step(step_doc('flat', 5, 4, 0))
        view = self.store.query_dock('flat')
        self.assertEqual(view['status'], 'handed_over')
        self.assertEqual(view['certificate']['handover_tick'], 5)
        self.assertEqual(view['certificate']['energy_used'], 8)

    def test_normal_sim_step_must_obey_open_slip(self):
        self.store.seed(seed_doc('flat'))
        self.store.open_dock(flat_doc('flat'))
        illegal = {'scene_id': 'flat', 'event_id': 'wild', 'tick': 1, 'expected_revision': 0,
                   'payload': {'action': 'RUN', 'a': 0, 'U': {'A': 0, 'B': 0}, 'D': 8, 'P': 32,
                               'available': {'A': True, 'B': True}}}
        with self.assertRaisesRegex(Rejected, 'DOCKING_BREACH'):
            self.store.step('sim', illegal)
        self.assertEqual(self.store.show('flat')['revision'], 0)

    def test_normal_steps_resume_after_handover(self):
        self.store.seed(seed_doc('flat'))
        self.store.open_dock(flat_doc('flat'))
        for tick, (revision, gear) in enumerate([(0, 0), (1, 0), (2, 8), (3, 0), (4, 0)], 1):
            self.store.dock_step(step_doc('flat', tick, revision, gear))
        self.assertEqual(self.store.query_dock('flat')['status'], 'handed_over')
        normal = {'scene_id': 'flat', 'event_id': 'after', 'tick': 6, 'expected_revision': 5,
                  'payload': {'action': 'RUN', 'a': 0, 'U': {'A': 0, 'B': 0}, 'D': 0, 'P': 32,
                              'available': {'A': True, 'B': True}}}
        self.assertEqual(self.store.step('sim', normal)['revision'], 6)
        # 交台凭证保留
        self.assertEqual(self.store.query_dock('flat')['certificate']['handover_tick'], 5)

    def _open_four(self, scene, dock):
        self.store.seed(seed_doc(scene, x='17/2', v=0))
        doc = {'scene_id': scene, 'dock_id': dock, 'line': 9, 'energy_budget': 8,
               'a': 0, 'U': {'A': 0, 'B': 0}, 'P': 32,
               'beats': [{'D': [0]}, {'D': [6, 8]}, {'D': [0]}, {'D': [0]}],
               'tracks': [{'track_id': 'tb', 'reveals': ['both', 'both', 'both', 'both']},
                          {'track_id': 'ta', 'reveals': ['both', 'A', 'both', 'both']}]}
        self.store.open_dock(doc)
        return doc

    def test_four_beat_branching_policy(self):
        self._open_four('four', 'd4')
        query = self.store.query_dock('four')
        self.assertEqual(len(query['policies']), 1)
        policy = query['policies'][0]
        self.assertEqual(policy['guarantee'], {'handover_tick': 4, 'energy': 6})
        tree = policy['tree']
        # 首拍共用决定 D=0
        self.assertEqual(tree['1:->both']['D'], 0)
        # 第二拍按揭晓分流：双段选 6，只剩 A 选 8
        self.assertEqual(tree['2:both>both']['D'], 6)
        self.assertEqual(tree['2:both>A']['D'], 8)
        # 续报查询给出同样的可行性分界
        self.store.dock_step(step_doc('four', 1, 0, 0, dock='d4'))
        view = self.store.query_dock('four')
        self.assertTrue(next(c for c in view['continuation']['both'] if c['D'] == 6)['feasible'])
        self.assertFalse(next(c for c in view['continuation']['both'] if c['D'] == 8)['feasible'])
        self.assertTrue(next(c for c in view['continuation']['A'] if c['D'] == 8)['feasible'])
        self.assertFalse(next(c for c in view['continuation']['A'] if c['D'] == 6)['feasible'])

    def _run_reveal_order(self, scene, reveal, gear):
        self._open_four(scene, 'dk-' + scene)
        self.store.dock_step(step_doc(scene, 1, 0, 0, dock='dk-' + scene))
        wrong = 6 if reveal == 'A' else 8
        with self.assertRaises(Rejected):
            self.store.dock_step(step_doc(scene, 2, 1, wrong, reveal, dock='dk-' + scene, eid='bad'))
        self.assertEqual(self.store.show(scene)['revision'], 1)
        self.store.dock_step(step_doc(scene, 2, 1, gear, reveal, dock='dk-' + scene))
        self.store.dock_step(step_doc(scene, 3, 2, 0, dock='dk-' + scene))
        last = self.store.dock_step(step_doc(scene, 4, 3, 0, dock='dk-' + scene))
        self.assertEqual((last['snapshot']['vehicle']['x'], last['snapshot']['vehicle']['v']), (9, 0))
        cert = self.store.query_dock(scene)['certificate']
        self.assertEqual((cert['handover_tick'], cert['energy_used']), (4, 6))

    def test_both_reveal_orders_settle_on_own_ledgers(self):
        self._run_reveal_order('order-both', 'both', 6)
        self._run_reveal_order('order-a', 'A', 8)

    def test_information_set_causality(self):
        self.store.seed(seed_doc('cau', x='17/2', v=0))
        doc = {'scene_id': 'cau', 'dock_id': 'dc', 'line': 9, 'energy_budget': 8,
               'a': 0, 'U': {'A': 0, 'B': 0}, 'P': 32,
               'beats': [{'D': [0]}, {'D': [6, 8]}, {'D': [0, 4]}, {'D': [0]}],
               'tracks': [{'track_id': 't1', 'reveals': ['both', 'both', 'both', 'both']},
                          {'track_id': 't2', 'reveals': ['both', 'both', 'A', 'both']}]}
        self.store.open_dock(doc)
        tree = self.store.query_dock('cau')['policies'][0]['tree']
        # 前两拍两条轨迹历史相同，必须共用决定（每拍仅一个节点）
        self.assertEqual(sum(1 for key in tree if key.startswith('1:')), 1)
        self.assertEqual(sum(1 for key in tree if key.startswith('2:')), 1)
        # 第三拍掉段揭晓后才分化为两个信息集节点（未来掉段未提前使用）
        self.assertEqual(sum(1 for key in tree if key.startswith('3:')), 2)

    def test_reopen_mid_slip_keeps_history_and_continuation(self):
        self.store.seed(seed_doc('reopen'))
        self.store.open_dock(flat_doc('reopen', dock='dr'))
        self.store.dock_step(step_doc('reopen', 1, 0, 0, dock='dr'))
        path = self.path
        self.store.db.close()
        with store.Store(path) as reopened:
            query = reopened.query_dock('reopen')
            self.assertEqual((query['revision'], query['posted_ticks']), (1, 1))
            self.assertFalse(next(c for c in query['continuation']['both']
                                  if c['D'] == 4)['feasible'])
            self.assertTrue(next(c for c in query['continuation']['both']
                                 if c['D'] == 0)['feasible'])
            for tick, revision, gear in [(2, 1, 0), (3, 2, 8), (4, 3, 0), (5, 4, 0)]:
                reopened.dock_step(step_doc('reopen', tick, revision, gear, dock='dr'))
            cert = reopened.query_dock('reopen')['certificate']
            self.assertEqual((cert['handover_tick'], cert['energy_used']), (5, 8))

    def test_infeasible_slip_rejected_at_open(self):
        # 没有任何合法档位能在两拍内到刻线并完成静置检查
        self.store.seed(seed_doc('stuck'))
        doc = {'scene_id': 'stuck', 'dock_id': 'ds', 'line': 9, 'energy_budget': 1,
               'a': 0, 'U': {'A': 0, 'B': 0}, 'P': 32,
               'beats': [{'D': [0]}, {'D': [0]}],
               'tracks': [{'track_id': 't0', 'reveals': ['both', 'both']}]}
        with self.assertRaisesRegex(Rejected, 'DOCKING_INFEASIBLE'):
            self.store.open_dock(doc)
        self.assertIsNone(self.store._dock_row('stuck'))

    def test_cli_open_query_step_and_idempotency(self):
        def cli(*args, payload=None, expected_code=0):
            if payload is not None:
                file = Path(self.temp.name) / 'req.json'
                file.write_text(json.dumps(payload), encoding='utf-8')
                args = (*args, '--file', str(file))
            output = StringIO()
            with redirect_stdout(output):
                code = main(['--db', str(self.path), *args])
            self.assertEqual(code, expected_code)
            return json.loads(output.getvalue())

        cli('seed', payload=seed_doc('cli'))
        doc = flat_doc('cli', dock='dc')
        opened = cli('dock', 'open', payload=doc)
        self.assertEqual(opened['status'], 'open')
        query = cli('dock', 'query', '--scene', 'cli')
        self.assertEqual(len(query['policies']), 2)
        receipt = cli('dock', 'step', payload=step_doc('cli', 1, 0, 0, dock='dc'))
        self.assertEqual(receipt['snapshot']['vehicle']['x'], 8)
        again = cli('dock', 'step', payload=step_doc('cli', 1, 0, 0, dock='dc'))
        self.assertEqual(again, receipt)
        # 未开靠台单的场景查询拒绝
        cli('seed', payload=seed_doc('nodock'))
        self.assertEqual(cli('dock', 'query', '--scene', 'nodock', expected_code=2)['reason'],
                         'DOCKING_NOT_FOUND')
        self.assertEqual(cli('dock', 'query', '--scene', 'missing', expected_code=2)['reason'],
                         'UNKNOWN_SCENE')


if __name__ == '__main__':
    unittest.main()
