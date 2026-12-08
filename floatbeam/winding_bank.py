"""绕组盒余量账。

一个有实际电流的段在一拍内必须由一个有独立编号的绕组盒独自承接，不能拼盒，
同一个盒也不能在同一拍承接两段。每拍先按原物理规则结算出各段实际电流，
再由本模块配盒并按 实际电流 × 1 s 扣减安秒余量；恰好扣到零可以过账。
"""
import copy
from fractions import Fraction
from . import sim
from .inputs import ENDS, reject

MAX_BOXES = 6
SHORTAGE = 'WINDING_SHORTAGE'


def parse_bank(value):
    """校验种子里的 winding_bank，返回带 Fraction 余量的规范化盒清单。"""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_BOXES:
        reject('INVALID_FIELDS')
    boxes, ids = [], set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {'id', 'allow', 'remaining'}:
            reject('INVALID_FIELDS')
        box_id = item['id']
        if not isinstance(box_id, str) or not box_id.strip():
            reject('INVALID_ID')
        if box_id in ids:
            reject('INVALID_ID')
        ids.add(box_id)
        allow = item['allow']
        if not isinstance(allow, list) or not allow or len(set(allow)) != len(allow) \
                or any(end not in ENDS for end in allow):
            reject('INVALID_FIELDS')
        remaining = item['remaining']
        if type(remaining) is int:
            remaining = Fraction(remaining)
        elif isinstance(remaining, str):
            try:
                remaining = Fraction(remaining)
            except (ValueError, ZeroDivisionError):
                reject('INVALID_NUMBER')
        else:
            reject('INVALID_NUMBER')
        if not 0 <= remaining <= 10000:
            reject('OUT_OF_RANGE')
        boxes.append({'id': box_id, 'allow': tuple(sorted(allow)),
                      'remaining': remaining})
    return boxes


def seed_rows(boxes):
    """种子拍（tick=0）的账库行：只登记原始余额，不发生消耗。"""
    return {box['id']: {'id': box['id'], 'allow': list(box['allow']),
                        'remaining': box['remaining'], 'used': Fraction(0),
                        'draw': Fraction(0), 'segment': None} for box in boxes}


def read_boxes(rows):
    """把账库行读回 Fraction 余量的盒清单，按编号排序保持确定性。"""
    boxes = []
    for box_id in sorted(rows):
        row = rows[box_id]
        boxes.append({'id': row['id'], 'allow': tuple(sorted(row['allow'])),
                      'remaining': Fraction(row['remaining'])})
    return boxes


def _eligible(boxes, end, draw):
    """可承接该段、且余量充足的盒；专用盒优先，同档按编号。"""
    return sorted((box for box in boxes
                   if end in box['allow'] and box['remaining'] >= draw),
                  key=lambda box: (len(box['allow']) > 1, box['id']))


def feasible(boxes, demand):
    """枚举全部可行接线。

    返回按确定性顺序排列的 (end, box_id) 元组列表，只含有实际电流的段。
    排序原则即默认推荐的业务原则：优先消耗只能接一段的专用盒，把可接任一段
    的灵活盒留给后续试验；同等灵活度下按 A、B 段及盒编号确定顺序。
    """
    live = [end for end in ENDS if demand[end] > 0]
    results = []

    def search(index, taken, assignment):
        if index == len(live):
            results.append(tuple(assignment))
            return
        end = live[index]
        for box in _eligible(boxes, end, demand[end]):
            if box['id'] in taken:
                continue
            search(index + 1, taken | {box['id']},
                   assignment + [(end, box['id'])])

    search(0, set(), [])
    return results


def check_prescribed(boxes, demand, wiring):
    """核定班组指定的逐段接线，结构错误拒绝字段，余量/资格不足退回报送。"""
    live = [end for end in ENDS if demand[end] > 0]
    if not isinstance(wiring, dict) or set(wiring) != set(live):
        reject('INVALID_FIELDS')
    assignment = []
    for end in live:
        box_id = wiring[end]
        box = next((item for item in boxes if item['id'] == box_id), None)
        if box is None or end not in box['allow'] or box['remaining'] < demand[end]:
            reject(SHORTAGE)
        if any(other == box_id for other in (wiring[e] for e in live if e != end)):
            reject(SHORTAGE)
        assignment.append((end, box_id))
    return assignment


def ledger_rows(boxes, demand, assignment):
    """按确定接线扣量，返回本拍账库行（含扣前余额、扣量、扣后余额）。"""
    chosen = {end: box_id for end, box_id in assignment}
    rows = {}
    for box in boxes:
        end = next((item for item, box_id in chosen.items() if box_id == box['id']), None)
        draw = demand[end] if end is not None else Fraction(0)
        rows[box['id']] = {'id': box['id'], 'allow': list(box['allow']),
                           'remaining': box['remaining'] - draw,
                           'used': draw, 'draw': draw, 'segment': end}
    return rows


def apply_draw(boxes, assignment, demand):
    """在内存盒清单上扣量，返回扣后的新清单。"""
    chosen = {end: box_id for end, box_id in assignment}
    result = []
    for box in boxes:
        end = next((item for item, box_id in chosen.items() if box_id == box['id']), None)
        draw = demand[end] if end is not None else Fraction(0)
        result.append({**box, 'remaining': box['remaining'] - draw})
    return result


def _best_pair(first, second):
    if first is None or second > first:
        return second
    return first


def continuation(boxes):
    """描述当前余量还能接续哪些课。

    single：只开一段时，A、B 各自能承接的最大安秒数（单盒独自承接）。
    dual：两段同时有电流时，两段各由一个独立盒承接所能支持的最大 (A,B)
          安秒需求组合，按先 A 后 B 的字典序取最大；无可行双段接法时为 null。
    """
    single = {end: max((box['remaining'] for box in boxes if end in box['allow']),
                       default=Fraction(0)) for end in ENDS}
    best = None
    for box_a in boxes:
        if 'A' not in box_a['allow']:
            continue
        for box_b in boxes:
            if 'B' not in box_b['allow'] or box_b['id'] == box_a['id']:
                continue
            pair = (min(box_a['remaining'], box_b['remaining']),) * 2
            best = _best_pair(best, pair)
    return {'single': single, 'dual': list(best) if best is not None else None}


class MemoryScene:
    """查单专用的内存场景：逐拍重放 sim 物理，不落库、不推进真实场景。"""

    def __init__(self, profile, magnets, nodes, vehicle, cumulative, boxes=None):
        self.profile = profile
        self.magnets = magnets
        self.nodes = nodes
        self.vehicle = vehicle
        self.cumulative = cumulative
        self.boxes = copy.deepcopy(boxes)

    def run(self, payload, tick):
        next_magnets, next_nodes, coils, loads, segments, bus, protection = sim.step(
            self.vehicle, self.magnets, self.nodes, self.profile,
            payload, tick, self.cumulative)
        demand = {end: segments[end]['actual_current'] for end in ENDS}
        result = dict(magnets=next_magnets, nodes=next_nodes, coils=coils, loads=loads,
                      segments=segments, bus=bus, protection=protection, demand=demand)
        self.vehicle = protection['after']
        self.magnets = next_magnets
        self.nodes = next_nodes
        self.cumulative = bus['cumulative_energy']
        return result

    def clone(self):
        return MemoryScene(self.profile, copy.deepcopy(self.magnets),
                           copy.deepcopy(self.nodes), copy.deepcopy(self.vehicle),
                           self.cumulative, self.boxes)

    def restore(self, snapshot):
        self.magnets = copy.deepcopy(snapshot.magnets)
        self.nodes = copy.deepcopy(snapshot.nodes)
        self.vehicle = copy.deepcopy(snapshot.vehicle)
        self.cumulative = snapshot.cumulative
        self.boxes = copy.deepcopy(snapshot.boxes)


def _demand_of(segments):
    return {end: segments[end]['actual_current'] for end in ENDS}


def plan(scene, sheet):
    """对一张试验单（不超过六拍连续 RUN）找能覆盖整单的逐拍接线。

    查单不扣量、不推进场景。每拍继承前一拍车况与盒余量；只在能完成整张单
    的接法中挑选，默认推荐遵循专用盒优先的业务原则。返回逐拍明细、推荐接线
    所依据的接续能力，以及首拍全部可行接线及其接续能力，供班组改选。
    """
    if scene.boxes is None:
        reject('WINDING_BANK_REQUIRED')
    entries = sheet['entries']
    ticks = []
    failure = None
    working = scene.clone()

    def search(index):
        nonlocal failure
        if index == len(entries):
            return copy.deepcopy(ticks)
        entry, tick = entries[index], index + 1
        snapshot = working.clone()
        outcome = working.run(entry['payload'], tick)
        if outcome['bus']['Q'] < entry['min_thrust']:
            failure = 'THRUST_SHORTFALL'
            working.restore(snapshot)
            return None
        demand = _demand_of(outcome['segments'])
        prescribed = entry.get('wiring') is not None
        if prescribed:
            candidates = [check_prescribed(working.boxes, demand, entry['wiring'])]
        else:
            candidates = feasible(working.boxes, demand)
        if not candidates:
            failure = SHORTAGE
            working.restore(snapshot)
            return None
        for assignment in candidates:
            working.boxes = apply_draw(working.boxes, assignment, demand)
            ticks.append(dict(entry=entry['event_id'], tick=tick,
                              actual_thrust=outcome['bus']['Q'],
                              actual_current=demand, assignment=assignment,
                              balances={box['id']: box['remaining'] for box in working.boxes},
                              continuation=continuation(working.boxes)))
            answer = search(index + 1)
            if answer is not None:
                return answer
            ticks.pop()
            if prescribed:
                break
        working.restore(snapshot)
        return None

    chosen = search(0)
    if chosen is None:
        reject(failure or SHORTAGE)
    # 首拍全部可行接线与各自留下的接续能力（只看首拍，不预判后续拍）。
    first = entries[0]
    first_outcome = scene.clone().run(first['payload'], 1)
    first_demand = _demand_of(first_outcome['segments'])
    options = []
    for assignment in feasible(scene.boxes, first_demand):
        remaining = apply_draw(scene.boxes, assignment, first_demand)
        options.append({'wiring': {end: box_id for end, box_id in assignment},
                        'continuation': continuation(remaining)})
    recommended = {end: box_id for end, box_id in chosen[0]['assignment']}
    selected = next(option for option in options
                    if sorted(option['wiring'].items()) == sorted(recommended.items()))
    return dict(ok=True, scene_id=sheet['scene_id'], order_id=sheet['order_id'],
                ticks=chosen, recommended=recommended,
                recommendation_basis=selected['continuation'],
                first_tick_options=options)


def apply_order(scene, sheet):
    """按当前修订核定整单并逐拍配盒，返回供落库的逐拍结算明细。"""
    if scene.boxes is None:
        reject('WINDING_BANK_REQUIRED')
    details = []
    for index, entry in enumerate(sheet['entries']):
        tick = index + 1
        outcome = scene.run(entry['payload'], tick)
        if outcome['bus']['Q'] < entry['min_thrust']:
            reject('THRUST_SHORTFALL')
        demand = _demand_of(outcome['segments'])
        if entry.get('wiring') is not None:
            assignment = check_prescribed(scene.boxes, demand, entry['wiring'])
        else:
            candidates = feasible(scene.boxes, demand)
            if not candidates:
                reject(SHORTAGE)
            assignment = candidates[0]
        rows = ledger_rows(scene.boxes, demand, assignment)
        scene.boxes = apply_draw(scene.boxes, assignment, demand)
        details.append(dict(entry=entry, outcome=outcome, demand=demand,
                            assignment=assignment, winding_rows=rows))
    return details
