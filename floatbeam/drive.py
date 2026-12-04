from fractions import Fraction
from .beam import clip
from .inputs import ENDS


def step(*, x, v, D, P, available, interlocks=(), cumulative=0):
    rear = clip(Fraction(1, 2) * (x - 8), 0, 1)
    weights = {'A': 1 - rear, 'B': rear}
    offered = {end: weights[end] * D if available[end] else 0 for end in ENDS}
    voltage = 1 + v
    requested = voltage * sum(offered.values())
    ratio = min(1, Fraction(P, requested)) if requested else 1
    segments = {}
    for end in ENDS:
        weight = weights[end]
        k, j = weight * D, offered[end]
        candidate = ratio * j
        back = weight * v
        thrust = max(0, candidate - back)
        reasons = []
        if k != j:
            reasons.append('SEGMENT_DOWN')
        if candidate < j:
            reasons.append('BUS_LIMIT')
        if j > 0 and back > 0 and candidate <= back:
            reasons.append('BACK_EMF')
        if k:
            reasons.extend(interlocks)
        segments[end] = dict(w=weight, available=available[end], k=k, j=j, lost=k-j,
                             c=candidate, back_emf=back, T=thrust,
                             actual_current=0 if interlocks else candidate,
                             actual_thrust=0 if interlocks else thrust, reasons=reasons)
    power = voltage * sum(row['actual_current'] for row in segments.values())
    thrust = sum(row['actual_thrust'] for row in segments.values())
    reasons = sorted(set(interlocks).union(*(row['reasons'] for row in segments.values())))
    if D > 0 and not thrust:
        reasons.append('INTERRUPTED')
    bus = dict(x=x, v=v, D=D, P=P, E=voltage, R=requested, s=ratio, Q=thrust,
               candidate_power=voltage * sum(row['c'] for row in segments.values()),
               candidate_thrust=sum(row['T'] for row in segments.values()), power=power,
               energy=power, cumulative_energy=Fraction(cumulative) + power, reasons=reasons)
    return segments, bus
