import copy
import unittest
from fractions import Fraction
from tempfile import TemporaryDirectory
from pathlib import Path

from floatbeam import audit, inputs, sim, store, supply
from floatbeam.inputs import ENDS


def shared_seed(scene, *, heat=0, profile=None):
    return {
        'scene_id': scene, 'event_id': 'seed-' + scene, 'expected_revision': 0,
        'rules_version': 1, 'mode': 'sim',
        'state': {'shared_supply': True, 'x': 0, 'v': 0, 'W': 4, 'Q': 0,
                  'I': {'A': 4, 'B': 4}, 'H': {'A': heat, 'B': heat},
                  'hot': {'A': False, 'B': False},
                  'b': {'A': 0, 'B': 0}, 'r': {'A': 1, 'B': 1},
                  'profile': profile if profile is not None
                  else {'0': {'A': -3, 'B': -3}}}}


def run_event(scene, tick, rev, *, a=0, U=6, D=8, P=12, action='RUN'):
    return {'scene_id': scene, 'event_id': f'e{tick}', 'tick': tick,
            'expected_revision': rev,
            'payload': {'action': action, 'a': a,
                        'U': {'A': U, 'B': U} if action == 'RUN' else {'A': 0, 'B': 0},
                        'D': D if action == 'RUN' else 0, 'P': P,
                        'available': {'A': True, 'B': True}}}


class SharedSupply(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'shared.sqlite'
        self.db = store.Store(self.path)
        self.addCleanup(self.db.db.close)
        self.db.init()

    def open_fresh(self):
        reopened = store.Store(self.path)
        self.addCleanup(reopened.db.close)
        return reopened

    def seed_and_first(self, scene='shared', **seed_kwargs):
        self.db.seed(shared_seed(scene, **seed_kwargs))
        first = self.db.step('sim', run_event(scene, 1, 0))
        return first

    def pair(self, receipt, table, field):
        return tuple(receipt['evidence'][table][end][field] for end in 'AB')

    def supply_row(self, receipt):
        return receipt['evidence']['supply']['main']

    def test_first_beat_thrust_first_selection(self):
        first = self.seed_and_first()
        row = self.supply_row(first)
        self.assertEqual(row['outcome'], 'selected')
        self.assertEqual(row['policy'], supply.THRUST_FIRST)
        # 优先实推：双端各降到 3 A，交付 6 N，车走到 1/2 m
        self.assertEqual(row['targets'], {'A': 3, 'B': 3})
        self.assertEqual(self.pair(first, 'coil_ledger', 'J'), (3, 3))
        self.assertEqual(self.pair(first, 'coil_ledger', 'margin'), ('1/4', '1/4'))
        self.assertEqual(row['coil_power'], 6)
        self.assertEqual(row['traction_power'], 6)
        self.assertEqual(row['total_power'], 12)
        self.assertEqual(first['evidence']['bus']['main']['Q'], 6)
        self.assertEqual(tuple(first['snapshot']['vehicle'][key] for key in ('x', 'v')),
                         ('1/2', '1/2'))
        self.assertEqual(first['snapshot']['vehicle']['state'], 'RUNNING')
        self.assertTrue(audit.audit(self.db, 'shared')['ok'])

    def test_margin_first_policy_picks_six_amps(self):
        # 对照原则：优先裕量选 (6,6)，牵引实推为零，车留在原位
        magnets = {end: {'I': Fraction(4), 'H': Fraction(0), 'hot': False} for end in ENDS}
        gaps = {end: Fraction(2) for end in ENDS}
        loads = {end: Fraction(2) for end in ENDS}
        payload = {'a': Fraction(0), 'U': {end: Fraction(6) for end in ENDS},
                   'D': Fraction(8), 'P': Fraction(12),
                   'available': {end: True for end in ENDS}}
        decision, _ = supply.evaluate(magnets, gaps, loads, payload,
                                      x=Fraction(0), v=Fraction(0),
                                      policy=supply.MARGIN_FIRST)
        choice = decision['choice']
        self.assertEqual(choice['targets'], {'A': 6, 'B': 6})
        self.assertEqual(self._J(choice), (6, 6))
        self.assertEqual(choice['bus']['Q'], 0)
        # 生产原则在同一组输入上选 (3,3)
        production, _ = supply.evaluate(magnets, gaps, loads, payload,
                                        x=Fraction(0), v=Fraction(0))
        self.assertEqual(production['choice']['targets'], {'A': 3, 'B': 3})
        self.assertEqual(production['choice']['bus']['Q'], 6)

    @staticmethod
    def _J(choice):
        return tuple(choice['ledgers'][end]['J'] for end in ENDS)

    def test_second_beat_touchdown_after_load_migration(self):
        first = self.seed_and_first()
        self.assertEqual(first['snapshot']['vehicle']['Q'], 6)
        second = self.db.step('sim', run_event('shared', 2, 1))
        protection = second['evidence']['protection']['vehicle']
        # 首拍实推迁载，B 端气隙降到 1 mm 并触地抱停
        self.assertEqual(self.pair(second, 'beam_ledger', 'g'), (3, 1))
        self.assertEqual(protection['contact_ends'], ['B'])
        self.assertEqual(protection['after']['state'], 'LATCHED')
        # 停在进拍位置（不滑行），双铁硬切、牵引归零
        self.assertEqual(protection['after']['x'], '1/2')
        self.assertEqual(self.pair(second, 'coil_ledger', 'J'), (0, 0))
        self.assertEqual(second['evidence']['bus']['main']['Q'], 0)
        self.assertEqual(second['evidence']['bus']['main']['power'], 0)
        self.assertEqual(self.supply_row(second)['outcome'], 'contact')
        self.assertIn('CONTACT', second['reasons'])
        self.assertNotIn('SUPPLY_HOLD', second['reasons'])
        self.assertTrue(audit.audit(self.db, 'shared')['ok'])

    def test_reduced_power_supply_hold_then_recovery(self):
        first = self.seed_and_first('rec')
        q1 = Fraction(first['snapshot']['vehicle']['Q'])
        # 关闭重开库后续报：a 取首拍实推力负一半，P 降到 5 W
        db = self.open_fresh()
        second = db.step('sim', run_event('rec', 2, 1, a=int(-q1 / 2), P=5))
        row = self.supply_row(second)
        self.assertEqual(row['outcome'], 'supply_hold')
        # 两端气隙仍为 2 mm，至少各取 3 A 才能托住，5 W 不够 -> 抱停
        self.assertEqual(self.pair(second, 'beam_ledger', 'g'), (2, 2))
        self.assertEqual(row['total_power'], 0)
        self.assertEqual(row['coil_power'], 0)
        self.assertEqual(row['traction_power'], 0)
        self.assertEqual(second['evidence']['bus']['main']['Q'], 0)
        self.assertEqual(second['snapshot']['vehicle']['state'], 'LATCHED')
        self.assertEqual(second['snapshot']['vehicle']['x'], '1/2')
        self.assertIn('SUPPLY_HOLD', second['reasons'])
        # 抱停当拍温升按硬切电流（零）结算，首拍实绩保留
        self.assertEqual(self.pair(second, 'coil_ledger', 'H_next'), (0, 0))
        self.assertEqual(second['evidence']['bus']['main']['cumulative_energy'], 6)

        # P 恢复 12 W 再报 RUN 仍被拒绝，查询停在抱停拍
        with self.assertRaisesRegex(inputs.Rejected, 'ACTION_NOT_ALLOWED'):
            db.step('sim', run_event('rec', 3, 2, P=12))
        self.assertEqual(db.show('rec')['revision'], 2)

        # 卸载后连续三拍零指令 VERIFY：首拍残振超限，后两拍转 ARMED
        db.step('sim', run_event('rec', 3, 2, action='UNLOAD'))
        outcomes = []
        for tick in (4, 5, 6):
            receipt = db.step('sim', run_event('rec', tick, tick - 1, action='VERIFY'))
            verify = receipt['evidence']['protection']['vehicle']['verification']
            outcomes.append((verify['passed'], receipt['snapshot']['vehicle']['state']))
        self.assertEqual(outcomes, [(False, 'LATCHED'), (True, 'LATCHED'), (True, 'ARMED')])
        final = db.show('rec')
        self.assertEqual(final['snapshot']['vehicle']['qualifying_ticks'], [5, 6])
        # 全程保留已交付首拍实绩
        self.assertEqual(final['records']['bus']['main']['cumulative_energy'], 6)
        self.assertTrue(audit.audit(db, 'rec')['ok'])

    def test_supply_hold_distinguished_from_contact_and_thermal(self):
        # 供电抱停
        first = self.seed_and_first('hold')
        db = self.open_fresh()
        q1 = Fraction(first['snapshot']['vehicle']['Q'])
        hold = db.step('sim', run_event('hold', 2, 1, a=int(-q1 / 2), P=5))
        self.assertEqual(self.supply_row(hold)['outcome'], 'supply_hold')
        self.assertIn('SUPPLY_HOLD', hold['reasons'])
        self.assertNotIn('CONTACT', hold['reasons'])
        self.assertNotIn('THERMAL_INTERLOCK', hold['reasons'])

        # 触地：独立场景第二拍，supply 行标 contact
        self.seed_and_first('touch')
        touch = self.db.step('sim', run_event('touch', 2, 1))
        self.assertEqual(self.supply_row(touch)['outcome'], 'contact')
        self.assertIn('CONTACT', touch['reasons'])
        self.assertNotIn('SUPPLY_HOLD', touch['reasons'])

        # 热联锁
        near = self._near_lock('near')
        self.assertEqual(self.supply_row(near)['outcome'], 'thermal_interlock')
        self.assertIn('THERMAL_INTERLOCK', near['reasons'])
        self.assertNotIn('SUPPLY_HOLD', near['reasons'])

    def _near_lock(self, scene):
        self.db.seed(shared_seed(scene, heat='31/4',
                                 profile={'0': {'A': -3, 'B': -1}}))
        return self.db.step('sim', run_event(scene, 1, 0))

    def test_near_heat_lock_changes_interlock_with_selection(self):
        # 同一选档 (3,6)：冷态正常交付牵引；接近热锁时 B 端入锁，牵引联锁切断
        cool = self.seed_and_first(
            'cool', profile={'0': {'A': -3, 'B': -1}})
        self.assertEqual(self.supply_row(cool)['targets'], {'A': 3, 'B': 6})
        self.assertEqual(cool['evidence']['protection']['vehicle']['hot_ends'], [])
        self.assertEqual(cool['evidence']['bus']['main']['Q'], 3)
        self.assertEqual(self.supply_row(cool)['outcome'], 'selected')

        near = self._near_lock('near')
        row = self.supply_row(near)
        self.assertEqual(row['targets'], {'A': 3, 'B': 6})  # 实际选档相同
        self.assertEqual(near['evidence']['protection']['vehicle']['hot_ends'], ['B'])
        # 热锁从实际选择的电流算出：B 端 31/4 + 36/8 - 3 = 37/4 >= 8
        self.assertEqual(near['evidence']['coil_ledger']['B']['H_next'], '37/4')
        self.assertEqual(near['evidence']['coil_ledger']['B']['hot_next'], True)
        # 仍带磁结算（线圈实流不变），但按原联锁切断牵引
        self.assertEqual(self.pair(near, 'coil_ledger', 'J'), (3, 6))
        self.assertEqual(near['evidence']['bus']['main']['Q'], 0)
        self.assertEqual(near['evidence']['bus']['main']['power'], 0)
        self.assertEqual(row['coil_power'], 9)
        self.assertIn('THERMAL_INTERLOCK', near['reasons'])
        self.assertTrue(audit.audit(self.db, 'near')['ok'])
        self.assertTrue(audit.audit(self.db, 'cool')['ok'])

    def test_slew_limit_low_target_still_draws_current(self):
        # 进拍 I=8，目标即便为 0，斜率限幅仍抽 6 A，占满整车功率
        seed = shared_seed('slew')
        seed['state']['I'] = {'A': 8, 'B': 8}
        self.db.seed(seed)
        receipt = self.db.step('sim', run_event('slew', 1, 0, U=2))
        row = self.supply_row(receipt)
        self.assertEqual(self.pair(receipt, 'coil_ledger', 'J'), (6, 6))
        self.assertEqual(row['coil_power'], 12)
        self.assertEqual(row['traction_power'], 0)
        self.assertEqual(receipt['evidence']['bus']['main']['Q'], 0)
        self.assertTrue(audit.audit(self.db, 'slew')['ok'])

    def test_show_exposes_selection_currents_margins_and_powers(self):
        first = self.seed_and_first('show-scene')
        shown = self.db.show('show-scene', 1)
        self.assertEqual(shown['receipt'], first)
        row = shown['records']['supply']['main']
        self.assertEqual(row['requested'], {'A': 6, 'B': 6})
        self.assertEqual(row['targets'], {'A': 3, 'B': 3})
        self.assertEqual(set(row['coils']), set(ENDS))
        self.assertEqual(row['coils']['A']['J'], 3)
        self.assertEqual(row['coils']['A']['margin'], '1/4')
        self.assertEqual(row['coil_power'], 6)
        self.assertEqual(row['traction_power'], 6)
        self.assertEqual(row['total_power'], 12)
        self.assertTrue(row['candidates'])  # 全部候选档可查选档依据
        candidate = next(c for c in row['candidates']
                         if c['targets'] == {'A': 6, 'B': 6})
        self.assertEqual(candidate['J'], {'A': 6, 'B': 6})
        self.assertEqual(candidate['candidate_Q'], 0)

    def test_seed_flag_is_fixed_and_absent_flag_keeps_legacy_budget(self):
        # 不带开关：P 仍是牵引预算，无 supply 凭证，旧路径不变
        legacy = shared_seed('legacy')
        del legacy['state']['shared_supply']
        self.db.seed(legacy)
        receipt = self.db.step('sim', run_event('legacy', 1, 0))
        self.assertNotIn('supply', receipt['evidence'])
        # 旧路径 P=12 直接限牵引，线圈 U=6 不参与功率账
        self.assertEqual(receipt['evidence']['bus']['main']['P'], 12)
        self.assertTrue(audit.audit(self.db, 'legacy')['ok'])
        # 开关固定：种子快照带标记，逐拍延续
        first = self.seed_and_first('fixed')
        self.assertTrue(first['snapshot']['vehicle']['shared_supply'])
        self.assertTrue(self.db.show('fixed', 0)['snapshot']['vehicle']['shared_supply'])

    def test_fractional_target_remains_a_candidate(self):
        levels = supply.candidate_levels(Fraction(11, 2))
        self.assertEqual(levels, [0, 1, 2, 3, 4, 5, Fraction(11, 2)])


if __name__ == '__main__':
    unittest.main()
