from fractions import Fraction
from . import beam, coil, drive, supply
from .inputs import ENDS, reject


ACTIONS = {'RUNNING': ('RUN',), 'ARMED': ('RUN',),
           'LATCHED': ('HOLD', 'UNLOAD', 'VERIFY'), 'END': ()}


def _verification(action, W, gaps, coils, next_magnets, next_nodes):
    if action != 'VERIFY':
        return None, []
    observed = {end: dict(g=gaps[end], J=coils[end]['J'], H=next_magnets[end]['H'],
                          r=next_nodes[end]['r']) for end in ENDS}
    failures = []
    if W != 0:
        failures.append('VERIFY_LOADED')
    for end, row in observed.items():
        for field, failed in [('GAP', row['g'] < 2), ('CURRENT', row['J'] != 0),
                              ('HEAT', row['H'] > 4), ('VIBRATION', abs(row['r']) > Fraction(1, 2))]:
            if failed:
                failures.append(f'VERIFY_{field}_{end}')
    return dict(W=W, ends=observed, failures=failures, passed=not failures), failures


def step(before, magnets, nodes, profile, payload, tick, cumulative, *, shared=False):
    state = before['state']
    action = payload['action']
    if action not in ACTIONS[state]:
        reject('TERMINAL' if state == 'END' else 'ACTION_NOT_ALLOWED')
    x, v, old_weight, old_thrust = (Fraction(before[key]) for key in ('x', 'v', 'W', 'Q'))
    unloading = action == 'UNLOAD'
    W = Fraction(0) if unloading else old_weight
    next_nodes, loads = beam.step(nodes, profile, x=x, W=W, Q=old_thrust,
                                  a=payload['a'], q_tick=tick-1)
    contacts = [end for end in ENDS if loads[end]['contact']]
    gaps = {end: loads[end]['g'] for end in ENDS}
    supply_row = None

    if not shared or action != 'RUN':
        next_magnets, coils = coil.step(
            magnets, gaps, {end: loads[end]['L'] for end in ENDS},
            payload['U'], locked=state == 'LATCHED')
        hot_ends = [end for end in ENDS if next_magnets[end]['hot']]
        interlocks = []
        if action != 'RUN':
            interlocks.append('PROTECTION_LOCK')
        if contacts:
            interlocks.append('CONTACT')
        if hot_ends:
            interlocks.append('THERMAL_INTERLOCK')
        segments, bus = drive.step(x=x, v=v, interlocks=interlocks, cumulative=cumulative,
                                   **{key: payload[key] for key in ('D', 'P', 'available')})
        if shared:
            supply_row = _record(action, payload, coils, segments, bus, contacts,
                                 hot_ends, outcome='contact' if contacts else 'locked')
    else:
        next_magnets, coils, segments, bus, hot_ends, supply_row = _shared_run(
            magnets, gaps, loads, payload, x, v, contacts, cumulative)

    interlocks = []
    if action != 'RUN':
        interlocks.append('PROTECTION_LOCK')
    if contacts:
        interlocks.append('CONTACT')
    if hot_ends:
        interlocks.append('THERMAL_INTERLOCK')
    if supply_row is not None and supply_row['outcome'] == 'supply_hold':
        interlocks.append('SUPPLY_HOLD')

    after = dict(x=x, v=0, Q=bus['Q'], W=W, state='LATCHED', count=0, qualifying_ticks=[])
    reasons = interlocks.copy()
    if action == 'RUN' and not contacts and supply_row is not None and \
            supply_row['outcome'] == 'supply_hold':
        pass  # 供电抱停：冻结在进拍位置，不按零推力滑行
    elif action == 'RUN' and not contacts:
        speed = beam.clip(v + Fraction(bus['Q'], 4) - 1, 0, 4)
        position = min(20, x + speed)
        after.update(x=position, v=0 if position == 20 else speed,
                     state='END' if position == 20 else 'RUNNING')
    verification, failures = _verification(action, W, gaps, coils, next_magnets, next_nodes)
    if verification is not None:
        if not failures:
            qualifying = [*before['qualifying_ticks'], tick]
            after.update(count=len(qualifying), qualifying_ticks=qualifying,
                         state='ARMED' if len(qualifying) == 2 else 'LATCHED')
        reasons.extend(failures)
    protection = dict(before=before, after=after, action=action, contact_ends=contacts,
                      hot_ends=hot_ends, verification=verification, reasons=reasons)
    return next_magnets, next_nodes, coils, loads, segments, bus, protection, supply_row


def _shared_run(magnets, gaps, loads, payload, x, v, contacts, cumulative):
    if contacts:  # 触地仍走原触地保护：双铁硬切、零牵引
        next_magnets, coils = coil.step(magnets, gaps, {end: loads[end]['L'] for end in ENDS},
                                        payload['U'])
        segments, bus = drive.step(x=x, v=v, D=payload['D'], P=payload['P'],
                                   available=payload['available'], interlocks=['CONTACT'],
                                   cumulative=cumulative)
        hot_ends = [end for end in ENDS if next_magnets[end]['hot']]
        row = _record('RUN', payload, coils, segments, bus, contacts, hot_ends,
                      outcome='contact', requested=payload['U'])
        return next_magnets, coils, segments, bus, hot_ends, row

    decision, trials = supply.evaluate(
        magnets, gaps, {end: loads[end]['L'] for end in ENDS}, payload, x=x, v=v)
    if decision['outcome'] == 'supply_hold':
        # 供电保护抱停：双铁硬切，温升按硬切后的电流结算，梁已按进拍受载更新
        next_magnets, coils = coil.step(magnets, gaps, {end: loads[end]['L'] for end in ENDS},
                                        payload['U'], isolate=True, cut=True)
        segments, bus = drive.step(x=x, v=v, D=payload['D'], P=payload['P'],
                                   available=payload['available'],
                                   interlocks=['SUPPLY_HOLD', 'PROTECTION_LOCK'],
                                   cumulative=cumulative)
        # 抱停是保护性零兑现，预算/中断类原因不再单列；硬切下的支承欠账由 SUPPLY_HOLD 表达
        for row in segments.values():
            row['reasons'] = [r for r in row['reasons']
                              if r in ('SEGMENT_DOWN', 'SUPPLY_HOLD', 'PROTECTION_LOCK')]
        bus['reasons'] = [r for r in bus['reasons']
                          if r in ('SEGMENT_DOWN', 'SUPPLY_HOLD', 'PROTECTION_LOCK')]
        for row in coils.values():
            row['reasons'] = [r for r in row['reasons'] if r != 'SUPPLY_SHORT']
        hot_ends = [end for end in ENDS if next_magnets[end]['hot']]
        row = _record('RUN', payload, coils, segments, bus, contacts, hot_ends,
                      outcome='supply_hold', trials=trials, requested=payload['U'])
        return next_magnets, coils, segments, bus, hot_ends, row

    choice = decision['choice']
    targets, next_magnets, coils = choice['targets'], choice['magnets'], choice['ledgers']
    hot_ends = choice['hot_ends']
    budget = payload['P'] - choice['coil_watts']
    # 热锁从实际选择的电流算出；新热锁按原联锁切断牵引。牵引只拿剩余瓦数
    interlocks = ['THERMAL_INTERLOCK'] if hot_ends else []
    segments, bus = drive.step(x=x, v=v, D=payload['D'], P=budget,
                               available=payload['available'], interlocks=interlocks,
                               cumulative=cumulative)
    bus['P'] = payload['P']  # 母线仍记整车功率，分流凭证在 supply 行
    row = _record('RUN', payload, coils, segments, bus, contacts, hot_ends,
                  outcome=decision['outcome'], policy=decision['policy'],
                  targets=targets, trials=trials, requested=payload['U'])
    return next_magnets, coils, segments, bus, hot_ends, row


def _compact_ledger(ledgers):
    return {end: {key: ledgers[end][key] for key in
                  ('U', 'u', 'J', 'g', 'L', 'F', 'margin', 'H_next', 'hot_next', 'thermal')}
            for end in ENDS}


def _record(action, payload, coils, segments, bus, contacts, hot_ends, *, outcome,
            policy=None, targets=None, trials=None, requested=None):
    coil_watts = sum(coils[end]['J'] for end in ENDS)
    traction_power = bus['power']
    chosen = {
        'outcome': outcome, 'policy': policy,
        'requested': requested if requested is not None else payload['U'],
        'targets': targets if targets is not None else payload['U'],
        'coils': _compact_ledger(coils),
        'segments': {end: {key: segments[end][key] for key in
                           ('w', 'available', 'k', 'j', 'c', 'back_emf', 'T',
                            'actual_current', 'actual_thrust')} for end in ENDS},
        'coil_power': coil_watts, 'traction_power': traction_power,
        'total_power': coil_watts + traction_power, 'P': payload['P'],
        'contact_ends': contacts, 'hot_ends': hot_ends,
        'traction_budget': payload['P'] - coil_watts,
        'candidates': None,
    }
    if trials is not None:
        chosen['candidates'] = [
            {'targets': trial['targets'],
             'J': {end: trial['ledgers'][end]['J'] for end in ENDS},
             'margin': {end: trial['ledgers'][end]['margin'] for end in ENDS},
             'coil_power': trial['coil_watts'],
             'traction_budget': payload['P'] - trial['coil_watts'],
             'candidate_Q': trial['bus']['candidate_thrust'],
             'hot_ends': trial['hot_ends'], 'eligible': trial['eligible']}
            for trial in trials]
    return chosen
