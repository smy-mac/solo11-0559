"""浮梁回声：本地核区间核验、标线签发与标线开场。

一份核区间申请（application）包含：

* ``seed``：一份合法的 ``mode == 'sim'`` 联合种子；其中 ``state.x`` 是教员
  原先打算摆车的位置，其余初值对整条标线固定；
* ``allowed``：允许摆车的闭区间 ``[lo, hi]``（精确分数）；
* ``half_width``：标线半宽 h（正数）；
* ``sheet``：1…6 拍全为 ``RUN`` 的拍单，每拍是与 ``sim step`` payload 同构的
  对象。课目约束：每拍 ``P >= 5D``；只有第一拍允许掉段（``available`` 可为
  单端 false），第二拍起双段必须都可用。

候选中心 ``c`` 只能落在四分之一米刻线 ``c = k/4`` 上，且整条标线闭区间
``[c-h, c+h]`` 必须包含在 ``allowed`` 内。

核验承诺是对**整条闭区间**的全称判断，不是逐点抽样：

1. :func:`trace_domain` 用精确 :class:`~fractions.Fraction` 区间运算，按
   ``beam.step`` / ``drive.step`` / ``sim.step`` 的同一套公式传播一个初始
   起点区间；取格（``x // 1``）、权重折点（x=8/10）、各类 clip 与触地/
   到线界都是离散分支，区间包络会把可能跨分支的域标出来。
2. :func:`explore` 递归切分仍不能被严格区间界证明的域；每个失败结论都带一个
   经真实 :func:`floatbeam.sim.step` 逐拍复算的具体起点与最早失败拍。
3. 只有当一个中心的整个标线区间都被严格界证明无 ``CONTACT``、无
   ``THERMAL_INTERLOCK``、最后一拍前不进 ``END`` 时，该中心才判为可贴。

签发默认策略是公开、稳定的 ``nearest_seed``：在合格中心里取离种子
``state.x`` 最近者，距离并列时取较小中心。报告同时给出 ``max_margin``
备选：最大化整条标线、整段演习、双端气隙的最小下确界，并列时依次比
离种子 x 的距离、较小中心。两种策略兑现同一条全区间承诺。
"""

import copy
import hashlib
import json
import math
from fractions import Fraction

from . import coil, sim
from .inputs import ENDS, Rejected, dump, fields, identifier, number, reject

GRID = Fraction(1, 4)
MAX_BEATS = 6
MAX_DEPTH = 80
BIG_GAP = Fraction(10 ** 9)

POLICIES = ('nearest_seed', 'max_margin')


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def encode(value):
    """Fraction 的 JSON 规范表示：整数分母输出 int，否则输出 ``"p/q"``。"""
    if isinstance(value, Fraction):
        return value.numerator if value.denominator == 1 else str(value)
    return value


def jsonable(value):
    """把含 Fraction 的结构递归转成 JSON 原生结构。"""
    if isinstance(value, Fraction):
        return encode(value)
    if isinstance(value, dict):
        return {key: jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    return value


def frac(value):
    if isinstance(value, Fraction):
        return value
    return Fraction(value)


def ceil_fraction(value):
    return -(-value.numerator // value.denominator)


def floor_fraction(value):
    return value.numerator // value.denominator


def canonical_application(app):
    """申请的规范 JSON 文本（用于落库与开场时的重新核对）。"""
    doc = {
        'seed': jsonable(app['seed']),
        'allowed': {'lo': encode(app['allowed'][0]), 'hi': encode(app['allowed'][1])},
        'half_width': encode(app['half']),
        'sheet': [jsonable(payload) for payload in app['sheet']],
    }
    return dump(doc)


def derive_line_id(canonical):
    return 'line-' + hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 申请解析与课目范围校验
# ---------------------------------------------------------------------------

def parse_application(raw):
    """解析并校验一份核区间申请，返回内部（Fraction）表示。"""
    if not isinstance(raw, dict):
        reject('INVALID_FIELDS', 'application must be an object')
    allowed_keys = {'line_id', 'seed', 'allowed', 'half_width', 'sheet'}
    if set(raw) - allowed_keys or not {'seed', 'allowed', 'half_width', 'sheet'} <= set(raw):
        reject('INVALID_FIELDS', 'application requires seed/allowed/half_width/sheet')

    # 联合种子走既有 sim 种子校验（含热锁一致性、x 范围等）。
    seed = _parse_seed(raw['seed'])

    allowed_raw = raw['allowed']
    fields(allowed_raw, ('lo', 'hi'))
    lo = number(allowed_raw['lo'], 0, 20)
    hi = number(allowed_raw['hi'], 0, 20)
    if lo > hi:
        reject('OUT_OF_RANGE', 'allowed interval lo must be <= hi')

    half = number(raw['half_width'], 0, 20)
    if half <= 0:
        reject('OUT_OF_RANGE', 'half_width must be positive')

    sheet_raw = raw['sheet']
    if not isinstance(sheet_raw, list) or not 1 <= len(sheet_raw) <= MAX_BEATS:
        reject('LINE_SPEC', f'sheet must contain 1..{MAX_BEATS} RUN beats')
    sheet = []
    for index, item in enumerate(sheet_raw, 1):
        payload = _parse_run_payload(item, index)
        sheet.append(payload)

    line_id = None
    if 'line_id' in raw and raw['line_id'] is not None:
        line_id = identifier(raw['line_id'])

    app = {
        'line_id': line_id,
        'seed': seed,
        'seed_x': seed['state']['x'],
        'allowed': (lo, hi),
        'half': half,
        'sheet': sheet,
    }
    if app['line_id'] is None:
        app['line_id'] = derive_line_id(canonical_application(app))
    return app


def _parse_seed(raw_seed):
    # 延迟导入避免循环；inputs.seed 本身无循环，直接用。
    from .inputs import seed as parse_seed
    try:
        return parse_seed(raw_seed)
    except Rejected:
        raise
    except (ValueError, TypeError) as error:
        reject('INPUT_ERROR', str(error))


def _parse_run_payload(item, beat):
    from .inputs import STEPS, checked
    try:
        payload = checked(item, STEPS['sim'])
    except Rejected:
        raise
    if payload['action'] != 'RUN':
        reject('INVALID_ACTION', f'beat {beat}: only RUN instructions are accepted')
    d, p = payload['D'], payload['P']
    if p < 5 * d:
        reject('LINE_SPEC', f'beat {beat}: P={p} must be at least 5*D={5 * d}')
    if beat >= 2 and not (payload['available']['A'] and payload['available']['B']):
        reject('LINE_SPEC', f'beat {beat}: both segments must be available after beat 1')
    return payload


def candidate_centers(app):
    """枚举所有落在四分之一刻线且整条标线位于允许区间内的中心（升序）。"""
    lo, hi = app['allowed']
    half = app['half']
    k_min = ceil_fraction(4 * (lo + half))
    k_max = floor_fraction(4 * (hi - half))
    if k_min > k_max:
        return []
    return [GRID * k for k in range(k_min, k_max + 1)]


# ---------------------------------------------------------------------------
# 真实联合拍复算（与 Store.calculate 的 sim 分支同一调用方式）
# ---------------------------------------------------------------------------

def replay_start(app, x):
    """从精确起点 x 出发，用真实 sim/beam/drive 语义走完拍单。

    返回每拍的关键结果与首个失败；失败判据与课目一致：CONTACT、
    THERMAL_INTERLOCK，或最后一拍之前进入 END。
    """
    x = frac(x)
    state = app['seed']['state']
    before = dict(x=x, v=state['v'], W=state['W'], Q=state['Q'],
                  state='RUNNING', count=0, qualifying_ticks=[])
    magnets = {end: dict(I=state['I'][end], H=state['H'][end], hot=state['hot'][end])
               for end in ENDS}
    nodes = {end: dict(b=state['b'][end], r=state['r'][end]) for end in ENDS}
    profile = {cell: {end: Fraction(value[end]) for end in ENDS}
               for cell, value in state['profile'].items()}
    cumulative = Fraction(0)
    beat_reports = []
    for tick, payload in enumerate(app['sheet'], 1):
        next_magnets, next_nodes, coils, loads, segments, bus, protection = sim.step(
            before, magnets, nodes, profile, payload, tick, cumulative)
        cumulative = bus['cumulative_energy']
        reasons = list(protection['reasons'])
        failure = None
        if 'CONTACT' in reasons:
            failure = 'CONTACT'
        elif 'THERMAL_INTERLOCK' in reasons:
            failure = 'THERMAL_INTERLOCK'
        elif tick < len(app['sheet']) and protection['after']['state'] == 'END':
            failure = 'EARLY_END'
        beat_reports.append({
            'tick': tick,
            'gaps': {end: loads[end]['g'] for end in ENDS},
            'Q': bus['Q'],
            'x_after': protection['after']['x'],
            'v_after': protection['after']['v'],
            'state': protection['after']['state'],
            'reasons': reasons,
        })
        if failure is not None:
            return {
                'failed': True,
                'kind': failure,
                'tick': tick,
                'x': x,
                'contact_ends': list(protection['contact_ends']),
                'hot_ends': list(protection['hot_ends']),
                'gaps': {end: loads[end]['g'] for end in ENDS},
                'reasons': reasons,
                'state': protection['after']['state'],
                'final_x': protection['after']['x'],
                'beat_reports': beat_reports,
            }
        before = protection['after']
        magnets, nodes = next_magnets, next_nodes
    return {
        'failed': False,
        'kind': None,
        'tick': None,
        'x': x,
        'contact_ends': [],
        'hot_ends': [],
        'gaps': {},
        'reasons': [],
        'state': before['state'],
        'final_x': before['x'],
        'beat_reports': beat_reports,
    }


# ---------------------------------------------------------------------------
# 精确 Fraction 区间跟踪（sim 联合语义的区间包络，公式与三个物理模块一致）
# ---------------------------------------------------------------------------

def r_const(value):
    value = Fraction(value)
    return value, value


def r_add(a, b):
    return a[0] + b[0], a[1] + b[1]


def r_sub(a, b):
    return a[0] - b[1], a[1] - b[0]


def r_mul(a, b):
    products = (a[0] * b[0], a[0] * b[1], a[1] * b[0], a[1] * b[1])
    return min(products), max(products)


def r_clip(value, low, high):
    low, high = Fraction(low), Fraction(high)
    return (min(high, max(low, value[0])), min(high, max(low, value[1])))


def r_max_zero(value):
    return max(Fraction(0), value[0]), max(Fraction(0), value[1])


HALF = r_const(Fraction(1, 2))
QUARTER = r_const(Fraction(1, 4))


def trace_domain(app, lo, hi):
    """对初始起点闭区间 [lo, hi] 做整单区间传播。

    返回每拍每端气隙的严格包络、是否可能触地/早进 END、热锁拍，以及
    所有气隙下界的最小值（用于余量排序）。区间运算只会过近似，因此
    ``g_lo > 1`` 是“该域内所有起点都不触地”的严格证明。
    """
    state = app['seed']['state']
    sheet = app['sheet']
    x_range = (Fraction(lo), Fraction(hi))
    v_range = r_const(state['v'])
    q_range = r_const(state['Q'])
    b_range = {end: r_const(state['b'][end]) for end in ENDS}
    r_range = {end: r_const(state['r'][end]) for end in ENDS}
    magnets = {end: dict(I=state['I'][end], H=state['H'][end], hot=state['hot'][end])
               for end in ENDS}
    profile = state['profile']

    gap_floor = None
    beat_traces = []
    thermal_ticks = []
    contact_possible = False
    early_end_possible = False

    for tick, payload in enumerate(sheet, 1):
        w_total = Fraction(state['W'])
        midpoint = w_total / 2

        # --- beam.step：取格只依赖进拍 x；载荷只依赖上拍实推力 Q 与 a ---
        cell_low = math.floor(x_range[0])
        cell_high = math.floor(x_range[1])
        cells = list(range(cell_low, cell_high + 1))

        shift_range = r_clip(
            r_add(r_mul(q_range, HALF), r_const(payload['a'])),
            -midpoint, midpoint)
        load_ranges = {
            'A': r_sub(r_const(midpoint), shift_range),
            'B': r_add(r_const(midpoint), shift_range),
        }

        beat_gap_union = {}
        beat_contact = False
        for end in ENDS:
            load_range = load_ranges[end]
            b_old, r_old = b_range[end], r_range[end]
            # 梁节点递推：vib=(r + L/2 - 2 - b)/2；b_next=b+vib
            target_range = r_sub(r_mul(load_range, HALF), r_const(2))
            vibration_range = r_mul(
                HALF, r_sub(r_add(r_old, target_range), b_old))
            b_range[end] = r_add(b_old, vibration_range)
            r_range[end] = vibration_range

            gap_union_low, gap_union_high = None, None
            for cell in cells:
                p = Fraction(profile.get(str(cell), {}).get(end, 0))
                load_gain = r_mul(r_sub(load_range, r_const(4)), HALF)
                gap_range = r_sub(
                    r_sub(r_add(r_const(4), r_const(p)), b_old), load_gain)
                if gap_union_low is None:
                    gap_union_low, gap_union_high = gap_range
                else:
                    gap_union_low = min(gap_union_low, gap_range[0])
                    gap_union_high = max(gap_union_high, gap_range[1])
                if gap_range[0] <= 1:
                    beat_contact = True
                if gap_floor is None or gap_range[0] < gap_floor:
                    gap_floor = gap_range[0]
            beat_gap_union[end] = (gap_union_low, gap_union_high)
        contact_possible = contact_possible or beat_contact

        # --- coil.step：无接触、RUNNING 路径上 J/H/hot 与 x 无关 ---
        # 课目约束 P>=5D 且 v<=4 保证母线不限流（见下），但热演化仍按真实
        # coil 模块逐拍推进；用大气隙只表示“本叶子尚无接触”的名义路径。
        next_magnets, _coil_evidence = coil.step(
            magnets,
            {end: BIG_GAP for end in ENDS},
            {end: Fraction(0) for end in ENDS},
            payload['U'],
            locked=False)
        magnets = next_magnets
        hot_ends = [end for end in ENDS if magnets[end]['hot']]
        if hot_ends:
            thermal_ticks.append({'tick': tick, 'ends': hot_ends})

        # --- drive.step 的区间包络（interlocks 为空的名义路径）---
        rear_range = r_clip(r_mul(r_sub(x_range, r_const(8)), HALF),
                            Fraction(0), Fraction(1))
        weight_ranges = {'A': r_sub(r_const(1), rear_range), 'B': rear_range}
        offered_ranges = {}
        for end in ENDS:
            if payload['available'][end]:
                offered_ranges[end] = r_mul(weight_ranges[end], r_const(payload['D']))
            else:
                offered_ranges[end] = r_const(0)
        voltage_range = r_add(r_const(1), v_range)
        requested_range = r_mul(voltage_range,
                                r_add(offered_ranges['A'], offered_ranges['B']))
        p_value = payload['P']
        if requested_range[1] == 0:
            ratio_range = (Fraction(1), Fraction(1))
        else:
            ratio_low = min(Fraction(1), p_value / requested_range[1])
            ratio_high = Fraction(1) if requested_range[0] == 0 else min(
                Fraction(1), p_value / requested_range[0])
            ratio_range = (ratio_low, ratio_high)

        thrust_ranges = {}
        ratio_is_unit = ratio_range == (Fraction(1), Fraction(1))
        for end in ENDS:
            if ratio_is_unit:
                # 课目约束 P>=5D、v∈[0,4] 使真实 s=1，于是
                # T=max(0, w*D_avail - w*v)=max(0, w*(D_avail-v))。
                # 因式分解避免同一权重在减法两端造成的区间相关损失。
                d_request = payload['D'] if payload['available'][end] else Fraction(0)
                net_range = r_sub(r_const(d_request), v_range)
                thrust_ranges[end] = r_max_zero(r_mul(weight_ranges[end], net_range))
            else:
                candidate_range = r_mul(ratio_range, offered_ranges[end])
                back_emf_range = r_mul(weight_ranges[end], v_range)
                thrust_ranges[end] = r_max_zero(r_sub(candidate_range, back_emf_range))
        q_range = r_add(thrust_ranges['A'], thrust_ranges['B'])

        # --- sim.step 的收拍运动 ---
        raw_speed = r_add(r_sub(r_add(v_range, r_mul(q_range, QUARTER)),
                                r_const(1)), r_const(0))
        speed_range = r_clip(raw_speed, Fraction(0), Fraction(4))
        x_raw_next = r_add(x_range, speed_range)
        x_range = (min(Fraction(20), x_raw_next[0]),
                   min(Fraction(20), x_raw_next[1]))
        v_range = speed_range
        if tick < len(sheet) and x_raw_next[1] >= 20:
            early_end_possible = True

        beat_traces.append({
            'tick': tick,
            'cells': cells,
            'gaps': beat_gap_union,
            'contact_possible': beat_contact,
            'hot_ends': hot_ends,
            'early_end_possible': tick < len(sheet) and x_raw_next[1] >= 20,
        })

    safe = (not contact_possible and not thermal_ticks and not early_end_possible)
    return {
        'safe': safe,
        'gap_floor': gap_floor,
        'contact_possible': contact_possible,
        'thermal_ticks': thermal_ticks,
        'early_end_possible': early_end_possible,
        'beats': beat_traces,
    }


# ---------------------------------------------------------------------------
# 递归全区间判定
# ---------------------------------------------------------------------------

def _witness_from_replay(report):
    if not report['failed']:
        return None
    return {
        'x': report['x'],
        'tick': report['tick'],
        'kind': report['kind'],
        'contact_ends': report['contact_ends'],
        'hot_ends': report['hot_ends'],
        'gaps': report['gaps'],
        'reasons': report['reasons'],
        'state': report['state'],
        'final_x': report['final_x'],
    }


def explore_domain(app, lo, hi, depth=0):
    """返回 ``('safe', gap_floor)`` / ``('bad', witness)`` /
    ``('inconclusive', reason)``。"""
    trace = trace_domain(app, lo, hi)
    if trace['safe']:
        return 'safe', trace['gap_floor']

    # 先用真实联合拍在域的特征点上复算，拿到可在普通演习中复现的失败证据。
    mid = (lo + hi) / 2
    candidates = []
    for point in (lo, hi, mid):
        if point not in candidates:
            candidates.append(point)
    for point in candidates:
        replay = replay_start(app, point)
        if replay['failed']:
            return 'bad', _witness_from_replay(replay)

    if depth >= MAX_DEPTH:
        return 'inconclusive', f'recursion depth {MAX_DEPTH} exhausted'

    left = explore_domain(app, lo, mid, depth + 1)
    if left[0] == 'bad':
        return left
    right = explore_domain(app, mid, hi, depth + 1)
    if right[0] == 'bad':
        return right
    if left[0] == 'safe' and right[0] == 'safe':
        floors = [value for status, value in (left, right) if status == 'safe']
        return 'safe', min(floors)
    return 'inconclusive', 'partition leaves not fully certified'


def verify_center(app, center):
    half = app['half']
    lo, hi = center - half, center + half
    status, payload = explore_domain(app, lo, hi)
    if status == 'safe':
        return {
            'center': center,
            'lo': lo,
            'hi': hi,
            'certifiable': True,
            'status': 'certified',
            'min_gap': payload,
            'witness': None,
        }
    if status == 'bad':
        witness = payload
        return {
            'center': center,
            'lo': lo,
            'hi': hi,
            'certifiable': False,
            'status': 'failed',
            'min_gap': None,
            'witness': witness,
        }
    return {
        'center': center,
        'lo': lo,
        'hi': hi,
        'certifiable': False,
        'status': 'inconclusive',
        'min_gap': None,
        'witness': None,
        'note': payload,
    }


# ---------------------------------------------------------------------------
# 整份申请的核区间报告与默认选择
# ---------------------------------------------------------------------------

def select_center(centers, seed_x, policy):
    certified = [row for row in centers if row['certifiable']]
    if not certified:
        return None
    if policy == 'nearest_seed':
        return min(certified,
                   key=lambda row: (abs(row['center'] - seed_x), row['center']))
    if policy == 'max_margin':
        return min(certified,
                   key=lambda row: (-row['min_gap'],
                                    abs(row['center'] - seed_x), row['center']))
    reject('INVALID_FIELDS', f'unknown selection policy {policy}')


def decision_view(row, policy, seed_x):
    if row is None:
        return {'policy': policy, 'center': None}
    return {
        'policy': policy,
        'center': row['center'],
        'lo': row['lo'],
        'hi': row['hi'],
        'min_gap': row['min_gap'],
        'distance_to_seed_x': abs(row['center'] - seed_x),
        'tie_break': 'smaller center' if policy == 'nearest_seed'
        else 'nearest seed x, then smaller center',
    }


def assess(app):
    """核验一份已解析的申请（:func:`parse_application` 的结果）。"""
    centers = [verify_center(app, center) for center in candidate_centers(app)]
    default_row = select_center(centers, app['seed_x'], 'nearest_seed')
    margin_row = select_center(centers, app['seed_x'], 'max_margin')
    first_dropout = any(
        not (payload['available']['A'] and payload['available']['B'])
        for payload in app['sheet'])
    return {
        'ok': True,
        'line_id': app['line_id'],
        'application': {
            'seed_scene_id': app['seed']['scene_id'],
            'seed_event_id': app['seed']['event_id'],
            'seed_x': app['seed_x'],
            'allowed': {'lo': app['allowed'][0], 'hi': app['allowed'][1]},
            'half_width': app['half'],
            'grid': GRID,
            'beats': len(app['sheet']),
            'first_beat_dropout_allowed': True,
            'later_beats_dual_available': all(
                payload['available']['A'] and payload['available']['B']
                for payload in app['sheet'][1:]),
            'p_at_least_5d': all(payload['P'] >= 5 * payload['D']
                                 for payload in app['sheet']),
            'any_dropout': first_dropout,
        },
        'centers': centers,
        'certifiable_centers': [row['center'] for row in centers if row['certifiable']],
        'default': decision_view(default_row, 'nearest_seed', app['seed_x']),
        'max_margin_choice': decision_view(margin_row, 'max_margin', app['seed_x']),
        'selection_rules': {
            'default': 'nearest_seed：合格中心中离种子 state.x 最近者；等距取较小中心。',
            'alternative': 'max_margin：整条标线×整段演习×双端气隙最小下确界最大者；'
                          '并列依次取离种子 x 近者、较小中心。',
            'promise': '两种选择都保证闭区间内任意起点按原单走完且无 CONTACT/'
                       'THERMAL_INTERLOCK、最后一拍前不进 END。',
        },
    }


def evaluate(raw_application):
    """解析申请原文并给出核区间报告（本地核区间入口的纯函数版）。"""
    return assess(parse_application(raw_application))


# 语义化别名：核区间入口（对整份申请做全区间核验并列出全部中心）。
verify_application = evaluate


# ---------------------------------------------------------------------------
# 落库：签发标线、标线开场
# ---------------------------------------------------------------------------

def issue_line(store, raw_application, policy='nearest_seed'):
    """核验申请并签发标线入库。

    默认 ``nearest_seed``（离教员原摆位最近的合格中心）；也可显式选择
    ``max_margin``（双端气隙下确界最大的合格中心）。无合格中心则拒绝。
    """
    if policy not in POLICIES:
        reject('INVALID_FIELDS', f'unknown selection policy {policy}')
    app = parse_application(raw_application)
    report = assess(app)
    chosen = report['default'] if policy == 'nearest_seed' else report['max_margin_choice']
    if chosen['center'] is None:
        reject('NO_CERTIFIED_CENTER',
               'no quarter-grid center has the whole line certified; no line issued')
    canonical = canonical_application(app)
    line_id = app['line_id']
    with store.transaction():
        old = store.db.execute('SELECT application, report FROM lines WHERE line_id=?',
                               (line_id,)).fetchone()
        if old is not None:
            if old['application'] != canonical:
                reject('IDEMPOTENCY_CONFLICT', 'line_id already used by another application')
            stored_report = json.loads(old['report'])
            stored_policy = store.db.execute(
                'SELECT chosen_center FROM lines WHERE line_id=?', (line_id,)).fetchone()[0]
            return {'ok': True, 'line_id': line_id, 'idempotent': True,
                    'policy': policy, 'chosen_center': stored_policy,
                    'chosen': stored_report['default'], 'report': stored_report}
        store.db.execute(
            'INSERT INTO lines(line_id, application, report, chosen_center) VALUES (?,?,?,?)',
            (line_id, canonical, dump(report), encode(chosen['center'])))
    return {'ok': True, 'line_id': line_id, 'idempotent': False,
            'policy': policy, 'chosen': report[
                'default' if policy == 'nearest_seed' else 'max_margin_choice'],
            'report': report}


def get_line(store, line_id):
    row = store.db.execute('SELECT * FROM lines WHERE line_id=?', (line_id,)).fetchone()
    if row is None:
        reject('LINE_NOT_FOUND', f'unknown line {line_id}')
    return row


def open_scene(store, line_id, x_raw, application_raw=None,
               scene_id=None, seed_event_id=None):
    """学员从已签发标线的闭区间选一个实际 x 开一场普通 sim 演习。

    若提交了申请文件，则重新核对它与库内标线的种子、轨面轮廓和拍单完全一致；
    所选 x 必须落在该标线闭区间内。开场种子（x 被替换为实际起点）与采用的
    范围、拍单一起存入 ``scene_lines``，此后 ``sim step`` 对核准拍数按拍单受理。
    """
    row = get_line(store, line_id)
    app_doc = json.loads(row['application'])
    if application_raw is not None:
        submitted = parse_application(application_raw)
        if canonical_application(submitted) != row['application']:
            reject('LINE_APPLICATION_MISMATCH',
                   'submitted seed/profile/sheet does not match the certified line')

    x = frac(x_raw)
    center = Fraction(row['chosen_center'])
    half = Fraction(app_doc['half_width'])
    lo, hi = center - half, center + half
    if not lo <= x <= hi:
        reject('LINE_START_OUT_OF_RANGE',
               {'line_id': line_id, 'x': encode(x), 'interval': [encode(lo), encode(hi)]})

    seed_doc = copy.deepcopy(app_doc['seed'])
    seed_doc['state']['x'] = encode(x)
    if scene_id is not None:
        seed_doc['scene_id'] = identifier(scene_id)
    if seed_event_id is not None:
        seed_doc['event_id'] = identifier(seed_event_id)

    seed_receipt = store.seed(seed_doc)
    scene_id = seed_doc['scene_id']
    sheet_canonical = dump(app_doc['sheet'])
    with store.transaction():
        bound = store.db.execute('SELECT line_id FROM scene_lines WHERE scene_id=?',
                                 (scene_id,)).fetchone()
        if bound is not None:
            if bound['line_id'] != line_id:
                reject('LINE_SCENE_BOUND', 'scene is already bound to another line')
        else:
            store.db.execute(
                'INSERT INTO scene_lines(scene_id,line_id,start_x,interval_lo,'
                'interval_hi,sheet) VALUES (?,?,?,?,?,?)',
                (scene_id, line_id, encode(x), encode(lo), encode(hi), sheet_canonical))
    return {
        'ok': True,
        'line_id': line_id,
        'scene_id': scene_id,
        'start_x': encode(x),
        'interval': {'lo': encode(lo), 'hi': encode(hi)},
        'approved_beats': len(app_doc['sheet']),
        'seed_receipt': seed_receipt,
    }


def line_list(store):
    rows = store.db.execute(
        'SELECT line_id, chosen_center, report FROM lines ORDER BY line_id').fetchall()
    lines = []
    for row in rows:
        report = json.loads(row['report'])
        lines.append({
            'line_id': row['line_id'],
            'chosen_center': row['chosen_center'],
            'interval': report['default'],
            'certifiable_centers': report['certifiable_centers'],
        })
    return {'ok': True, 'lines': lines}


def line_show(store, line_id):
    row = get_line(store, line_id)
    return {
        'ok': True,
        'line_id': row['line_id'],
        'chosen_center': row['chosen_center'],
        'application': json.loads(row['application']),
        'report': json.loads(row['report']),
    }


def handle_line(store, args):
    """``python -m floatbeam line ...`` 的本地报送/查询入口。"""
    operation = args.line_op
    if operation == 'check':
        from .inputs import parse
        raw = parse(args.file.read_text(encoding='utf-8'))
        return assess(parse_application(raw))
    if operation == 'issue':
        from .inputs import parse
        raw = parse(args.file.read_text(encoding='utf-8'))
        return issue_line(store, raw, policy=getattr(args, 'policy', 'nearest_seed'))
    if operation == 'open':
        application_raw = None
        if getattr(args, 'file', None) is not None:
            from .inputs import parse
            application_raw = parse(args.file.read_text(encoding='utf-8'))
        return open_scene(store, args.line, args.x, application_raw,
                          scene_id=getattr(args, 'scene_id', None),
                          seed_event_id=getattr(args, 'seed_event_id', None))
    if operation == 'show':
        return line_show(store, args.line)
    if operation == 'list':
        return line_list(store)
    reject('INVALID_ACTION', f'unknown line operation {operation}')
