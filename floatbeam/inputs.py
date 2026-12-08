import json
import re
from fractions import Fraction

ENDS = ('A', 'B')
MODES = ('coil', 'drive', 'beam', 'sim')


class Rejected(Exception):
    pass


def reject(code):
    raise Rejected(code)


def fields(value, names):
    if not isinstance(value, dict) or set(value) != set(names):
        reject('INVALID_FIELDS')
    return value


def pair(value, validator):
    fields(value, ENDS)
    return {end: validator(value[end]) for end in ENDS}


def number(value, low, high, exclusive=False):
    if type(value) is int:
        numerator, denominator = value, 1
    elif isinstance(value, str) and re.fullmatch(r'-?[0-9]+/[0-9]+', value):
        left, right = value.lstrip('-').split('/')
        left, right = left.lstrip('0'), right.lstrip('0')
        if len(left) > 5 or len(right) > 5:
            reject('INVALID_NUMBER')
        numerator, denominator = int(left or '0'), int(right or '0')
        if value.startswith('-'):
            numerator = -numerator
    else:
        reject('INVALID_NUMBER')
    if abs(numerator) > 10000 or not 0 < denominator <= 10000:
        reject('INVALID_NUMBER')
    result = Fraction(numerator, denominator)
    if not low <= result <= high or (exclusive and result == high):
        reject('OUT_OF_RANGE')
    return result


def boolean(value):
    if type(value) is not bool:
        reject('INVALID_BOOLEAN')
    return value


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        reject('INVALID_INTEGER')
    return value


def identifier(value):
    if not isinstance(value, str) or not value.strip():
        reject('INVALID_ID')
    try:
        value.encode('utf-8')
    except UnicodeError:
        reject('INVALID_ID')
    return value


def parse(text):
    def unique(items):
        result = {}
        for key, value in items:
            if key in result:
                reject('DUPLICATE_KEY')
            result[key] = value
        return result

    def invalid(_):
        reject('INVALID_NUMBER')

    return json.loads(text, object_pairs_hook=unique, parse_float=invalid, parse_constant=invalid)


def encode(value):
    if isinstance(value, Fraction):
        return value.numerator if value.denominator == 1 else str(value)
    raise TypeError(type(value))


def dump(value):
    return json.dumps(value, default=encode, sort_keys=True, separators=(',', ':'))


def exact(value):
    return Fraction(value)


def bounded(low, high):
    return lambda value: number(value, low, high)


def dual(low, high):
    return lambda value: pair(value, bounded(low, high))


def checked(value, schema):
    fields(value, schema)
    return {key: validator(value[key]) for key, validator in schema.items()}


def profile(value):
    if not isinstance(value, dict) or not set(value) <= {str(i) for i in range(21)}:
        reject('INVALID_PROFILE')
    return {key: dual(-4, 4)(item) for key, item in value.items()}


COILS = {'I': dual(0, 8), 'H': dual(0, 16), 'hot': lambda value: pair(value, boolean)}
BEAMS = {'b': dual(-8, 8), 'r': dual(-4, 4), 'profile': profile}
X = bounded(0, 20)
V = bounded(0, 4)
FORCE = bounded(0, 8)
BIAS = {'a': bounded(-4, 4)}
TRACTION = {'D': bounded(0, 8), 'P': bounded(0, 32),
            'available': lambda value: pair(value, boolean)}
SEEDS = {'coil': COILS, 'beam': BEAMS, 'drive': {},
         'sim': {**COILS, **BEAMS, 'x': lambda value: number(value, 0, 20, True),
                 'v': V, 'W': FORCE, 'Q': FORCE}}


def action(value):
    if value not in ('RUN', 'HOLD', 'UNLOAD', 'VERIFY'):
        reject('INVALID_ACTION')
    return value


STEPS = {'coil': {'g': dual(-32, 32), 'L': dual(0, 8), 'U': dual(0, 8)},
         'beam': {'x': X, 'W': FORCE, 'Q': FORCE, **BIAS},
         'drive': {'x': X, 'v': V, **TRACTION},
         'sim': {'action': action, **BIAS, 'U': dual(0, 8), **TRACTION}}


def seed(value):
    fields(value, ('scene_id', 'event_id', 'expected_revision', 'rules_version', 'mode', 'state'))
    mode = value['mode']
    if mode not in MODES:
        reject('INVALID_MODE')
    state_value = value['state']
    bank_value = state_value.get('winding_bank')
    state_names = set(SEEDS[mode]) | ({'winding_bank'} if bank_value is not None else set())
    if not isinstance(state_value, dict) or set(state_value) != state_names:
        reject('INVALID_FIELDS')
    if mode != 'sim' and bank_value is not None:
        reject('INVALID_FIELDS')
    plain_state = {key: item for key, item in state_value.items() if key != 'winding_bank'}
    result = checked(value, {'scene_id': identifier, 'event_id': identifier,
                             'expected_revision': lambda v: integer(v, 0, 0),
                             'rules_version': lambda v: integer(v, 1, 1),
                             'mode': lambda v: v,
                             'state': lambda v: checked(plain_state, SEEDS[mode])})
    if bank_value is not None:
        from .winding_bank import parse_bank
        result['state']['winding_bank'] = parse_bank(bank_value)
    state = result['state']
    if mode in ('coil', 'sim'):
        for end in ENDS:
            heat, hot = state['H'][end], state['hot'][end]
            if (heat <= 4 and hot) or (heat >= 8 and not hot):
                reject('INVALID_HEAT_LOCK')
    return result


def event(mode, value):
    result = checked(value, {'scene_id': identifier, 'event_id': identifier,
                             'tick': lambda v: integer(v, 1, 256),
                             'expected_revision': lambda v: integer(v, 0, 256),
                             'payload': lambda v: checked(v, STEPS[mode])})
    payload = result['payload']
    if mode == 'sim' and payload['action'] != 'RUN' and (payload['D'] or any(payload['U'].values())):
        reject('STOP_REQUIRES_ZERO_REQUEST')
    return result


def sheet(value):
    """解析一张至多六拍的联合 RUN 试验单（查单/报单共用）。"""
    fields(value, ('scene_id', 'order_id', 'entries'))
    scene_id = identifier(value['scene_id'])
    order_id = identifier(value['order_id'])
    entries_value = value['entries']
    if not isinstance(entries_value, list) or not 1 <= len(entries_value) <= 6:
        reject('INVALID_FIELDS')
    entries, keys = [], set()
    for item in entries_value:
        if not isinstance(item, dict) or set(item) not in (
                {'event_id', 'payload', 'min_thrust'},
                {'event_id', 'payload', 'min_thrust', 'wiring'}):
            reject('INVALID_FIELDS')
        event_id = identifier(item['event_id'])
        if event_id in keys:
            reject('DUPLICATE_KEY')
        keys.add(event_id)
        payload = checked(item['payload'], STEPS['sim'])
        if payload['action'] != 'RUN':
            reject('INVALID_ACTION')
        min_thrust = number(item['min_thrust'], 0, 8)
        entry = dict(event_id=event_id, payload=payload, min_thrust=min_thrust)
        if 'wiring' in item:
            wiring = item['wiring']
            if not isinstance(wiring, dict) or not wiring \
                    or set(wiring) - set(ENDS) \
                    or any(not isinstance(box_id, str) or not box_id.strip()
                           for box_id in wiring.values()):
                reject('INVALID_ID')
            entry['wiring'] = dict(wiring)
        entries.append(entry)
    return dict(scene_id=scene_id, order_id=order_id, entries=entries)
