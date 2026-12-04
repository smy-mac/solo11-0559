from fractions import Fraction
from . import beam, coil, drive
from .inputs import ENDS, reject


ACTIONS = {'RUNNING': ('RUN',), 'ARMED': ('RUN',),
           'LATCHED': ('HOLD', 'UNLOAD', 'VERIFY'), 'END': ()}


def step(before, magnets, nodes, profile, payload, tick, cumulative):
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
    next_magnets, coils = coil.step(magnets, gaps, {end: loads[end]['L'] for end in ENDS},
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
    after = dict(x=x, v=0, Q=bus['Q'], W=W, state='LATCHED', count=0, qualifying_ticks=[])
    verification = None
    reasons = interlocks.copy()
    if action == 'RUN' and not contacts:
        speed = beam.clip(v + Fraction(bus['Q'], 4) - 1, 0, 4)
        position = min(20, x + speed)
        after.update(x=position, v=0 if position == 20 else speed,
                     state='END' if position == 20 else 'RUNNING')
    if action == 'VERIFY':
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
        verification = dict(W=W, ends=observed, failures=failures, passed=not failures)
        if not failures:
            qualifying = [*before['qualifying_ticks'], tick]
            after.update(count=len(qualifying), qualifying_ticks=qualifying,
                         state='ARMED' if len(qualifying) == 2 else 'LATCHED')
        reasons.extend(failures)
    protection = dict(before=before, after=after, action=action, contact_ends=contacts,
                      hot_ends=hot_ends, verification=verification, reasons=reasons)
    return next_magnets, next_nodes, coils, loads, segments, bus, protection
