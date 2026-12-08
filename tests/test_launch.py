"""核区间核验、标线签发与标线开场的标准库测试。

覆盖任务指定的两张单：

* 第一张单（原摆位 x=1/4，轨面 1/2 格 B 端 -2/-3，两拍 a=-2）：
  合格中心恰为 1/4、1/2、13/4；默认 nearest_seed 签 [0,1/2]（最小气隙 2），
  max_margin 选 [3,7/2]（最小气隙 4）；中心 3/4 的标线含起点 x=1，
  第二拍 B 端气隙恰为 1 触地。
* 第二张交叠区单（x=17/2，第 9 格 B 端 -2，首拍仅 A 段）：
  中心 33/4 不可贴（标线含 x=8，首拍实推 4 N 走到 9，次拍 B 气隙恰 1）；
  中心 17/2、35/4 可贴；x=17/2 首拍实推 3 N、走到 37/4，次拍 B 气隙 5/4。

另有 CLI/库的完整开场—拒改—幂等—续报—重开—audit 流程，以及同库无标线
旧场景自由报拍的回归。
"""

import copy
import json
import unittest
from contextlib import redirect_stdout
from fractions import Fraction as F
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from floatbeam import audit, launch, store as store_module
from floatbeam.__main__ import main
from floatbeam.demo import cases
from floatbeam.inputs import Rejected, parse

ROOT = Path(__file__).resolve().parents[1]


def run_payload(a=-2, avail=(True, True), d=5, p=32):
    return {
        'action': 'RUN', 'a': a,
        'U': {'A': 0, 'B': 0},
        'D': d, 'P': p,
        'available': {'A': avail[0], 'B': avail[1]},
    }


def seed_one():
    return {
        'scene_id': 'line-sheet1', 'event_id': 'seed-line-sheet1',
        'expected_revision': 0, 'rules_version': 1, 'mode': 'sim',
        'state': {
            'x': '1/4', 'v': 1, 'W': 8, 'Q': 4,
            'I': {'A': 0, 'B': 0}, 'H': {'A': 0, 'B': 0},
            'hot': {'A': False, 'B': False},
            'b': {'A': 0, 'B': 0}, 'r': {'A': 0, 'B': 0},
            'profile': {
                '1': {'A': 0, 'B': -2},
                '2': {'A': 0, 'B': -3},
            },
        },
    }


def sheet_one_app(line_id='sheet-one'):
    return {
        'line_id': line_id,
        'seed': seed_one(),
        'allowed': {'lo': 0, 'hi': '7/2'},
        'half_width': '1/4',
        'sheet': [run_payload(a=-2), run_payload(a=-2)],
    }


def seed_two():
    return {
        'scene_id': 'line-sheet2', 'event_id': 'seed-line-sheet2',
        'expected_revision': 0, 'rules_version': 1, 'mode': 'sim',
        'state': {
            'x': '17/2', 'v': 1, 'W': 8, 'Q': 0,
            'I': {'A': 0, 'B': 0}, 'H': {'A': 0, 'B': 0},
            'hot': {'A': False, 'B': False},
            'b': {'A': 0, 'B': 0}, 'r': {'A': 0, 'B': 0},
            'profile': {'9': {'A': 0, 'B': -2}},
        },
    }


def sheet_two_app(line_id='sheet-two'):
    return {
        'line_id': line_id,
        'seed': seed_two(),
        'allowed': {'lo': 8, 'hi': 9},
        'half_width': '1/4',
        'sheet': [
            run_payload(a=0, avail=(True, False)),
            run_payload(a=0, avail=(True, True)),
        ],
    }


def event(scene, event_id, tick, revision, payload):
    return {
        'scene_id': scene, 'event_id': event_id, 'tick': tick,
        'expected_revision': revision, 'payload': payload,
    }


class AssessmentTests(unittest.TestCase):
    def test_shipped_fixture_applications(self):
        for filename, cert, default_center, margin_center in [
            ('line_sheet1.json', ['1/4', '1/2', '13/4'], '1/4', '13/4'),
            ('line_sheet2.json', ['17/2', '35/4'], '17/2', '35/4'),
        ]:
            raw = parse((ROOT / 'fixtures' / filename).read_text(encoding='utf-8'))
            report = launch.evaluate(raw)
            self.assertEqual(
                [str(c) for c in report['certifiable_centers']], cert, filename)
            self.assertEqual(str(report['default']['center']), default_center, filename)
            self.assertEqual(str(report['max_margin_choice']['center']),
                             margin_center, filename)

    def test_sheet_one_centers_witnesses_and_defaults(self):
        app = launch.parse_application(sheet_one_app())
        report = launch.assess(app)
        rows = {row['center']: row for row in report['centers']}

        self.assertEqual(len(report['centers']), 13)
        self.assertEqual(
            [str(c) for c in report['certifiable_centers']],
            ['1/4', '1/2', '13/4'])

        # 公开稳定默认：尽量沿用教员原摆位 x=1/4，恰为中心 1/4。
        default = report['default']
        self.assertEqual(str(default['center']), '1/4')
        self.assertEqual(str(default['lo']), '0')
        self.assertEqual(str(default['hi']), '1/2')
        self.assertEqual(str(default['min_gap']), '2')
        self.assertEqual(str(default['distance_to_seed_x']), '0')

        # 余量策略签 [3,7/2]，整段最小气隙 4。
        margin = report['max_margin_choice']
        self.assertEqual(str(margin['center']), '13/4')
        self.assertEqual(str(margin['lo']), '3')
        self.assertEqual(str(margin['hi']), '7/2')
        self.assertEqual(str(margin['min_gap']), '4')

        # 任务点名的反例：中心 3/4 的标线 [1/2,1] 含精确起点 x=1。
        bad = rows[F(3, 4)]
        self.assertFalse(bad['certifiable'])
        witness = bad['witness']
        self.assertEqual(witness['x'], F(1))
        self.assertEqual(witness['tick'], 2)
        self.assertEqual(witness['kind'], 'CONTACT')
        self.assertEqual(witness['gaps']['B'], F(1))  # 恰好触地也算失败

        # 每个不可贴中心都有标线内精确起点、最早失败拍，且真实复算一致。
        for row in report['centers']:
            if row['certifiable']:
                self.assertIsNone(row['witness'])
                self.assertGreater(row['min_gap'], 1)
                continue
            w = row['witness']
            self.assertIsNotNone(w)
            self.assertTrue(row['lo'] <= w['x'] <= row['hi'])
            replay = launch.replay_start(app, w['x'])
            self.assertTrue(replay['failed'])
            self.assertEqual(replay['tick'], w['tick'])
            self.assertEqual(replay['kind'], w['kind'])

        # 首拍就失败的中心给出 tick=1 的见证（如中心 9/4 的左端 x=2）。
        self.assertEqual(rows[F(9, 4)]['witness']['x'], F(2))
        self.assertEqual(rows[F(9, 4)]['witness']['tick'], 1)

    def test_sheet_two_overlap_weights_carry_position_and_thrust(self):
        app = launch.parse_application(sheet_two_app())
        report = launch.assess(app)
        rows = {row['center']: row for row in report['centers']}

        self.assertEqual(
            [str(c) for c in report['certifiable_centers']],
            ['17/2', '35/4'])
        self.assertEqual(str(report['default']['center']), '17/2')
        self.assertEqual(str(report['max_margin_choice']['center']), '35/4')
        self.assertEqual(str(rows[F(17, 2)]['min_gap']), '9/8')
        self.assertEqual(str(rows[F(35, 4)]['min_gap']), '5/4')

        bad = rows[F(33, 4)]
        self.assertFalse(bad['certifiable'])
        witness = bad['witness']
        self.assertEqual((witness['x'], witness['tick']), (F(8), 2))
        self.assertEqual(witness['gaps']['B'], F(1))

        # 起点 8：首拍交叠权重 A=1，实推 4 N，走到 9；次拍 B 气隙恰 1。
        at_eight = launch.replay_start(app, F(8))
        self.assertTrue(at_eight['failed'])
        self.assertEqual(at_eight['tick'], 2)
        self.assertEqual(at_eight['beat_reports'][0]['Q'], F(4))
        self.assertEqual(at_eight['beat_reports'][0]['x_after'], F(9))
        self.assertEqual(at_eight['beat_reports'][1]['gaps']['B'], F(1))

        # 起点 17/2：同一个起点自己的权重给出 3 N、走到 37/4，
        # 带着自己的 Q=3 跨拍，次拍虽同用第 9 格，B 气隙为 5/4。
        at_half = launch.replay_start(app, F(17, 2))
        self.assertFalse(at_half['failed'])
        self.assertEqual(at_half['beat_reports'][0]['Q'], F(3))
        self.assertEqual(at_half['beat_reports'][0]['x_after'], F(37, 4))
        self.assertEqual(at_half['beat_reports'][1]['gaps']['B'], F(5, 4))
        self.assertEqual(at_half['beat_reports'][1]['Q'], F(17, 4))

    def test_dense_exact_grid_oracle_agrees_with_interval_verdict(self):
        # 测试专用独立旁证：稠密精确网格（含全部刻线/边界点）经真实 sim
        # 复算，逐中心核对区间判定。生产判定不是采样，这里只做交叉验证。
        for builder in (sheet_one_app, sheet_two_app):
            app = launch.parse_application(builder())
            report = launch.assess(app)
            for row in report['centers']:
                points = {row['lo'], row['hi']}
                span = row['hi'] - row['lo']
                for i in range(241):
                    points.add(row['lo'] + span * i / 240)
                k = 0
                while True:
                    grid_point = F(1, 4) * k
                    if grid_point > row['hi']:
                        break
                    if grid_point >= row['lo']:
                        points.add(grid_point)
                    k += 1
                failures = [p for p in sorted(points)
                            if launch.replay_start(app, p)['failed']]
                if row['certifiable']:
                    self.assertEqual(
                        failures, [],
                        f'{builder.__name__} center {row["center"]} '
                        f'had grid failures {failures[:3]}')
                else:
                    self.assertTrue(failures,
                                    f'bad center {row["center"]} missing grid witness')

    def test_application_scope_rejections(self):
        base = sheet_one_app()

        too_many = copy.deepcopy(base)
        too_many['sheet'] = [run_payload() for _ in range(7)]
        with self.assertRaisesRegex(Rejected, 'LINE_SPEC'):
            launch.parse_application(too_many)

        weak_bus = copy.deepcopy(base)
        weak_bus['sheet'][0] = run_payload(d=5, p=24)  # 24 < 5*5
        with self.assertRaisesRegex(Rejected, 'LINE_SPEC'):
            launch.parse_application(weak_bus)

        later_dropout = copy.deepcopy(base)
        later_dropout['sheet'][1] = run_payload(avail=(True, False))
        with self.assertRaisesRegex(Rejected, 'LINE_SPEC'):
            launch.parse_application(later_dropout)

        not_run = copy.deepcopy(base)
        not_run['sheet'][0] = {
            'action': 'HOLD', 'a': 0, 'U': {'A': 0, 'B': 0},
            'D': 0, 'P': 0, 'available': {'A': True, 'B': True},
        }
        with self.assertRaisesRegex(Rejected, 'INVALID_ACTION'):
            launch.parse_application(not_run)

        zero_half = copy.deepcopy(base)
        zero_half['half_width'] = 0
        with self.assertRaisesRegex(Rejected, 'OUT_OF_RANGE'):
            launch.parse_application(zero_half)

        reversed_range = copy.deepcopy(base)
        reversed_range['allowed'] = {'lo': '7/2', 'hi': 0}
        with self.assertRaisesRegex(Rejected, 'OUT_OF_RANGE'):
            launch.parse_application(reversed_range)

        with self.assertRaises(Rejected):
            parse('{"a": 1.0}')

        extra_field = copy.deepcopy(base)
        extra_field['sheet'][0]['bogus'] = 1
        with self.assertRaisesRegex(Rejected, 'INVALID_FIELDS'):
            launch.parse_application(extra_field)

        bad_seed = copy.deepcopy(base)
        bad_seed['seed']['state']['x'] = 20  # 种子起点上界排他
        with self.assertRaisesRegex(Rejected, 'OUT_OF_RANGE'):
            launch.parse_application(bad_seed)

        with self.assertRaises(ValueError):
            parse('{"seed":}')

    def test_no_certified_center_issues_nothing(self):
        app = sheet_one_app(line_id='doomed')
        # 只留一个刻线中心 1/4：标线 [0,1/2]；把第 0 格 B 轮廓压到 -4，
        # 首拍进拍 g=0，整条标线任何起点都触地。
        app['allowed'] = {'lo': 0, 'hi': '1/2'}
        app['seed']['state']['profile'] = {
            '0': {'A': 0, 'B': -4}}
        parsed = launch.parse_application(app)
        report = launch.assess(parsed)
        self.assertEqual(report['certifiable_centers'], [])
        with TemporaryDirectory() as temp:
            db = Path(temp) / 'x.sqlite'
            with store_module.Store(db) as store:
                store.init()
                with self.assertRaisesRegex(Rejected, 'NO_CERTIFIED_CENTER'):
                    launch.issue_line(store, app)
                self.assertEqual(
                    store.db.execute('SELECT COUNT(*) FROM lines').fetchone()[0], 0)


class LaunchFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'line.sqlite'
        code, result = self.cli('init')
        self.assertEqual(code, 0, result)

    def cli(self, *args):
        output = StringIO()
        with redirect_stdout(output):
            code = main(['--db', str(self.db), *args])
        text = output.getvalue()
        return code, (json.loads(text) if text.strip() else None)

    def write_json(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        return path

    def test_sheet_one_issue_open_reopen_mismatch_idempotent_continue(self):
        app_path = self.write_json('app1.json', sheet_one_app())

        code, report = self.cli('line', 'check', '--file', str(app_path))
        self.assertEqual(code, 0, report)
        self.assertEqual(report['certifiable_centers'], ['1/4', '1/2', '13/4'])

        code, issued = self.cli('line', 'issue', '--file', str(app_path))
        self.assertEqual(code, 0, issued)
        self.assertEqual(issued['line_id'], 'sheet-one')
        self.assertEqual(issued['chosen']['center'], '1/4')
        self.assertFalse(issued['idempotent'])

        # 同申请重复签发取同一条线。
        code, issued_again = self.cli('line', 'issue', '--file', str(app_path))
        self.assertEqual(code, 0, issued_again)
        self.assertTrue(issued_again['idempotent'])
        self.assertEqual(issued_again['line_id'], 'sheet-one')

        # 学员从默认标线闭区间选实际端点 x=1/2 开场，并重新核对申请相符。
        code, opened = self.cli('line', 'open', '--line', 'sheet-one',
                                '--x', '1/2', '--file', str(app_path))
        self.assertEqual(code, 0, opened)
        self.assertEqual(opened['scene_id'], 'line-sheet1')
        self.assertEqual(opened['interval'], {'lo': 0, 'hi': '1/2'})
        self.assertEqual(opened['seed_receipt']['tick'], 0)

        # 另一头端点 x=0 也能开场（用独立场景键）。
        code, opened_zero = self.cli(
            'line', 'open', '--line', 'sheet-one', '--x', 0, '--file', str(app_path),
            '--scene-id', 'line-sheet1-zero', '--seed-event-id', 'seed-zero')
        self.assertEqual(code, 0, opened_zero)
        self.assertEqual(opened_zero['start_x'], 0)

        # 范围外摆位不能用这张标线开场（x=1 属于允许区间但不在本标线内）。
        code, rejected = self.cli('line', 'open', '--line', 'sheet-one',
                                  '--x', '1', '--file', str(app_path))
        self.assertEqual(code, 2)
        self.assertEqual(rejected['reason'], 'LINE_START_OUT_OF_RANGE')

        # 提交的种子/轨面/拍单与标线不符时，开场重新核对拒绝。
        tampered = sheet_one_app()
        tampered['seed']['state']['profile']['2']['B'] = -4
        tampered_path = self.write_json('app1-tampered.json', tampered)
        code, mismatch = self.cli('line', 'open', '--line', 'sheet-one',
                                  '--x', '1/2', '--file', str(tampered_path))
        self.assertEqual(code, 2)
        self.assertEqual(mismatch['reason'], 'LINE_APPLICATION_MISMATCH')

        # 首拍按已保存拍单报送，入账成功。
        e1_path = self.write_json(
            'e1.json', event('line-sheet1', 'e1', 1, 0, run_payload(a=-2)))
        code, first = self.cli('sim', 'step', '--file', str(e1_path))
        self.assertEqual(code, 0, first)
        self.assertEqual(first['revision'], 1)
        self.assertEqual(first['snapshot']['vehicle']['x'], '3/2')
        self.assertEqual(first['evidence']['beam_ledger']['B']['g'], 4)
        self.assertNotIn('CONTACT', first['reasons'])

        # 关库再开：绑定与首拍结果都在。
        with store_module.Store(self.db) as reopened:
            shown = reopened.show('line-sheet1')
            self.assertEqual(shown['revision'], 1)
            self.assertEqual(shown['line']['start_x'], '1/2')
            self.assertEqual(shown['line']['interval_hi'], '1/2')

        # 重开后把第二拍的 a 改成 0 报送：与已保存拍单不符，拒绝且不落账。
        bad_second = event('line-sheet1', 'e2-changed', 2, 1, run_payload(a=0))
        bad_path = self.write_json('e2-bad.json', bad_second)
        code, rejected_step = self.cli('sim', 'step', '--file', str(bad_path))
        self.assertEqual(code, 2)
        self.assertEqual(rejected_step['reason'], 'LINE_SHEET_MISMATCH')
        code, history = self.cli('show', '--scene', 'line-sheet1')
        self.assertEqual(code, 0)
        self.assertEqual(history['revision'], 1)

        # 首拍同键重取回执照常工作。
        code, replay_first = self.cli('sim', 'step', '--file', str(e1_path))
        self.assertEqual(code, 0, replay_first)
        self.assertEqual(replay_first, first)

        # 随后按原单报第二拍，办成；B 端气隙恰为任务给定的 2。
        e2_path = self.write_json(
            'e2.json', event('line-sheet1', 'e2', 2, 1, run_payload(a=-2)))
        code, second = self.cli('sim', 'step', '--file', str(e2_path))
        self.assertEqual(code, 0, second)
        self.assertEqual(second['revision'], 2)
        self.assertEqual(second['evidence']['beam_ledger']['B']['g'], 2)
        self.assertEqual(second['snapshot']['vehicle']['x'], '5/2')
        self.assertEqual(second['snapshot']['vehicle']['state'], 'RUNNING')
        self.assertFalse({'CONTACT', 'THERMAL_INTERLOCK'} & set(second['reasons']))

        # 历史查询与 audit 复算这场演习。
        code, audited = self.cli('audit', '--scene', 'line-sheet1')
        self.assertEqual(code, 0, audited)
        self.assertTrue(audited['ok'])
        code, shown = self.cli('show', '--scene', 'line-sheet1', '--tick', '2')
        self.assertEqual(code, 0)
        self.assertEqual(shown['receipt']['tick'], 2)

        # 另一端点开场的场景也能按原单走完并通过 audit。
        with store_module.Store(self.db) as s:
            s.step('sim', event('line-sheet1-zero', 'z1', 1, 0, run_payload(a=-2)))
            z2 = s.step('sim', event('line-sheet1-zero', 'z2', 2, 1, run_payload(a=-2)))
            self.assertEqual(z2['evidence']['beam_ledger']['B']['g'], 2)
            self.assertTrue(audit.audit(s, 'line-sheet1-zero')['ok'])

        # 查询入口能列出/查看标线与报告。
        code, listing = self.cli('line', 'list')
        self.assertEqual(code, 0)
        self.assertIn('sheet-one', [line['line_id'] for line in listing['lines']])
        code, detail = self.cli('line', 'show', '--line', 'sheet-one')
        self.assertEqual(code, 0)
        self.assertEqual(detail['chosen_center'], '1/4')
        self.assertEqual(detail['report']['certifiable_centers'],
                         ['1/4', '1/2', '13/4'])

    def test_sheet_two_open_and_plain_reproduction_of_witnesses(self):
        app_path = self.write_json('app2.json', sheet_two_app())
        code, issued = self.cli('line', 'issue', '--file', str(app_path))
        self.assertEqual(code, 0, issued)
        self.assertEqual(issued['chosen']['center'], '17/2')

        # 默认标线中心 17/2 的实际起点就取种子原摆位 17/2 开场。
        code, opened = self.cli('line', 'open', '--line', 'sheet-two',
                                '--x', '17/2', '--file', str(app_path))
        self.assertEqual(code, 0, opened)
        self.assertEqual(opened['interval'], {'lo': '33/4', 'hi': '35/4'})

        with store_module.Store(self.db) as s:
            first = s.step('sim', event(
                'line-sheet2', 't1', 1, 0, run_payload(a=0, avail=(True, False))))
            self.assertEqual(first['evidence']['bus']['main']['Q'], 3)
            self.assertEqual(first['snapshot']['vehicle']['x'], '37/4')
            second = s.step('sim', event(
                'line-sheet2', 't2', 2, 1, run_payload(a=0, avail=(True, True))))
            self.assertEqual(second['evidence']['beam_ledger']['B']['g'], '5/4')
            self.assertFalse({'CONTACT', 'THERMAL_INTERLOCK'} & set(second['reasons']))
            self.assertTrue(audit.audit(s, 'line-sheet2')['ok'])

            # 教员在普通联合演习里复现中心 33/4 的反例起点 x=8。
            repro8 = copy.deepcopy(seed_two())
            repro8['scene_id'] = 'repro-s2-x8'
            repro8['event_id'] = 'seed-repro-s2-x8'
            repro8['state']['x'] = 8
            s.seed(repro8)
            r1 = s.step('sim', event(
                'repro-s2-x8', 'r1', 1, 0, run_payload(a=0, avail=(True, False))))
            self.assertEqual(r1['evidence']['bus']['main']['Q'], 4)
            self.assertEqual(r1['snapshot']['vehicle']['x'], 9)
            r2 = s.step('sim', event(
                'repro-s2-x8', 'r2', 2, 1, run_payload(a=0, avail=(True, True))))
            self.assertIn('CONTACT', r2['reasons'])
            self.assertEqual(r2['evidence']['beam_ledger']['B']['g'], 1)
            self.assertEqual(r2['snapshot']['vehicle']['state'], 'LATCHED')
            self.assertTrue(audit.audit(s, 'repro-s2-x8')['ok'])

            # 第一张单的反例起点 x=1 同样可在无标线的普通场景复现。
            repro1 = seed_one()
            repro1['scene_id'] = 'repro-s1-x1'
            repro1['event_id'] = 'seed-repro-s1-x1'
            repro1['state']['x'] = 1
            s.seed(repro1)
            s.step('sim', event('repro-s1-x1', 'q1', 1, 0, run_payload(a=-2)))
            r2 = s.step('sim', event('repro-s1-x1', 'q2', 2, 1, run_payload(a=-2)))
            self.assertIn('CONTACT', r2['reasons'])
            self.assertEqual(r2['evidence']['beam_ledger']['B']['g'], 1)
            self.assertTrue(audit.audit(s, 'repro-s1-x1')['ok'])

            # 同库没有标线的旧场景照旧自由报拍，不受拍单约束。
            smooth = cases()['smooth']
            s.seed(smooth['seed'])
            for step_event in smooth['steps']:
                s.step('sim', step_event)
            self.assertTrue(audit.audit(s, 'demo-smooth')['ok'])
            self.assertEqual(s.show('demo-smooth')['line'], None)

    def test_margin_policy_issues_and_runs_the_other_segment(self):
        app = sheet_one_app(line_id='sheet-margin')
        path = self.write_json('app-margin.json', app)
        code, issued = self.cli('line', 'issue', '--file', str(path),
                                 '--policy', 'max_margin')
        self.assertEqual(code, 0, issued)
        self.assertEqual(issued['policy'], 'max_margin')
        self.assertEqual(str(issued['chosen']['center']), '13/4')

        code, opened = self.cli('line', 'open', '--line', 'sheet-margin',
                                 '--x', '13/4', '--file', str(path))
        self.assertEqual(code, 0, opened)
        self.assertEqual(opened['interval'], {'lo': 3, 'hi': '7/2'})

        with store_module.Store(self.db) as s:
            first = s.step('sim', event('line-sheet1', 'm1', 1, 0, run_payload(a=-2)))
            self.assertEqual(first['evidence']['beam_ledger']['B']['g'], 4)
            second = s.step('sim', event('line-sheet1', 'm2', 2, 1, run_payload(a=-2)))
            self.assertEqual(second['evidence']['beam_ledger']['B']['g'], 4)
            self.assertEqual(second['snapshot']['vehicle']['x'], '21/4')
            self.assertFalse({'CONTACT', 'THERMAL_INTERLOCK'} & set(second['reasons']))
            self.assertTrue(audit.audit(s, 'line-sheet1')['ok'])
            self.assertEqual(s.show('line-sheet1')['line']['chosen_center'], '13/4')

    def test_cli_check_without_database_file(self):
        # line check 是纯本地核区间入口：即使 --db 指向尚不存在的路径也能出报告。
        missing_db = self.root / 'no-such-dir' / 'x.sqlite'
        app_path = self.write_json('app1-check.json', sheet_one_app())
        output = StringIO()
        with redirect_stdout(output):
            code = main(['--db', str(missing_db), 'line', 'check', '--file', str(app_path)])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['certifiable_centers'], ['1/4', '1/2', '13/4'])


if __name__ == '__main__':
    unittest.main()
