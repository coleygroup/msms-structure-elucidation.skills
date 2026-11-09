"""Unattended CUDA recovery preserves requests and learns only successful limits."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msms_structure_elucidation.mcp.pipeline import _inference_worker


class RecoveryTests(unittest.TestCase):
    def fixture(self, root):
        prepared = root / 'prepared.json'
        prepared.write_text(json.dumps({'entries': [['CCO', 'candidate', 20]],
                                       'options': {'batch_size': 128}}))
        return {'python': 'science', 'ms_pred_dir': 'native', 'prepared': str(prepared),
                'weights': {'checkpoint': 'frozen-weight-hash'}, 'native_source': 'native-hash'}, {
            'model': 'glacier', 'batch_size': 128, 'num_gpu_workers': 1, 'smiles': [],
            'energies': [20], 'checkpoint': 'checkpoint', 'cuda_devices': '0'}

    def test_cuda_oom_restarts_process_without_mutating_preparation_and_learns_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            params, arguments = self.fixture(root)
            original = Path(params['prepared']).read_bytes()
            folder = root / 'job-one'
            folder.mkdir()
            seen = []
            def execute(*args, **kwargs):
                request = json.loads(kwargs['model_request'].read_text())
                seen.append(request)
                if request['arguments']['batch_size'] == 128:
                    raise RuntimeError('merge_sort: cudaErrorMemoryAllocation: out of memory')
                self.assertEqual(json.loads(Path(request['prepared']).read_text())['options']['batch_size'], 64)
                return {'save_dir': str(folder / 'native_outputs')}
            with patch('msms_structure_elucidation.mcp.metrics.sample', return_value=[
                    {'name': 'test-GPU', 'memory_total_mib': 8192}]), \
                    patch('msms_structure_elucidation.cli.worker', side_effect=execute) as worker:
                result, _ = _inference_worker(params, arguments, folder, '0', io.StringIO(), {})
                self.assertEqual(worker.call_count, 2)
                receipt = result['inference_execution']
                self.assertEqual(receipt['effective_batch_size'], 64)
                self.assertEqual([a['state'] for a in receipt['attempts']], ['failed', 'done'])
                self.assertEqual(Path(params['prepared']).read_bytes(), original)
                self.assertEqual(arguments['batch_size'], 128)
                self.assertEqual(json.loads((folder / 'model.json').read_text())['arguments']['batch_size'], 128)
                folder = root / 'job-two'
                folder.mkdir()
                worker.reset_mock()
                result, _ = _inference_worker(params, arguments, folder, '0', io.StringIO(), {})
                self.assertEqual(worker.call_count, 1)
                self.assertEqual(result['inference_execution']['effective_batch_size'], 64)
                # Explicitly disabled recovery also disables learned caps for fixed-batch experiments.
                folder = root / 'job-fixed'
                folder.mkdir()
                worker.side_effect = None
                worker.return_value = {'save_dir': 'complete'}
                result, path = _inference_worker(params, arguments, folder, '0', io.StringIO(),
                                                  {'gpu_oom_retries': 0})
                self.assertEqual(json.loads(path.read_text())['arguments']['batch_size'], 128)

    def test_non_cuda_failures_are_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            params, arguments = self.fixture(root)
            folder = root / 'job'
            folder.mkdir()
            with patch('msms_structure_elucidation.mcp.metrics.sample', return_value=[]), \
                    patch('msms_structure_elucidation.cli.worker', side_effect=RuntimeError('invalid checkpoint')) as run:
                with self.assertRaisesRegex(RuntimeError, 'invalid checkpoint'):
                    _inference_worker(params, arguments, folder, '0', io.StringIO(), {})
                self.assertEqual(run.call_count, 1)
                receipt = json.loads((folder / 'inference-attempts.json').read_text())
                self.assertFalse(receipt['attempts'][0]['cuda_oom'])

    def test_repeated_oom_is_bounded_and_does_not_claim_a_safe_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            params, arguments = self.fixture(root)
            folder = root / 'job'
            folder.mkdir()
            with patch('msms_structure_elucidation.mcp.metrics.sample', return_value=[
                    {'name': 'test-GPU', 'memory_total_mib': 8192}]), \
                    patch('msms_structure_elucidation.cli.worker', side_effect=RuntimeError('CUDA out of memory')) as run:
                with self.assertRaisesRegex(RuntimeError, 'CUDA out of memory'):
                    _inference_worker(params, arguments, folder, '0', io.StringIO(), {'gpu_oom_retries': 1})
                self.assertEqual(run.call_count, 2)
                receipt = json.loads((folder / 'inference-attempts.json').read_text())
                self.assertEqual([a['batch_size'] for a in receipt['attempts']], [128, 64])
                self.assertFalse((root / 'gpu-batch-limits.json').exists())

    def test_batch_one_and_cpu_memory_failures_stop_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            params, arguments = self.fixture(root)
            arguments['batch_size'] = 1
            for message, devices in [('CUDA out of memory', '0'), ('CPU out of memory', None)]:
                folder = root / ('gpu' if devices else 'cpu')
                folder.mkdir()
                with patch('msms_structure_elucidation.mcp.metrics.sample', return_value=[]), \
                        patch('msms_structure_elucidation.cli.worker', side_effect=RuntimeError(message)) as run:
                    with self.assertRaisesRegex(RuntimeError, message):
                        _inference_worker(params, arguments, folder, devices, io.StringIO(), {})
                    self.assertEqual(run.call_count, 1)


if __name__ == '__main__':
    unittest.main()
