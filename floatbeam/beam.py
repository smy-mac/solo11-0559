from fractions import Fraction
from .inputs import ENDS


def clip(value, low, high):
    return min(high, max(low, value))


def step(nodes, profile, *, x, W, Q, a, q_tick=None):
    cell = x // 1
    half = Fraction(1, 2)
    midpoint = W * half
    shift = clip(Q * half + a, -midpoint, midpoint)
    loads = {'A': midpoint - shift, 'B': midpoint + shift}
    after, evidence = {}, {}
    for end in ENDS:
        b, r = nodes[end]['b'], nodes[end]['r']
        p = profile.get(str(cell), {}).get(end, 0)
        load = loads[end]
        gap = 4 + p - b - (load - 4) * half
        target = load * half - 2
        vibration = (r + target - b) * half
        after[end] = {'b': b + vibration, 'r': vibration}
        evidence[end] = dict(x=x, cell=cell, W=W, Q=Q, q_tick=q_tick, a=a, m=shift,
                             L=load, p=p, b=b, r=r, g=gap, d=target,
                             b_next=b + vibration, r_next=vibration, contact=gap <= 1)
    return after, evidence
