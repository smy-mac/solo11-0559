from fractions import Fraction
from .beam import clip
from .inputs import ENDS


def step(magnets, gaps, loads, targets, *, locked=False):
    contact = any(gap <= 1 for gap in gaps.values())
    after, evidence = {}, {}
    for end in ENDS:
        old = magnets[end]
        current, heat, hot = old['I'], old['H'], old['hot']
        target = targets[end]
        limited = min(target, 4) if hot else target
        gap, load = gaps[end], loads[end]
        isolated = contact or locked
        actual = 0 if isolated else current + clip(limited - current, -2, 2)
        force = 0 if isolated else actual ** 2 / gap ** 2
        new_heat = max(0, heat + Fraction(1, 8) * actual ** 2 - 3)
        new_hot = new_heat > 4 if hot else new_heat >= 8
        reasons = []
        if contact:
            reasons.append('CONTACT')
        if locked:
            reasons.append('PROTECTION_LOCK')
        if limited != target:
            reasons.append('THERMAL_DERATE')
        if not isolated and actual != limited:
            reasons.append('SLEW_LIMIT')
        if force < load:
            reasons.append('SUPPORT_SHORT')
        after[end] = dict(I=actual, H=new_heat, hot=new_hot)
        evidence[end] = dict(I=current, U=target, u=limited, J=actual, H=heat,
                             H_next=new_heat, hot=hot, hot_next=new_hot, g=gap, L=load,
                             F=force, margin=force-load, isolated=isolated,
                             thermal='HOT' if new_hot else 'COOL', reasons=reasons)
    return after, evidence
