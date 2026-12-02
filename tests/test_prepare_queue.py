"""Check batch queue preparation without scientific runtimes or network access."""
from __future__ import annotations

import csv
import importlib.util
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / '.agents/skills/msms-structure-elucidation-skills/scripts/prepare_queue.py'
SPECTRUM = ('>compound unknown\n>parentmass 100\n>ionization [M+H]+\n'
            '>stepped_collision_energies 20 40 60\n>collision 40\n50 100\n')


class PrepareQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.spectrum = self.root / 'unknown.ms'
        self.spectrum.write_text(SPECTRUM)
        self.output = self.root / 'queue.json'

    def run_script(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *map(str, args),
            '--model', 'glacier', '--output', str(self.output)], capture_output=True, text=True)

    def manifest(self, rows):
        path = self.root / 'manifest.csv'
        with path.open('w', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=['feature_id', 'ms_path', 'status',
                                                       'collision_unit', 'formula', 'formulas'])
            writer.writeheader()
            writer.writerows(rows)
        return path

    def test_manifest_embeds_spectrum_and_accounts_for_nonready_features(self):
        manifest = self.manifest([
            {'feature_id': 'one', 'ms_path': 'unknown.ms', 'collision_unit': 'NCE',
             'status': 'ready', 'formulas': '["C5H9NO", "C4H9N3"]'},
            {'feature_id': 'two', 'status': 'needs_energy'},
            {'feature_id': 'three', 'status': 'in_source_fragment'}])
        result = self.run_script('--manifest', manifest, '--search', 'buddy_top3')
        self.assertEqual(result.returncode, 0, result.stderr)
        queue = json.loads(self.output.read_text())
        self.assertEqual(queue['counts'], {'requested': 3, 'ready': 1, 'not_ready': 2})
        feature, = queue['submission']['features']
        self.assertEqual(feature['spectrum_ms'], SPECTRUM)
        self.assertEqual(feature['collision_unit'], 'NCE')
        self.assertEqual(feature['formulas'], ['C5H9NO', 'C4H9N3'])
        self.assertEqual(queue['inventory'][0]['input_sha256'],
                         hashlib.sha256(self.spectrum.read_bytes()).hexdigest())
        self.assertEqual([row['feature_id'] for row in queue['inventory']], ['one', 'two', 'three'])

    def test_mass_payload_and_queue_overwrite_protection(self):
        args = ('--input', self.spectrum, '--search', 'mass', '--collision-unit', 'eV',
                '--ppm', '5', '--elements', 'CHNO')
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = self.output.read_bytes()
        payload = json.loads(saved)['submission']
        self.assertEqual((payload['model'], payload['search']), ('glacier', 'mass'))
        self.assertEqual(payload['features'][0]['ppm'], 5)
        self.assertEqual(payload['features'][0]['elements'], 'CHNO')
        self.assertNotIn('formula', payload['features'][0])
        self.assertNotEqual(self.run_script(*args).returncode, 0)
        self.assertEqual(self.output.read_bytes(), saved)

    def test_invalid_inputs_publish_no_queue(self):
        for rows, message in [
            ([{'feature_id': 'same', 'ms_path': 'unknown.ms', 'collision_unit': 'eV'},
              {'feature_id': 'same', 'status': 'needs_energy'}], 'distinct'),
            ([{'feature_id': 'one', 'ms_path': 'unknown.ms'}], 'verified collision_unit'),
            ([{'feature_id': 'one'}], 'no ms_path'),
            ([{'feature_id': 'one', 'ms_path': 'missing.ms', 'collision_unit': 'eV'}], 'No such file')]:
            with self.subTest(message=message):
                result = self.run_script('--manifest', self.manifest(rows), '--search', 'buddy_top3')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.output.exists())

    def test_explicit_formulas_conflict_with_mass_route(self):
        manifest = self.manifest([{'feature_id': 'one', 'ms_path': 'unknown.ms',
                                  'collision_unit': 'eV', 'formula': 'C5H9NO'}])
        result = self.run_script('--manifest', manifest, '--search', 'mass')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('must not supply explicit formulas', result.stderr)
        self.assertFalse(self.output.exists())

    def test_all_held_inputs_remain_accounted_without_submission_work(self):
        manifest = self.manifest([{'feature_id': 'one', 'status': 'needs_energy'}])
        result = self.run_script('--manifest', manifest, '--search', 'buddy_top3')
        self.assertEqual(result.returncode, 0, result.stderr)
        queue = json.loads(self.output.read_text())
        self.assertEqual(queue['submission']['features'], [])
        self.assertEqual(queue['counts'], {'requested': 1, 'ready': 0, 'not_ready': 1})

    @unittest.skipUnless(importlib.util.find_spec('mcp'), 'MCP extra is not installed')
    def test_saved_glacier_atlas_payload_enters_backend_queue_without_running_scientific_stages(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from msms_structure_elucidation.mcp import server
        from msms_structure_elucidation.mcp.jobs import JobStore

        manifest = self.manifest([
            {'feature_id': key, 'ms_path': 'unknown.ms', 'collision_unit': 'NCE'}
            for key in ('one', 'two')])
        result = self.run_script('--manifest', manifest, '--search', 'buddy_top3')
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(self.output.read_text())['submission']
        store = JobStore(self.root / 'jobs')
        backend = SimpleNamespace(pump=Mock())
        runtime = {'config': {'mcp': {'feature_pipeline': True}}, 'store': store, 'backend': backend}
        with patch.dict(server._RUNTIME, runtime, clear=True), \
                patch.object(server, '_require') as require, \
                patch.object(server, '_model_identity', return_value={'model': 'glacier'}):
            async def submit():
                return await asyncio.wait_for(server.elucidate_spectra(**payload), timeout=10)
            receipt = asyncio.run(submit())
        self.assertEqual([row['feature_id'] for row in receipt['accepted']], ['one', 'two'])
        require.assert_called_once_with('search_pubchem_formulas', model='glacier', fresh_predictions=False)
        backend.pump.assert_called_once_with()
        for accepted in receipt['accepted']:
            job = accepted['job_id']
            self.assertEqual(store.status(job)['state'], 'queued')
            request = store.request(job)
            self.assertEqual(request['task'], 'elucidate_feature')
            self.assertFalse(request['params'].get('fresh_predictions', False))
            self.assertEqual((store.path(job) / 'spectrum.ms').read_text(), SPECTRUM)


if __name__ == '__main__':
    unittest.main()
