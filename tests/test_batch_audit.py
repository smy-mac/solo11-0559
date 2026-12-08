import copy
import json
import shutil
import threading
import unittest
from contextlib import redirect_stdout
from fractions import Fraction
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from floatbeam import audit, beam as beam_module, coil as coil_module, drive as drive_module
from floatbeam import inputs, sim as sim_module, store
from floatbeam.demo import cases
from floatbeam.__main__ import main

IDS = ('field-jia', 'field-yi', 'field-bing', 'field-ding')


def build_four(path, *, wal=False):
    """Create the four overlap-derived fields described in the batch brief.

    甲 is the untouched overlap run with fresh scene/event ids.
    乙 only adds a -2 B offset on profile cell 11 in its seed (reached at beat 2).
    丙 only raises the first-beat requested P from 24 to 25 (the bus still
    draws/caps at 24 W).
    丁 only makes the first beat's B segment unavailable.
    All four submit the identical original overlap sheet for beat 2.
    """
    fixture = cases()['overlap']
    db = store.Store(path)
    db.init()
    if wal:
        mode = db.db.execute('PRAGMA journal_mode=WAL').fetchone()[0]
        assert mode == 'wal', mode

    def make(tag, seed_mut=None, first_mut=None):
        seed = copy.deepcopy(fixture['seed'])
        seed['scene_id'] = f'field-{tag}'
        seed['event_id'] = f'seed-{tag}'
        if seed_mut is not None:
            seed_mut(seed)
        first = copy.deepcopy(fixture['steps'][0])
        first['scene_id'] = f'field-{tag}'
        first['event_id'] = f'event-1-{tag}'
        second = copy.deepcopy(fixture['steps'][1])
        second['scene_id'] = f'field-{tag}'
        second['event_id'] = f'event-2-{tag}'
        if first_mut is not None:
            first_mut(first)
        db.seed(seed)
        db.step('sim', first)
        db.step('sim', second)
        return first, second

    make('jia')
    make('yi', seed_mut=lambda seed: seed['state'].__setitem__(
        'profile', {'11': {'A': 0, 'B': -2}}))
    make('bing', first_mut=lambda event: event['payload'].__setitem__('P', 25))
    make('ding', first_mut=lambda event: event['payload']['available'].__setitem__('B', False))
    return db


def fraction(value):
    return Fraction(value)


class BatchAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'four.sqlite'
        self.db = build_four(self.path)
        self.addCleanup(self.db.db.close)

    def cli(self, *args, expected_code=0):
        output = StringIO()
        with redirect_stdout(output):
            code = main(['--db', str(self.path), *args])
        self.assertEqual(code, expected_code, output.getvalue())
        return json.loads(output.getvalue())

    def test_premise_numbers_and_identical_second_sheet(self):
        fixture_payload = cases()['overlap']['steps'][1]['payload']
        for sid in IDS:
            shown = self.db.show(sid, 2)
            self.assertEqual(shown['event']['payload'], fixture_payload, sid)

        jia1 = self.db.show('field-jia', 1)['receipt']
        jia2 = self.db.show('field-jia', 2)['receipt']
        self.assertEqual(fraction(jia1['evidence']['beam_ledger']['A']['L']), 4)
        self.assertEqual(fraction(jia2['evidence']['beam_ledger']['B']['L']), 7)
        self.assertEqual(fraction(jia2['evidence']['beam_ledger']['B']['g']), Fraction(5, 2))

        yi2 = self.db.show('field-yi', 2)['receipt']
        self.assertEqual(fraction(yi2['evidence']['beam_ledger']['B']['g']), Fraction(1, 2))
        self.assertTrue(yi2['evidence']['beam_ledger']['B']['contact'])
        self.assertEqual(fraction(yi2['evidence']['segments']['B']['actual_thrust']), 0)
        self.assertEqual(fraction(yi2['evidence']['bus']['main']['Q']), 0)
        self.assertEqual(yi2['snapshot']['vehicle']['state'], 'LATCHED')
        self.assertIn('CONTACT', yi2['reasons'])

        bing1 = self.db.show('field-bing', 1)
        self.assertEqual(bing1['event']['payload']['P'], 25)
        self.assertEqual(bing1['receipt']['evidence']['bus']['main']['P'], 25)
        self.assertEqual(fraction(bing1['receipt']['evidence']['bus']['main']['power']), 24)
        bing2 = self.db.show('field-bing', 2)['receipt']
        self.assertEqual(fraction(bing2['evidence']['beam_ledger']['B']['L']), 7)

        ding1 = self.db.show('field-ding', 1)['receipt']
        ding2 = self.db.show('field-ding', 2)['receipt']
        self.assertEqual(fraction(ding1['evidence']['bus']['main']['Q']), 3)
        self.assertEqual(fraction(ding2['evidence']['beam_ledger']['B']['L']), Fraction(11, 2))

    def test_batch_shares_settlements_and_matches_single_audit(self):
        counts = {'sim': 0, 'beam': 0, 'coil': 0, 'drive': 0}
        sim_ticks = []
        real_sim = sim_module.step
        real_beam = beam_module.step
        real_coil = coil_module.step
        real_drive = drive_module.step

        def sim_wrapper(*args, **kwargs):
            counts['sim'] += 1
            sim_ticks.append(args[5] if len(args) > 5 else kwargs.get('tick'))
            return real_sim(*args, **kwargs)

        def beam_wrapper(*args, **kwargs):
            counts['beam'] += 1
            return real_beam(*args, **kwargs)

        def coil_wrapper(*args, **kwargs):
            counts['coil'] += 1
            return real_coil(*args, **kwargs)

        def drive_wrapper(*args, **kwargs):
            counts['drive'] += 1
            return real_drive(*args, **kwargs)

        sim_module.step = sim_wrapper
        beam_module.step = beam_wrapper
        coil_module.step = coil_wrapper
        drive_module.step = drive_wrapper
        try:
            result = audit.batch_audit(self.db, IDS)
        finally:
            sim_module.step = real_sim
            beam_module.step = real_beam
            coil_module.step = real_coil
            drive_module.step = real_drive

        self.assertTrue(result['ok'], result)
        self.assertEqual(result['policy'], audit.POLICY_PIN)
        self.assertEqual(result['covered_revisions'], {sid: 2 for sid in IDS})
        # Two beats x four scenes = eight beat entries; 甲/乙 share beat 1 and
        # 甲/丙 share beat 2, so only six real joint settlements run: three on
        # beat 1 and three on beat 2.
        self.assertEqual(sorted(sim_ticks), [1, 1, 1, 2, 2, 2])
        self.assertEqual(result['settlements'],
                         {'joint_calls': 6, 'settle_entries': 8, 'shared_hits': 2})
        # Every real settlement runs the full chain once; recomputing the
        # shared beats elsewhere would inflate these entry counts.
        self.assertEqual(counts, {'sim': 6, 'beam': 6, 'coil': 6, 'drive': 6})

        for sid in IDS:
            single = audit.audit(self.db, sid)
            self.assertEqual(result['results'][sid], single, sid)
            self.assertTrue(result['results'][sid]['ok'], sid)

        cli_result = self.cli('audit', '--scenes', ','.join(IDS))
        self.assertTrue(cli_result['ok'], cli_result)
        self.assertEqual(cli_result['covered_revisions'], {sid: 2 for sid in IDS})
        self.assertEqual(cli_result['settlements']['joint_calls'], 6)
        repeat_cli = self.cli(
            'audit', *[arg for sid in IDS for arg in ('--scene', sid)])
        self.assertTrue(repeat_cli['batch'], repeat_cli)
        self.assertTrue(repeat_cli['ok'])
        self.assertEqual(repeat_cli['covered_revisions'], {sid: 2 for sid in IDS})
        single_cli = self.cli('audit', '--scene', 'field-jia')
        self.assertNotIn('batch', single_cli)
        self.assertTrue(single_cli['ok'])
        self.assertEqual(single_cli['revision'], 2)

    def test_unknown_scene_is_reported_but_others_still_checked(self):
        result = audit.batch_audit(self.db, ('field-jia', 'ghost', 'field-yi'))
        self.assertFalse(result['ok'])
        self.assertTrue(result['results']['field-jia']['ok'])
        self.assertTrue(result['results']['field-yi']['ok'])
        missing = result['results']['ghost']
        self.assertFalse(missing['ok'])
        self.assertEqual(missing['reason'], 'UNKNOWN_SCENE')
        self.assertEqual(set(result['covered_revisions']), {'field-jia', 'field-yi'})

    def test_tampered_copy_reports_bing_B_L_and_show_keeps_six(self):
        clean = audit.batch_audit(self.db, IDS)
        self.assertTrue(clean['ok'], clean)
        self.db.db.close()

        copy_path = Path(self.temp.name) / 'tampered.sqlite'
        shutil.copy2(self.path, copy_path)
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.exists():
                shutil.copy2(sidecar, Path(str(copy_path) + suffix))

        writer = store.Store(copy_path)
        row = writer.db.execute(
            "SELECT data FROM beam_ledger WHERE scene_id=? AND tick=2 AND entity='B'",
            ('field-bing',)).fetchone()
        ledger_b = json.loads(row['data'])
        self.assertEqual(fraction(ledger_b['L']), 7)
        ledger_b['L'] = 6
        writer.db.execute(
            'UPDATE beam_ledger SET data=? WHERE scene_id=? AND tick=2 AND entity=?',
            (inputs.dump(ledger_b), 'field-bing', 'B'))
        writer.db.close()

        reader = store.Store(copy_path, read_only=True)
        try:
            result = audit.batch_audit(reader, IDS)
        finally:
            reader.db.close()
        self.assertFalse(result['ok'])
        self.assertTrue(result['results']['field-jia']['ok'])
        self.assertTrue(result['results']['field-yi']['ok'])
        self.assertTrue(result['results']['field-ding']['ok'])
        self.assertEqual(result['results']['field-bing'], dict(
            ok=False, scene_id='field-bing', revision=2, tick=2,
            object='beam_ledger', field='B.L'))

        # The CLI entry on the copy exits 5 and names the same first difference.
        output = StringIO()
        with redirect_stdout(output):
            code = main(['--db', str(copy_path), 'audit',
                         '--scenes', ','.join(IDS)])
        self.assertEqual(code, 5)
        cli_result = json.loads(output.getvalue())
        self.assertFalse(cli_result['ok'])
        self.assertEqual(cli_result['results']['field-bing']['field'], 'B.L')
        for sid in ('field-jia', 'field-yi', 'field-ding'):
            self.assertTrue(cli_result['results'][sid]['ok'], sid)

        # show after the batch: the altered ledger value is still on the account,
        # while the untouched receipt still carries the recomputed value 7.
        shown = self.cli_on(copy_path, 'show', '--scene', 'field-bing', '--tick', '2')
        self.assertEqual(shown['records']['beam_ledger']['B']['L'], 6)
        self.assertEqual(shown['receipt']['evidence']['beam_ledger']['B']['L'], 7)

    def cli_on(self, db_path, *args, expected_code=0):
        output = StringIO()
        with redirect_stdout(output):
            code = main(['--db', str(db_path), *args])
        self.assertEqual(code, expected_code, output.getvalue())
        return json.loads(output.getvalue())

    def test_wal_interleaved_commit_is_pinned_to_revision_two(self):
        wal_path = Path(self.temp.name) / 'wal-four.sqlite'
        wal_db = build_four(wal_path, wal=True)
        wal_db.db.close()

        jia_third = copy.deepcopy(cases()['overlap']['steps'][1])
        jia_third['scene_id'] = 'field-jia'
        jia_third['event_id'] = 'event-3-jia'
        jia_third['tick'] = 3
        jia_third['expected_revision'] = 2

        evidence_ready = threading.Event()
        release_batch = threading.Event()
        box = {}

        def on_evidence(bundles):
            box['pinned_scenes'] = list(bundles)
            evidence_ready.set()
            if not release_batch.wait(30):
                box['hook_timeout'] = True

        def run_batch():
            try:
                with store.Store(wal_path) as reader:
                    box['result'] = audit.batch_audit(
                        reader, IDS, on_evidence=on_evidence)
            except BaseException as exc:  # surfaced on the main thread below
                box['error'] = repr(exc)

        worker = threading.Thread(target=run_batch)
        worker.start()
        try:
            self.assertTrue(evidence_ready.wait(30), 'evidence hook never fired')
            # A second connection formally completes 甲 beat 3 while the batch
            # has pinned its evidence and has not produced results.
            with store.Store(wal_path) as writer:
                receipt = writer.step('sim', jia_third)
                self.assertEqual((receipt['tick'], receipt['revision']), (3, 3))
            with store.Store(wal_path) as checker:
                self.assertEqual(checker.show('field-jia')['revision'], 3)
        finally:
            release_batch.set()
        worker.join(30)
        self.assertFalse(worker.is_alive(), 'batch worker did not finish')
        self.assertNotIn('error', box)
        self.assertNotIn('hook_timeout', box)
        self.assertEqual(box['pinned_scenes'], list(IDS))

        first = box['result']
        # The receipt is serializable by the local audit entry (Fractions inside).
        encoded = inputs.dump(first)
        self.assertIn('"policy":"pin-evidence"', encoded)
        self.assertTrue(first['ok'], first)
        self.assertEqual(first['covered_revisions'], {sid: 2 for sid in IDS})
        jia_first = first['results']['field-jia']
        self.assertTrue(jia_first['ok'])
        self.assertEqual((jia_first['revision'], jia_first['tick'],
                         jia_first['checked_ticks']), (2, 2, 3))
        # Revision 3 must never be paired with a beat-2-only pass conclusion.
        self.assertEqual(jia_first['cumulative_energy'], 48)

        with store.Store(wal_path) as verifier:
            self.assertEqual(verifier.show('field-jia')['revision'], 3)

        # With the writer now stationary, a fresh batch covers 甲 revision 3 and
        # actually checks beat 3; the other fields remain at their revision 2.
        with store.Store(wal_path) as next_reader:
            second = audit.batch_audit(next_reader, IDS)
        self.assertTrue(second['ok'], second)
        self.assertEqual(second['covered_revisions']['field-jia'], 3)
        jia_second = second['results']['field-jia']
        self.assertTrue(jia_second['ok'])
        self.assertEqual((jia_second['revision'], jia_second['tick'],
                          jia_second['checked_ticks']), (3, 3, 4))
        self.assertEqual(jia_second['cumulative_energy'], 72)
        for sid in ('field-yi', 'field-bing', 'field-ding'):
            self.assertEqual(second['covered_revisions'][sid], 2)
            self.assertTrue(second['results'][sid]['ok'])


if __name__ == '__main__':
    unittest.main()
