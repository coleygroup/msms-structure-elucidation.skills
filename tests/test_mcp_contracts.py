"""Resource controls, cache-only scoring and autonomous batch boundaries."""
from __future__ import annotations

import asyncio
import io
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from msms_structure_elucidation import cli, config, hostsetup, iceberg, prediction_cache, worker
from msms_structure_elucidation.mcp import backends, tasks
from msms_structure_elucidation.mcp.jobs import JobStore, write_json

SPECTRUM = '>compound x\n>parentmass 100\n>ionization [M+H]+\n>collision 20\n50 100\n'


class ResourceTests(unittest.TestCase):
    def test_incompatible_checkpoint_schema_is_an_environment_configuration_fault(self):
        from msms_structure_elucidation.mcp.admission import failure_signature
        self.assertEqual(failure_signature('GLACIER checkpoint expects 88 atom features, '
            'but this ms-pred checkout produces 85.'),'model_configuration')

    def test_cpu_routes_report_missing_interpreters_and_accept_path_executables(self):
        saved = {'_config_path':'/configuration.yaml','models':{'simulator':{'python':'/missing/python'}}}
        self.assertEqual(tasks.missing_assets('infer_formulas',saved),['models.simulator.python'])
        self.assertEqual(tasks.missing_assets('retrieve_atlas',saved),['models.simulator.python'])
        saved['models']['simulator']['python']='scientific-python'
        with patch.object(tasks.shutil,'which',return_value='/venv/bin/scientific-python'):
            self.assertEqual(tasks.missing_assets('retrieve_atlas',saved),[])

    def test_repeated_features_reuse_schema_and_changed_checkpoint_invalidates_it(self):
        worker._glacier_checkpoint_schema.cache_clear()
        load = Mock(return_value={'hyper_parameters':{'node_feats':88}})
        processor = Mock()
        processor.return_value.get_node_feats.return_value = 88
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules,{
                'torch':types.SimpleNamespace(load=load),
                'ms_pred.glacier.dataset':types.SimpleNamespace(TreeProcessor=processor)}):
            checkpoint = Path(tmp)/'model.ckpt'
            checkpoint.write_bytes(b'weights')
            worker._check_glacier_features(str(checkpoint))
            worker._check_glacier_features(str(checkpoint))
            self.assertEqual(load.call_count,1)
            # Actual native features are rechecked even when metadata is cached.
            processor.return_value.get_node_feats.return_value = 85
            with self.assertRaisesRegex(RuntimeError,'expects 88 atom features'):
                worker._check_glacier_features(str(checkpoint))
            checkpoint.write_bytes(b'different weights')
            load.return_value = {'hyper_parameters':{'node_feats':89}}
            with self.assertRaisesRegex(RuntimeError,'expects 89 atom features'):
                worker._check_glacier_features(str(checkpoint))
            self.assertEqual(load.call_count,2)

    def test_setup_imports_configured_native_entrypoint_and_reports_transitive_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)/'source'
            package = source/'src/ms_pred/glacier'
            package.mkdir(parents=True)
            (package.parent/'__init__.py').write_text('')
            (package/'__init__.py').write_text('')
            (package/'glacier_elucidation.py').write_text('import missing_validation_dependency\n')
            for name in ('msbuddy','rdkit'):
                (source/'src'/f'{name}.py').write_text('')
            problems = hostsetup.check_interpreters({'simulator':{'python':sys.executable,
                'ms_pred_src':str(source),'model':'glacier'}})
            self.assertTrue(any('missing_validation_dependency' in problem for problem in problems))

    def test_native_experimental_hash_headers_pass_preflight(self):
        from msms_structure_elucidation.spectrum import inspect_ms
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'native.ms'
            path.write_text('#compound unknown\n#parentmass 288.1225\n#ionization [M+H]+\n'
                '#instrumentation Orbitrap\n#free text comment\n>collision 30 eV\n91.0542 0.245\n')
            data = inspect_ms(path,'eV')
            self.assertEqual(data['parentmass'],288.1225)
            self.assertEqual(data['spectra'],{'30.0':[[91.0542,.245]]})
            self.assertEqual(data['metadata']['instrumentation'],'Orbitrap')

    def test_only_one_selected_execution_backend_is_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, 'Unsupported MCP backend'):
                backends.make_backend('pool', JobStore(Path(tmp)), {})

    def test_model_profiles_share_assets_and_keep_tuning_independent(self):
        saved = {'models': {'simulator': {'python': 'science', 'batch_size': 32,
            'num_gpu_workers': 2, 'glacier': {'batch_size': 128, 'gpu_workers_per_gpu': 1}}}}
        config.normalize_model_profiles(saved)
        simulator = saved['models']['simulator']
        self.assertNotIn('batch_size', simulator)
        self.assertEqual(simulator['python'], 'science')
        self.assertEqual(simulator['iceberg']['batch_size'], 32)
        self.assertEqual(simulator['glacier']['batch_size'], 128)
        config.overlay(saved, {'models': {'simulator': {'iceberg': {'gpu_workers_per_gpu': 4}}}})
        self.assertEqual(config.gpu_workers_per_gpu(simulator['iceberg']), 4)
        self.assertEqual(config.gpu_workers_per_gpu(simulator['glacier']), 1)

    def test_job_snapshot_retains_relative_asset_origin_and_accepted_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'original/config.yaml'
            source.parent.mkdir()
            source.write_text('models:\n  simulator:\n    gen_ckpt: weights/model.ckpt\n')
            saved = config.settings(str(source))
            snapshot = root / 'jobs/config.json'
            snapshot.parent.mkdir()
            write_json(snapshot, saved)
            loaded = config.settings(str(snapshot))
            self.assertEqual(loaded['_config_digest'], saved['_config_digest'])
            self.assertEqual(config.asset(loaded['models']['simulator']['gen_ckpt'], loaded),
                             str(source.parent / 'weights/model.ckpt'))

    def test_device_count_does_not_change_per_gpu_concurrency(self):
        saved = {'models': {'simulator': {'cuda_devices': '0,1,2,3', 'gpu_workers_per_gpu': 3,
                                         'glacier': {'gpu_workers_per_gpu': 1}}}}
        for devices in (None, '5', '5,6'):
            for model, count in (('iceberg', 3), ('glacier', 1)):
                with self.subTest(devices=devices, model=model):
                    options = tasks._simulator_options(saved, model, devices)
                    self.assertEqual(options['cuda_devices'], devices)
                    self.assertEqual(options['num_gpu_workers'], count)

    def test_legacy_total_and_new_per_gpu_overrides_remain_unambiguous(self):
        profile = {'cuda_devices': '0,1,2,3', 'gpu_workers_per_gpu': 2}
        config.overlay(profile, {'num_gpu_workers': 12})
        self.assertEqual(config.gpu_workers_per_gpu(profile, devices=profile['cuda_devices']), 3)
        config.overlay(profile, {'gpu_workers_per_gpu': 4})
        self.assertNotIn('num_gpu_workers', profile)
        self.assertEqual(config.gpu_workers_per_gpu(profile), 4)
        for value in (0, -1, True, 2.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                config.gpu_workers_per_gpu({'gpu_workers_per_gpu': value})

    def test_native_iceberg_receives_total_workers_only_at_invocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            native = types.ModuleType('ms_pred.iceberg.iceberg_elucidation')
            native.__file__ = str(root / 'iceberg_elucidation.py')
            package = types.ModuleType('ms_pred.iceberg')
            package.iceberg_elucidation = native
            manifest = root / 'prepared.json'
            write_json(manifest, {'rows': [{'spec': 'x', 'smiles': 'CCO'}]})
            captured = []
            def run(command, **kwargs):
                captured.append((command, kwargs['env']))
                folder = Path(command[command.index('--save-dir') + 1])
                (folder / 'preds.hdf5').touch()
                return types.SimpleNamespace(returncode=0)
            with patch.dict(sys.modules, {'ms_pred.iceberg': package}), \
                    patch.object(iceberg.subprocess, 'run', side_effect=run), \
                    patch.object(iceberg.tempfile, 'mkdtemp', return_value=str(root)):
                iceberg.run_prepared(manifest, {'gen_checkpoint': 'g', 'inten_checkpoint': 'i',
                    'batch_size': 128, 'num_cpu_workers': 4, 'num_gpu_workers': 3, 'cuda_devices': '2,5'})
            command, environment = captured[0]
            self.assertEqual(command[command.index('--num-gpu-workers') + 1], '6')
            self.assertEqual(environment['CUDA_VISIBLE_DEVICES'], '2,5')


class ScoringTests(unittest.TestCase):
    def test_summary_bounds_payload_without_hiding_full_scored_count(self):
        result = {'status': 'ranked', 'formula': 'C2H6O', 'rejected': [],
                  'candidates': [{'smiles': smiles, 'entropy_similarity': score} for smiles, score in
                                 [('CCO', .9), ('COC', .8), ('other', .7)]]}
        summary = tasks.summarize('score_candidates', result, {'top_k': 1})
        self.assertEqual(summary['scored_structures'], 3)
        self.assertEqual(len(summary['candidates']), 1)
        self.assertEqual(len(result['candidates']), 3)
        self.assertTrue(summary['scoring_only'])

    def test_cache_miss_cannot_start_predictions_and_restores_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            producer = Mock(side_effect=AssertionError('Scoring started a model'))
            def score(*args):
                prediction_cache.predictions(Path(tmp), {'model': 'test'}, ['CCO'], [20], producer)
            with patch.object(tasks, '_simulator_options', return_value={'prediction_cache': tmp}), \
                    patch.object(tasks, 'predict_and_score_candidates', side_effect=score), \
                    patch.dict(os.environ, {'MSMS_PREDICTION_CACHE_ONLY': 'previous'}):
                with self.assertRaisesRegex(RuntimeError, 'complete cached predictions'):
                    tasks.score_candidates({'model': 'iceberg'}, Path(tmp), {'_mcp_native_score': True}, '0', io.StringIO())
                self.assertEqual(os.environ['MSMS_PREDICTION_CACHE_ONLY'], 'previous')
            producer.assert_not_called()

    def test_cache_only_task_uses_cpu_scientific_interpreter(self):
        with patch.object(tasks, '_ms_pred_python', return_value='science-python'), \
                patch.object(tasks, '_scientific_call', return_value={}) as call:
            tasks.score_candidates({'model': 'iceberg'}, Path('/job'), {}, '3', io.StringIO())
        self.assertEqual(call.call_args.args[0][0], 'science-python')
        self.assertIn('--cache-only', call.call_args.args[0])
        self.assertEqual(tasks.KINDS['score_candidates'], 'cpu')
        self.assertEqual(tasks.KINDS['predict_and_score_candidates'], 'pipeline')

    def test_entropy_score_evaluates_every_experimental_energy(self):
        class Predicted:
            def __init__(self, score):
                self.entr_sim = Mock(return_value=score)
        predictions = {'20': Predicted(.8), '40': Predicted(.4)}
        alignment = [{'atlas_key': key, 'experimental_key': key} for key in predictions]
        self.assertAlmostEqual(worker._score({'20': 'a', '40': 'b'}, predictions, alignment, 100), .6)
        for key, experimental in (('20', 'a'), ('40', 'b')):
            predictions[key].entr_sim.assert_called_once_with(experimental, ignore_mass=99)


class RetrievalTests(unittest.TestCase):
    def test_glacier_atlas_tool_dispatches_selected_formulas(self):
        from msms_structure_elucidation.mcp import server
        from unittest.mock import AsyncMock

        with patch.dict(server._RUNTIME, {'config': {}}, clear=True), patch.object(server, '_require') as require, \
                patch.object(server, '_submit', new_callable=AsyncMock) as submit:
            asyncio.run(server.retrieve_atlas(None, 'eV', spectrum_ms=SPECTRUM,
                                             formulas=['C2H6O', 'CH2O2']))
        require.assert_called_once_with('retrieve_atlas', model='glacier')
        task, params, *_ = submit.call_args.args
        self.assertEqual(task, 'retrieve_atlas')
        self.assertEqual(params['model'], 'glacier')
        self.assertFalse(params.get('atlas_only', False))
        self.assertEqual(params['formulas'], ['C2H6O', 'CH2O2'])

    def test_atlas_uses_explicit_model_and_saved_config_without_cli_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'spectrum.ms').write_text(SPECTRUM)
            saved = {'_config_path': str(root / 'original.yaml'), 'mcp': {'prediction_group_size': 32}, 'models': {'simulator': {
                'model': 'glacier', 'python': sys.executable, 'instrument': 'Orbitrap'}}}
            def run(args):
                self.assertEqual(args.model, 'iceberg')
                self.assertFalse(args.mass_only)
                self.assertEqual(args.config, str(root / 'config.json'))
                out = Path(args.output_dir)
                out.mkdir(exist_ok=True)
                write_json(out / 'retrieval.json', {'status': 'ranked'})
                return 0
            with patch.object(cli, 'run', side_effect=run), \
                    patch.object(tasks.subprocess, 'run', side_effect=AssertionError('Spawned the CLI')):
                result = tasks.retrieve_atlas({'collision_unit': 'eV', 'formula': 'C2H6O', 'model': 'iceberg'},
                                              root, saved, None, io.StringIO())
            self.assertEqual(result['status'], 'ranked')
            with patch.object(cli, 'run', return_value=1), self.assertRaisesRegex(RuntimeError, 'failed'):
                tasks.retrieve_atlas({'collision_unit': 'eV'}, root, saved, None, io.StringIO())


class SshTransportTests(unittest.TestCase):
    def test_client_ssh_transport_is_noninteractive_and_bounded(self):
        entry = hostsetup.client_entry({'mode': 'remote', 'host': 'user@example',
            'repo': '/repo with spaces', 'python': '/venv/python',
            'ssh_options': ['ConnectTimeout=20', 'Port=2222']})
        command = [entry['command'], *entry['args']]
        self.assertEqual(command[:3], ['ssh', '-o', 'BatchMode=yes'])
        self.assertIn('ConnectTimeout=10', command)
        self.assertIn('ServerAliveInterval=30', command)
        self.assertIn('ServerAliveCountMax=3', command)
        self.assertEqual(command[-2], 'user@example')
        self.assertIn("cd '/repo with spaces'", command[-1])
        self.assertLess(command.index('ConnectTimeout=20'), command.index('ConnectTimeout=10'))

    def test_ssh_backend_error_explains_client_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, 'SSH is a transport'):
                backends.make_backend('ssh', JobStore(Path(tmp)), {})
        with self.assertRaisesRegex(ValueError, 'SSH destination'):
            hostsetup.client_entry({'mode': 'remote', 'host': '-oProxyCommand=bad', 'repo': '/repo'})


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'MCP extra is not installed')
class BatchTests(unittest.TestCase):
    def test_running_owner_cannot_dispatch_a_partially_published_batch(self):
        from msms_structure_elucidation.mcp import server, features
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            config = {'mcp': {'feature_pipeline': True, 'feature_async_publication': False}}
            backend = types.SimpleNamespace(core=types.SimpleNamespace(),store=store,config=config)
            controller = features.Controller(backend)
            self.addCleanup(controller.close)
            observed = []
            class PlanningObserved(Exception):
                pass
            def observe(rows, jobs):
                observed.append(len(jobs))
                raise PlanningObserved
            def pump():
                try:
                    controller.pump()
                except PlanningObserved:
                    pass
            backend.pump = pump
            original = store.set_launch
            def publish(*args, **kwargs):
                result = original(*args, **kwargs)
                pump()  # An independent owner may tick after any publication.
                return result
            runtime = {'store': store, 'config': config, 'backend': backend}
            first = {'feature_id':'one','spectrum_ms':SPECTRUM,'collision_unit':'eV'}
            with patch.dict(server._RUNTIME,runtime,clear=True), patch.object(server,'_require'), \
                    patch.object(server,'_model_identity',return_value={}), \
                    patch.object(controller,'_prepare',side_effect=observe), \
                    patch.object(controller,'_reconcile_preparation'), patch.object(store,'set_launch',side_effect=publish):
                async def submit():
                    return await asyncio.wait_for(server.elucidate_spectra(
                        [first,{**first,'feature_id':'two'}]),timeout=10)
                result = asyncio.run(submit())
            self.assertEqual(len(result['accepted']),2)
            self.assertEqual(observed,[2])

    def test_invalid_later_feature_publishes_no_jobs(self):
        from msms_structure_elucidation.mcp import server
        from mcp.server.mcpserver.exceptions import ToolError
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            runtime = {'store': store, 'config': {'mcp': {'feature_pipeline': True}},
                       'backend': types.SimpleNamespace(pump=Mock())}
            first = {'feature_id': 'one', 'spectrum_ms': SPECTRUM, 'collision_unit': 'eV'}
            for invalid in ({'ppm': float('nan')}, {'top_k': 1.5}, {'elements': 'CH123'},
                            {'formulas': 'C2H6O'}, {'formula': 'invalid'}, {'unknown_option': 1}):
                with self.subTest(invalid=invalid), patch.dict(server._RUNTIME, runtime, clear=True), \
                        patch.object(server, '_require'), patch.object(server, '_model_identity', return_value={}):
                    async def submit():
                        await asyncio.wait_for(server.elucidate_spectra(
                            [first, {**first, 'feature_id': 'two', **invalid}]), timeout=10)
                    with self.assertRaises(ToolError):
                        asyncio.run(submit())
                    self.assertEqual(store.list(), [])

    def test_bulk_status_does_not_read_large_finished_results(self):
        from msms_structure_elucidation.mcp import server
        with tempfile.TemporaryDirectory() as tmp:
            store = JobStore(Path(tmp))
            job, _ = store.create('elucidate_feature', {'feature_id': 'one'}, kind='pipeline')
            store.set_status(job, 'done')
            runtime = {'store': store, 'backend': types.SimpleNamespace(poll=store.status)}
            with patch.dict(server._RUNTIME, runtime, clear=True), \
                    patch.object(store, 'result', side_effect=AssertionError('Loaded scientific payload')):
                async def status():
                    return await asyncio.wait_for(server.get_jobs([job, job]), timeout=10)
                result = asyncio.run(status())
            self.assertEqual(result['counts'], {'done': 1})
            self.assertTrue(result['terminal'])
            self.assertEqual(result['jobs'][0]['feature_id'], 'one')
            self.assertIn('result_path', result['jobs'][0])


if __name__ == '__main__':
    unittest.main()
