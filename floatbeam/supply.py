"""共电源供电方式。

两端线圈与长定子共用同一台限功率电源。一拍内：
1. 各端目标 U 可下调到不超过原请求的整安培档，也可保留原分数目标；
2. 线圈每实际取用 1 A 占 1 W，双铁实电流之和与牵引实耗必须在整车功率 P 内；
3. 用每档实电流（旧热锁限档、限斜率照算）得到的吸力核对两端裕量；
4. 剩余瓦数交给长定子，交叠权重、掉段、反电势按 drive.py 结算。

选档原则全库固定为 THRUST_FIRST：先比较实推力，再比较较弱一端的裕量。
MARGIN_FIRST 仅作为台架对照实现暴露，便于核对两种稳定原则的差异。
"""
from fractions import Fraction
from . import coil, drive
from .inputs import ENDS

MARGIN_FIRST = 'margin_first'
THRUST_FIRST = 'thrust_first'
POLICY = THRUST_FIRST


def candidate_levels(target):
    """候选档：原请求（允许分数）加上不超过它的全部整数安培档。"""
    levels = {target}
    floor = int(target)  # target >= 0
    levels.update(range(floor + 1))
    return sorted(levels)


def _traction(payload, x, v, remaining):
    segments, bus = drive.step(
        x=x, v=v, D=payload['D'], P=max(Fraction(0), remaining),
        available=payload['available'])
    return segments, bus


def evaluate(magnets, gaps, loads, payload, *, x, v, policy=POLICY):
    """枚举候选档组并按固定原则选档，或判定供电抱停。返回 (决定, 明细列表)。"""
    levels = {end: candidate_levels(payload['U'][end]) for end in ENDS}
    trials = []
    for ua in levels['A']:
        for ub in levels['B']:
            targets = {'A': ua, 'B': ub}
            states, ledgers = {}, {}
            for end in ENDS:
                states[end], ledgers[end] = coil.settle(
                    magnets[end], targets[end], gaps[end], loads[end])
            coil_watts = sum(ledgers[end]['J'] for end in ENDS)
            eligible = (coil_watts <= payload['P']
                        and all(ledgers[end]['margin'] >= 0 for end in ENDS))
            segments, bus = _traction(payload, x, v, payload['P'] - coil_watts)
            hot_ends = [end for end in ENDS if states[end]['hot']]
            trial = dict(targets=targets, magnets=states, ledgers=ledgers,
                         segments=segments, bus=bus, coil_watts=coil_watts,
                         hot_ends=hot_ends, eligible=eligible)
            trials.append(trial)
    feasible = [trial for trial in trials if trial['eligible']]
    if not feasible:
        return dict(outcome='supply_hold'), trials

    def keys(trial):
        weakest = min(trial['ledgers'][end]['margin'] for end in ENDS)
        thrust = trial['bus']['Q']
        if policy == MARGIN_FIRST:
            ranking = (weakest, thrust)
        else:
            ranking = (thrust, weakest)
        return (*ranking, -trial['coil_watts'],
                -trial['targets']['A'], -trial['targets']['B'])

    safe = [trial for trial in feasible if not trial['hot_ends']]
    pool = safe if safe else feasible
    return dict(outcome='selected' if safe else 'thermal_interlock',
                policy=policy, choice=max(pool, key=keys), trials=trials), trials
