from fractions import Fraction
from .beam import clip
from .inputs import ENDS


def settle(old, target, gap, load, *, contact=False, locked=False, isolate=False, cut=False):
    """结算单端电磁铁一拍。共电源抱停用 isolate/cut 强制硬切并补记原因。"""
    current, heat, hot = old['I'], old['H'], old['hot']
    limited = min(target, 4) if hot else target
    isolated = contact or locked or isolate
    actual = 0 if (isolated or cut) else current + clip(limited - current, -2, 2)
    force = 0 if isolated else actual ** 2 / gap ** 2
    new_heat = max(0, heat + Fraction(1, 8) * actual ** 2 - 3)
    new_hot = new_heat > 4 if hot else new_heat >= 8
    reasons = []
    if contact:
        reasons.append('CONTACT')
    if locked or isolate:
        reasons.append('PROTECTION_LOCK')
    if cut:
        reasons.append('SUPPLY_HOLD')
    if limited != target:
        reasons.append('THERMAL_DERATE')
    if not isolated and not cut and actual != limited:
        reasons.append('SLEW_LIMIT')
    if force < load:
        reasons.append('SUPPLY_SHORT' if cut else 'SUPPORT_SHORT')
    return dict(I=actual, H=new_heat, hot=new_hot), dict(
        I=current, U=target, u=limited, J=actual, H=heat, H_next=new_heat, hot=hot,
        hot_next=new_hot, g=gap, L=load, F=force, margin=force - load, isolated=isolated,
        thermal='HOT' if new_hot else 'COOL', reasons=reasons)


def step(magnets, gaps, loads, targets, *, locked=False, isolate=False, cut=False):
    contact = any(gap <= 1 for gap in gaps.values())
    after, evidence = {}, {}
    for end in ENDS:
        after[end], evidence[end] = settle(
            magnets[end], targets[end], gaps[end], loads[end],
            contact=contact, locked=locked, isolate=isolate, cut=cut)
    return after, evidence
