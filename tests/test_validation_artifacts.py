"""Execution receipts must include complete candidate accounting and exclude raw model scratch."""
import hashlib
import importlib.util
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class ValidationArtifactTests(unittest.TestCase):
    def test_collection_retains_candidate_manifest_and_verifiable_final_evidence(self):
        script = Path(__file__).resolve().parents[1]/'scripts/collect_validation_artifacts.py'
        spec = importlib.util.spec_from_file_location('validation_collector',script)
        collector = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(collector)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'jobs'
            entries = {'feature/result.json':'{"status":"ranked"}',
                'feature/retrieval/pubchem_candidates/C2H6O.json':'{"candidate_smiles":["CCO","COC"]}',
                'gpu/gpu-metrics.json':'{"available":true}',
                'gpu/native_outputs/preds.hdf5':'raw model output',
                'gpu/gpu-prepared.json':'large native entries',
                'feature/retrieval/viewer_structures.json':'{}'}
            for filename,content in entries.items():
                path = root/filename
                path.parent.mkdir(parents=True,exist_ok=True)
                path.write_text(content)
            archive = Path(tmp)/'evidence.tar.gz'
            with patch.object(sys,'argv',[str(script),'--job-root',str(root),'--output',str(archive)]):
                collector.main()
            with tarfile.open(archive) as handle:
                names = handle.getnames()
                self.assertIn('feature/retrieval/pubchem_candidates/C2H6O.json',names)
                self.assertIn('gpu/gpu-metrics.json',names)
                self.assertNotIn('gpu/native_outputs/preds.hdf5',names)
                self.assertNotIn('gpu/gpu-prepared.json',names)
                manifest = json.loads(archive.with_suffix('.gz.manifest.json').read_text())
                self.assertEqual(set(names),set(manifest))
                for name in names:
                    self.assertEqual(hashlib.sha256(handle.extractfile(name).read()).hexdigest(),
                                     manifest[name]['sha256'])

    def test_live_heartbeat_hash_matches_the_archived_snapshot(self):
        script = Path(__file__).resolve().parents[1]/'scripts/collect_validation_artifacts.py'
        spec = importlib.util.spec_from_file_location('validation_collector',script)
        collector = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(collector)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'jobs';root.mkdir()
            heartbeat = root/'feature-service.json';heartbeat.write_bytes(b'{"tick":1}')
            original = Path.read_bytes
            def read_and_advance(path):
                data = original(path)
                if path == heartbeat:
                    path.write_bytes(b'{"tick":222}')
                return data
            archive = Path(tmp)/'evidence.tar.gz'
            with patch.object(sys,'argv',[str(script),'--job-root',str(root),'--output',str(archive)]), \
                    patch.object(Path,'read_bytes',read_and_advance):
                collector.main()
            manifest = json.loads(archive.with_suffix('.gz.manifest.json').read_text())
            with tarfile.open(archive) as handle:
                data = handle.extractfile('feature-service.json').read()
            self.assertEqual(data,b'{"tick":1}')
            self.assertEqual(manifest['feature-service.json'],
                {'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()})


if __name__=='__main__':
    unittest.main()
