from pathlib import Path
from .audit import audit
from .inputs import parse


FIXTURES = Path(__file__).resolve().parent.parent / 'fixtures' / 'cases.json'


def cases():
    return parse(FIXTURES.read_text(encoding='utf-8'))


def demo(store):
    result = {}
    for name, fixture in cases().items():
        seed = fixture['seed']
        store.seed(seed)
        receipts = [store.step(seed['mode'], event) for event in fixture['steps']]
        result[name] = {'receipts': receipts, 'audit': audit(store, seed['scene_id'])}
    return {'ok': all(case['audit']['ok'] for case in result.values()), 'cases': result}
