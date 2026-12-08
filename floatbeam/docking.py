"""靠台单：在既有 sim 联合场景上开具分段可用轨迹、查询因果策略并办理交台。

规划器按信息集（已揭晓双段可用位的历史）展开 AND-OR 树：拍前只揭晓本拍
可用位，信息集相同的轨迹共用同一决定；掉段只能在揭晓当拍使用，不能提前
选档。所有判定走普通 RUN 结算，数值一律使用 Fraction。
"""
from fractions import Fraction

from . import sim
from .inputs import ENDS, dump, exact, reject

MAX_BEATS = 6
MAX_GEARS = 3
MAX_TRACKS = 4
QUARTER = Fraction(1, 4)
REVEALS = {'both': {end: True for end in ENDS},
           'A': {'A': True, 'B': False},
           'B': {'A': False, 'B': True},
           'none': {end: False for end in ENDS}}


# ---------------------------------------------------------------- 输入解析

def _check_fields(value, names, code='INVALID_FIELDS'):
    if not isinstance(value, dict) or set(value) != set(names):
        reject(code)
    return value


def _fraction(value, low=None, high=None, code='INVALID_NUMBER'):
    result = exact(value) if isinstance(value, str) or type(value) is int else reject(code)
    if low is not None and result < low:
        reject('OUT_OF_RANGE')
    if high is not None and result > high:
        reject('OUT_OF_RANGE')
    return result


def _reveal(value):
    if value not in REVEALS:
        reject('INVALID_FIELDS')
    return value


def _track(value, beats):
    _check_fields(value, ('track_id', 'reveals'))
    track_id = value['track_id']
    if not isinstance(track_id, str) or not track_id.strip():
        reject('INVALID_ID')
    reveals = value['reveals']
    if not isinstance(reveals, list) or len(reveals) != beats or any(not isinstance(item, str) for item in reveals):
        reject('INVALID_FIELDS')
    return {'track_id': track_id, 'reveals': [_reveal(item) for item in reveals]}


def parse_open(value):
    """解析开单输入，所有分数转为 Fraction。"""
    _check_fields(value, ('scene_id', 'dock_id', 'line', 'energy_budget', 'a', 'U', 'P', 'beats', 'tracks'))
    beats_value = value['beats']
    if not isinstance(beats_value, list) or not 1 <= len(beats_value) <= MAX_BEATS:
        reject('INVALID_FIELDS')
    beats = []
    for row in beats_value:
        _check_fields(row, ('D',))
        gears = row['D']
        if not isinstance(gears, list) or not 1 <= len(gears) <= MAX_GEARS:
            reject('INVALID_FIELDS')
        choices = []
        for gear in gears:
            if type(gear) is not int or not 0 <= gear <= 8:
                reject('INVALID_INTEGER')
            if gear not in choices:
                choices.append(gear)
        if len(choices) != len(gears):
            reject('INVALID_FIELDS')
        beats.append(sorted(choices))
    tracks_value = value['tracks']
    if not isinstance(tracks_value, list) or not 1 <= len(tracks_value) <= MAX_TRACKS:
        reject('INVALID_FIELDS')
    tracks = [_track(item, len(beats)) for item in tracks_value]
    ids = [item['track_id'] for item in tracks]
    if len(set(ids)) != len(ids):
        reject('INVALID_ID')
    bias = _fraction(value['a'], -4, 4)
    _check_fields(value['U'], ENDS)
    targets = {end: _fraction(value['U'][end], 0, 8) for end in ENDS}
    power = value['P']
    if type(power) is not int or not 0 <= power <= 32:
        reject('INVALID_INTEGER')
    return {
        'scene_id': _identifier(value['scene_id']),
        'dock_id': _identifier(value['dock_id']),
        'line': _fraction(value['line'], 0, 20),
        'energy_budget': _fraction(value['energy_budget'], 0, None),
        'a': bias,
        'U': targets,
        'P': power,
        'beats': beats,
        'tracks': tracks,
    }


def parse_step(value):
    _check_fields(value, ('scene_id', 'dock_id', 'event_id', 'tick', 'expected_revision', 'D', 'reveal'))
    for key in ('scene_id', 'dock_id', 'event_id'):
        _identifier(value[key])
    if type(value['tick']) is not int or not 1 <= value['tick'] <= 256:
        reject('INVALID_INTEGER')
    if type(value['expected_revision']) is not int or not 0 <= value['expected_revision'] <= 256:
        reject('INVALID_INTEGER')
    if type(value['D']) is not int or not 0 <= value['D'] <= 8:
        reject('INVALID_INTEGER')
    return {'scene_id': value['scene_id'], 'dock_id': value['dock_id'],
            'event_id': value['event_id'], 'tick': value['tick'],
            'expected_revision': value['expected_revision'], 'D': value['D'],
            'reveal': _reveal(value['reveal'])}


def _identifier(value):
    if not isinstance(value, str) or not value.strip():
        reject('INVALID_ID')
    return value


# ---------------------------------------------------------------- 状态与结算

def snapshot_state(snapshot):
    """把 show 回执里的 JSON 快照转成规划器状态。"""
    vehicle = snapshot['vehicle']
    return {
        'vehicle': {key: exact(vehicle[key]) for key in ('x', 'v', 'W', 'Q')},
        'coil': {end: {key: exact(snapshot['coil'][end][key]) for key in ('I', 'H')}
                 | {'hot': snapshot['coil'][end]['hot']} for end in ENDS},
        'beam': {end: {key: exact(snapshot['beam'][end][key]) for key in ('b', 'r')} for end in ENDS},
        'cum': exact(snapshot.get('cumulative_energy') or 0),
    }


def profile_of(seed):
    raw = seed['state']['profile']
    return {cell: {end: exact(value) for end, value in ends.items()} for cell, ends in raw.items()}


def _copy_state(state):
    return {'vehicle': dict(state['vehicle']),
            'coil': {end: dict(state['coil'][end]) for end in ENDS},
            'beam': {end: dict(state['beam'][end]) for end in ENDS},
            'cum': state['cum']}


def settle(slip, state, gear, reveal):
    """按普通 RUN 结算一拍，返回 (新状态, 凭证)；任何越界返回 None。"""
    payload = {'action': 'RUN', 'a': slip['a'], 'U': dict(slip['U']), 'D': gear,
               'P': slip['P'], 'available': dict(REVEALS[reveal])}
    before = {'state': 'RUNNING', 'count': 0, 'qualifying_ticks': [], **state['vehicle']}
    magnets = {end: dict(state['coil'][end]) for end in ENDS}
    nodes = {end: dict(state['beam'][end]) for end in ENDS}
    next_magnets, next_nodes, coils, loads, segments, bus, protection = sim.step(
        before, magnets, nodes, slip['_profile'], payload, 1, state['cum'])
    after = protection['after']
    contact = bool(protection['contact_ends'])
    interlock = bool(protection['hot_ends'])
    energy = bus['energy']
    next_state = {'vehicle': {key: after[key] for key in ('x', 'v', 'W', 'Q')},
                  'coil': next_magnets, 'beam': next_nodes,
                  'cum': bus['cumulative_energy']}
    evidence = {'D': gear, 'reveal': reveal, 'Q': bus['Q'], 'energy': energy,
                'cumulative_energy': bus['cumulative_energy'],
                'x': after['x'], 'v': after['v'], 'contact': contact,
                'thermal_interlock': interlock,
                'r': {end: next_nodes[end]['r'] for end in ENDS}}
    if contact or interlock or after['state'] == 'END' or after['x'] > slip['line'] \
            or next_state['cum'] - slip['_baseline'] > slip['energy_budget']:
        return None, evidence
    return next_state, evidence


def inspection_ok(slip, state, evidence):
    """静置检查拍：零牵引请求，进收拍都在刻线且零速，两端残振绝对值 ≤ 1/4。"""
    if evidence['D'] != 0 or evidence['Q'] != 0 or evidence['energy'] != 0:
        return False
    if state['vehicle']['x'] != slip['line'] or state['vehicle']['v'] != 0:
        return False
    return all(abs(state['beam'][end]['r']) <= QUARTER for end in ENDS)


# ---------------------------------------------------------------- 规划器

def _state_key(state):
    return dump((state['vehicle'], state['coil'], state['beam'], state['cum']))


def plan(slip, root):
    """返回 Pareto 前沿策略列表，按（最晚交台拍, 最多耗能）稳定排序。

    纯函数式构造：每个候选都是不可变拼接的新字典，递归间不共享任何可变
    容器，杜绝 memo 候选被父级原地污染。保证在出口对完整轨迹统一计算。
    续报时把已办拍截掉、轨迹前缀同步截断后从相对拍 0 重新进入。
    """
    depth = len(slip['beats'])
    memo = {}

    def row_for(track_id, at, state, evidence, gear, reveal):
        return {'tick': at + 1, 'reveal': reveal, 'D': gear,
                'x0': state['vehicle']['x'], 'v0': state['vehicle']['v'],
                'x': evidence['x'], 'v': evidence['v'],
                'energy': evidence['energy'],
                'cumulative_energy': evidence['cumulative_energy'] - slip['_baseline']}

    def solve(at, history, state):
        key = (at, history, _state_key(state))
        if key in memo:
            return memo[key]
        if at == depth:
            memo[key] = ()
            return ()
        members = [track for track in slip['tracks']
                   if tuple(track['reveals'][:at]) == tuple(history)]
        branches = {}
        for track in members:
            branches.setdefault(track['reveals'][at], []).append(track)
        per_branch = {}
        for reveal, group in branches.items():
            options = []
            for gear in slip['beats'][at]:
                next_state, evidence = settle(slip, _copy_state(state), gear, reveal)
                if next_state is None or next_state['vehicle']['x'] > slip['line']:
                    continue
                # 已在刻线停稳（进拍零速）：之后只许零牵引并留在刻线，直到交台
                if state['vehicle']['x'] == slip['line'] and state['vehicle']['v'] == 0:
                    if gear != 0 or next_state['vehicle']['x'] != slip['line'] \
                            or next_state['vehicle']['v'] != 0:
                        continue
                if at == depth - 1:
                    if not inspection_ok(slip, next_state, evidence):
                        continue
                    tails = ({'tree': (), 'maneuvers': ()},)
                else:
                    tails = solve(at + 1, (*history, reveal), next_state)
                    if not tails:
                        continue
                node = ((at, history), {'reveal': reveal, 'D': gear})
                for tail in tails:
                    tree = (*tail['tree'], node)
                    added = tuple((track['track_id'],
                                   row_for(track['track_id'], at, state, evidence, gear, reveal))
                                  for track in group)
                    maneuvers = (*tail['maneuvers'], *added)
                    options.append({'tree': tree, 'maneuvers': maneuvers})
            if not options:
                memo[key] = ()
                return ()
            per_branch[reveal] = tuple(options)
        memo[key] = _merge(per_branch)
        return memo[key]

    raw = solve(0, (), root)
    policies = []
    seen = set()
    for candidate in raw:
        # 节点键含拍号、揭晓前历史与本拍揭晓，同拍不同信息集的决定共存
        tree = {f'{at + 1}:{_history_key(history)}>{node["reveal"]}': node
                for (at, history), node in candidate['tree']}
        maneuvers = {}
        for track_id, row in candidate['maneuvers']:
            maneuvers.setdefault(track_id, []).append(dict(row))
        signature = dump((tree, maneuvers))
        if signature in seen:
            continue
        seen.add(signature)
        annotated = _annotate(slip, {'tree': tree, 'maneuvers': maneuvers})
        if annotated is not None:
            for rows in annotated['maneuvers'].values():
                rows.sort(key=lambda row: row['tick'])
            policies.append(annotated)
    return _pareto(policies)


def _history_key(history):
    return '>'.join(history) if history else '-'


def _merge(per_branch):
    """把各信息集分支上的结构候选按笛卡儿合并为覆盖整组轨迹的完整树。"""
    reveals = list(per_branch)
    if len(reveals) == 1:
        return per_branch[reveals[0]]
    combos = ((),)
    for reveal in reveals:
        combos = tuple(combo + (candidate,) for combo in combos for candidate in per_branch[reveal])
    return tuple({'tree': tuple(node for candidate in combo for node in candidate['tree']),
                  'maneuvers': tuple(item for candidate in combo for item in candidate['maneuvers'])}
                 for combo in combos)


def _annotate(slip, candidate):
    """对完整轨迹算交台保证：首个合格静置检查拍为该轨迹交台拍，取跨轨迹最坏值。"""
    handover, energy = 0, Fraction(0)
    expected = set(slip['tracks'][index]['track_id'] for index in range(len(slip['tracks'])))
    if set(candidate['maneuvers']) != expected:
        return None
    for track_id, rows in candidate['maneuvers'].items():
        qualifying = [row['tick'] for row in rows
                      if row['x0'] == slip['line'] and row['v0'] == 0
                      and row['x'] == slip['line'] and row['v'] == 0
                      and row['D'] == 0 and row['energy'] == 0]
        if not qualifying:
            return None
        handover = max(handover, min(qualifying))
        energy = max(energy, max(row['cumulative_energy'] for row in rows))
    return {'tree': candidate['tree'], 'maneuvers': candidate['maneuvers'],
            'guarantee': {'handover_tick': handover, 'energy': energy}}


def _pareto(policies):
    """剔除被支配的走法。

    另一策略在交台拍与耗能两维都不差、且至少一维严格更优时才构成支配。
    保证完全相同的不同决策树互不支配，全部保留（它们对应不同轨迹走法）。
    """
    frontier = []
    for policy in policies:
        dominated = False
        for other in policies:
            if other is policy:
                continue
            no_worse = (other['guarantee']['handover_tick'] <= policy['guarantee']['handover_tick']
                        and other['guarantee']['energy'] <= policy['guarantee']['energy'])
            strictly_better = (other['guarantee']['handover_tick'] < policy['guarantee']['handover_tick']
                               or other['guarantee']['energy'] < policy['guarantee']['energy'])
            if no_worse and strictly_better:
                dominated = True
                break
        if not dominated:
            frontier.append(policy)
    frontier.sort(key=lambda p: (p['guarantee']['handover_tick'], p['guarantee']['energy'], dump(p['tree'])))
    return frontier


def open_slip(spec, seed_state, profile, baseline):
    """补齐规划上下文并做可行性检查，返回可入库的靠台单。"""
    slip = dict(spec)
    slip['_profile'] = profile
    slip['_baseline'] = baseline
    root = snapshot_state(seed_state)
    policies = plan(slip, root)
    if not policies:
        reject('DOCKING_INFEASIBLE')
    return slip, policies


def continuation(slip, state, tick, reveal, history):
    """当前拍揭晓后，给出各合法 D 档的续报可行性（查询不推进台账）。

    只评估与已揭晓历史相容的轨迹。尾单截掉已办拍、轨迹前缀同步截断，
    从相对拍 0 重新规划；预算口径仍相对开单修订，基准不变。
    """
    start = tick - 1
    compatible = [track for track in slip['tracks']
                  if tuple(track['reveals'][:start]) == tuple(history)]
    tail = dict(slip)
    tail['beats'] = slip['beats'][start:]
    tail['tracks'] = [{'track_id': item['track_id'], 'reveals': item['reveals'][start:]}
                      for item in compatible]
    choices = []
    for gear in slip['beats'][start]:
        next_state, evidence = settle(slip, _copy_state(state), gear, reveal)
        if next_state is None:
            choices.append({'D': gear, 'feasible': False, 'reason': 'DOCKING_BREACH'})
            continue
        if tick == len(slip['beats']):
            ok = inspection_ok(slip, next_state, evidence)
            choices.append({'D': gear, 'feasible': ok,
                            'reason': None if ok else 'DOCKING_NO_CONTINUATION'})
            continue
        # 尾单第一拍即当前揭晓拍，前缀为空；后续拍按尾单相对索引展开
        sub, sub_state = _after_first(tail, next_state, reveal)
        rest = plan(sub, sub_state)
        choices.append({'D': gear, 'feasible': bool(rest),
                        'reason': None if rest else 'DOCKING_NO_CONTINUATION'})
    return choices


def _after_first(tail, next_state, reveal):
    """构造跳过当前拍（已虚拟选定）后的子尾单，状态为该拍收拍状态。"""
    sub = dict(tail)
    sub['beats'] = tail['beats'][1:]
    sub['tracks'] = [{'track_id': item['track_id'], 'reveals': item['reveals'][1:]}
                     for item in tail['tracks'] if item['reveals'][0] == reveal]
    return sub, next_state
