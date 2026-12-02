import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from msms_structure_elucidation import cli
from msms_structure_elucidation.atlas import download_mgf
from msms_structure_elucidation.atlas import AtlasNoEntry
from msms_structure_elucidation.spectrum import inspect_ms
from msms_structure_elucidation import config as config_module

# Tests must not pick up the host settings written by `setup` in configs/local.yaml.
config_module.LOCAL_CONFIG = Path(tempfile.gettempdir()) / 'msms-tests-no-local-config.yaml'


class WorkflowTests(unittest.TestCase):
    def test_prepared_atlas_defers_entropy_ranking_without_requiring_model_weights(self):
        from msms_structure_elucidation import preparation
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spectrum = root/'unknown.ms'
            spectrum.write_text('>parentmass 47.0491\n>ionization [M+H]+\n>collision 20 eV\n31.0184 1\n')
            mgf = root/'atlas.mgf'
            mgf.write_text('BEGIN IONS\nSMILES=CCO\nADDUCT=[M+H]+\nEND IONS\n')
            args = SimpleNamespace(input=str(spectrum),output_dir=str(root/'out'),formula='C2H6O',
                model='iceberg',ms_pred_python='python',atlas_mgf=str(mgf),top_k=10,no_report=True,
                collision_unit='eV',instrument='Orbitrap',prepare_only=True)
            options = {'model':'iceberg','ms_pred_dir':'native','gen_checkpoint':None,'inten_checkpoint':None}
            def prepare_worker(_,action,**kwargs):
                self.assertEqual(action,'atlas-info','Preparation performed experimental ranking')
                return {'library_structures':2,'missing_energies_ev':[],'smiles':['CCO','COC']}
            with patch.object(cli,'_model_options',return_value=options), \
                    patch.object(cli,'worker',side_effect=prepare_worker):
                self.assertEqual(cli.run(args),0)
            prepared = root/'out/prepared.json'
            saved = json.loads(prepared.read_text())
            self.assertEqual(saved['requests'],[])
            self.assertEqual(saved['atlas_requests'],[{'formula':'C2H6O','mgf':str(mgf)}])
            self.assertEqual(saved['result']['status'],'prepared')
            with patch.object(cli,'worker',return_value={'candidates':[],'scored_structures':2}) as rank, \
                    patch('msms_structure_elucidation.visualize.write_structure_cache'):
                result = preparation.score(prepared,'python')
            self.assertEqual(rank.call_args.args,('python','rank'))
            self.assertEqual(rank.call_args.kwargs['mgf'],mgf)
            self.assertEqual(rank.call_args.kwargs['experimental_unit'],'eV')
            self.assertEqual(result['formula_results'][0]['scored_structures'],2)
            self.assertEqual(result['scored_structures'],2)
            self.assertTrue(result['prediction_complete'])

    def test_ms_preflight_and_report_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / 'query.ms'
            spec.write_text('>compound unknown\n>parentmass 101.0\n>ionization [M+H]+\n\n>collision 20 eV\n50.0 12\n75.0 4\n')
            mgf = root / 'library.mgf'
            mgf.write_text('BEGIN IONS\nSMILES=C\nCOLLISION_ENERGY=20\n50.0 12\nEND IONS\n')
            parsed = inspect_ms(spec, 'eV')
            self.assertEqual((parsed['peaks'], list(parsed['spectra'])), (2, ['20.0']))
            candidate = {'smiles': 'C', 'formula': 'CH4', 'source': 'public ICEBERG 2.1 PubChem atlas',
                'entropy_similarity': 0.65, 'explained_intensity': 0.75,
                'matched_peaks': [{'ce': '20.0', 'mz': 50.0, 'predicted_mz': 50.0}],
                'energy_alignment': [{'experimental_key': '20.0', 'atlas_key': '20',
                    'input_value': 20.0, 'input_unit': 'eV', 'experimental_ev': 20.0,
                    'atlas_ev': 20.0, 'delta_ev': 0.0}],
                'predicted_spectra': {'20': [[50.0, 12.0]]}}
            args = SimpleNamespace(input=str(spec), output_dir=str(root / 'output'), formula='CH4',
                ms_pred_python='python', atlas_mgf=str(mgf), atlas_url='https://example.test', model='iceberg',
                top_k=10, no_report=False, collision_unit='eV')
            def fake_worker(_, action, **kw):
                if action == 'atlas-info':
                    return {'library_structures': 1, 'missing_energies_ev': [], 'smiles': ['C']}
                return {'library_structures': 1, 'scored_structures': 1, 'candidates': [candidate]}
            with patch.object(cli, 'worker', side_effect=fake_worker):
                self.assertEqual(cli.run(args), 0)
            data = json.loads((root / 'output/retrieval.json').read_text())
            self.assertEqual(data['review_evidence']['strongest_unexplained_peaks'][0]['mz'], 75.0)
            self.assertTrue(data['review_evidence']['weak_match_review_suggested'])
            report = (root / 'output/report.html').read_text()
            self.assertIn('Download SVG', report)
            self.assertIn('Download PNG', report)
            self.assertIn('50.0', report)

    def _run_args(self, root, **extra):
        spec = root / 'query.ms'
        spec.write_text('>compound unknown\n>parentmass 17.0386\n>ionization [M+H]+\n\n>collision 20 eV\n15.0 12\n')
        mgf = root / 'library.mgf'
        mgf.write_text('BEGIN IONS\nSMILES=C\nCOLLISION_ENERGY=30\n15.0 12\nEND IONS\n')
        args = dict(input=str(spec), output_dir=str(root / 'output'), formula=None, ms_pred_python='python',
                    atlas_mgf=str(mgf), atlas_url='https://example.test', top_k=10, no_report=True,
                    collision_unit='eV', ms1_ppm=None, ms2_ppm=None, formula_elements='CHNOPS',
                    no_pubchem=False, pubchem_fallback=True, model='iceberg')
        args.update(extra)
        return SimpleNamespace(**args)

    def test_pubchem_formula_fallback_when_msbuddy_finds_none(self):
        from msms_structure_elucidation import pubchem
        found = [{'formula': f, 'structures': n, 'ppm': 1.2, 'source': 'PubChem mass match (±10 ppm, CHNOPS)'}
                 for f, n in (('CH4', 3), ('C2H4', 1))]
        searched = []
        def fake(python, action, **kw):
            if action == 'formula':
                return []
            if action == 'atlas-info':
                searched.append(kw['formula'])
                return {'library_structures': 1, 'missing_energies_ev': [], 'smiles': ['C']}
            return {'library_structures': 1, 'scored_structures': 0, 'candidates': []}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (patch.object(cli, 'worker', side_effect=fake), patch.object(cli, 'download_mgf', return_value=root / 'x.mgf'),
                  patch.object(pubchem, 'formulas_by_mass', return_value=found) as search):
                self.assertEqual(cli.run(self._run_args(root, atlas_mgf=None)), 0)
            self.assertEqual(search.call_args.args[2], 10.0)  # unknown instrument: Q-TOF tolerance
            self.assertEqual(searched, ['CH4', 'C2H4'])
            data = json.loads((root / 'output/retrieval.json').read_text())
            self.assertTrue(data['formula_source'].startswith('PubChem mass match'))
            self.assertEqual(data['status'], 'no_candidates')

    def test_no_formula_does_not_silently_switch_to_mass_filtering(self):
        from msms_structure_elucidation import pubchem
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(cli,'worker',return_value=[]), patch.object(pubchem,'formulas_by_mass') as search:
                self.assertEqual(cli.run(self._run_args(root,pubchem_fallback=False)),0)
            search.assert_not_called()
            result=json.loads((root/'output/retrieval.json').read_text())
            self.assertEqual(result['status'],'needs_formula')
            self.assertEqual(result['next_step'],'choose-formula-or-mass-search')

    def test_formula_execution_error_is_not_an_empty_scientific_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(cli, 'worker', side_effect=RuntimeError('BUDDY runtime failed')):
                with self.assertRaisesRegex(RuntimeError, 'Formula inference failed'):
                    cli.run(self._run_args(root, pubchem_fallback=False))
            result = json.loads((root / 'output/retrieval.json').read_text())
            self.assertEqual(result['status'], 'error')
            self.assertIn('BUDDY runtime failed', result['formula_inference_error'])

    def test_mass_tolerance_follows_instrument(self):
        from msms_structure_elucidation.spectrum import mass_tolerance
        self.assertEqual(mass_tolerance('Bruker maXis impact Q-TOF (LCMS)')['ms1_ppm'], 10.0)
        self.assertEqual(mass_tolerance('QTOF')['ms2_ppm'], 20.0)
        self.assertEqual(mass_tolerance('Orbitrap')['ms1_ppm'], 5.0)
        self.assertEqual(mass_tolerance('IT-FT')['ms2_ppm'], 10.0)
        self.assertEqual(mass_tolerance(None), {'instrument': 'unknown', 'ms1_ppm': 10.0, 'ms2_ppm': 20.0})
        from msms_structure_elucidation import pubchem
        calls = []
        def fake(python, action, **kw):
            calls.append((action, kw.get('ms1_ppm'), kw.get('ms2_ppm')))
            return []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = self._run_args(root)
            spec = Path(args.input)
            spec.write_text(spec.read_text().replace('>ionization', '>instrumentation Orbitrap (LCMS)\n>ionization'))
            with (patch.object(cli, 'worker', side_effect=fake),
                  patch.object(pubchem, 'formulas_by_mass', return_value=[]) as search):
                cli.run(args)
            self.assertEqual(calls, [('formula', 5.0, 10.0)])
            self.assertEqual(search.call_args.args[2], 5.0)
            data = json.loads((root / 'output/retrieval.json').read_text())
            self.assertEqual(data['mass_tolerance'], {'instrument': 'Orbitrap', 'ms1_ppm': 5.0, 'ms2_ppm': 10.0,
                                                      'source': 'instrument default'})
            calls.clear()
            with (patch.object(cli, 'worker', side_effect=fake), patch.object(pubchem, 'formulas_by_mass', return_value=[])):
                cli.run(self._run_args(root, ms1_ppm=3.0))
            self.assertEqual(calls, [('formula', 3.0, 20.0)])

    def test_no_pubchem_formula_asks_for_review_and_frigid(self):
        from msms_structure_elucidation import pubchem
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (patch.object(cli, 'worker', return_value=[]), patch.object(pubchem, 'formulas_by_mass', return_value=[])):
                self.assertEqual(cli.run(self._run_args(root)), 0)
            data = json.loads((root / 'output/retrieval.json').read_text())
            self.assertEqual((data['status'], data['next_step']), ('needs_formula', 'review-frigid'))
            self.assertTrue(any('FRIGID' in w for w in data['warnings']))

    def test_formula_missing_from_atlas_points_to_pubchem_structures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(cli, 'download_mgf', side_effect=AtlasNoEntry('no public entry')):
                self.assertEqual(cli.run(self._run_args(root, formula='CH4', atlas_mgf=None)), 0)
            data = json.loads((root / 'output/retrieval.json').read_text())
            self.assertEqual((data['status'], data['next_step']), ('no_atlas_coverage', 'iceberg-pubchem'))
            self.assertTrue(any('--proposals pubchem' in w for w in data['warnings']))

    def test_review_reuses_atlas_entries_regardless_of_stereochemistry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgf = root / 'atlas.mgf'
            mgf.write_text('BEGIN IONS\nSMILES=CC(N)C(=O)O\nEND IONS\n')
            result = root / 'retrieval.json'
            result.write_text(json.dumps({'input': str(root / 'q.ms'), 'formula': 'C3H7NO2', 'collision_unit': 'eV',
                                          'atlas_mgf': str(mgf), 'candidates': [], 'warnings': [],
                                          'next_step': 'iceberg-pubchem'}))
            proposals = root / 'p.json'
            proposals.write_text(json.dumps(['C[C@H](N)C(=O)O', 'NCCC(=O)O']))
            atlas_hit = {'smiles': 'CC(N)C(=O)O', 'inchikey': 'QNAYBMKLOCPYGJ-UHFFFAOYSA-N', 'formula': 'C3H7NO2',
                         'source': 'public ICEBERG 2.1 PubChem atlas', 'entropy_similarity': 0.6, 'explained_intensity': 0.5}
            simulated = []
            def fake(python, action, **kw):
                if action == 'validate':
                    return [{'smiles': 'C[C@H](N)C(=O)O', 'formula': 'C3H7NO2', 'formula_match': True, 'connectivity': 'QNAYBMKLOCPYGJ'},
                            {'smiles': 'NCCC(=O)O', 'formula': 'C3H7NO2', 'formula_match': True, 'connectivity': 'UCMIRNVEIXFBKS'}]
                if action == 'rank':
                    return {'candidates': [atlas_hit]}
                simulated.append(json.loads(Path(kw['smiles_json']).read_text()))
                return []
            args = SimpleNamespace(result=str(result), smiles_json=str(proposals), proposals=None, max_structures=500,
                                   ms_pred_python='python', ms_pred_dir=str(root), model='iceberg', checkpoint=None,
                                   gen_checkpoint=None, inten_checkpoint=None)
            with patch.object(cli, 'worker', side_effect=fake), patch.object(cli, 'write_report'):
                cli.review(args)
            data = json.loads(result.read_text())
            self.assertEqual([c['smiles'] for c in data['candidates']], ['CC(N)C(=O)O'])
            self.assertEqual(simulated, [['NCCC(=O)O']])
            self.assertEqual(data['review']['atlas_reused'], 1)
            self.assertNotIn('next_step', data)

    def test_review_proposals_from_pubchem(self):
        from msms_structure_elucidation import pubchem
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = SimpleNamespace(smiles_json=None, proposals='pubchem', max_structures=2)
            with patch.object(pubchem, 'structures_for_formula', return_value=['CCO', 'COC']) as fetch:
                path = cli.proposal_file(args, {}, root / 'retrieval.json', 'C2H6O')
            fetch.assert_called_once_with('C2H6O', 2)
            self.assertEqual(json.loads(path.read_text()), ['CCO', 'COC'])

    def test_pubchem_mass_search_keeps_neutral_single_component_chnops(self):
        from msms_structure_elucidation import pubchem
        props = [
            {'MolecularFormula': 'C2H6O', 'MonoisotopicMass': '46.0419', 'Charge': 0, 'SMILES': 'CCO'},
            {'MolecularFormula': 'C2H6O', 'MonoisotopicMass': '46.0419', 'Charge': 0, 'SMILES': 'COC'},
            {'MolecularFormula': 'CH2O2', 'MonoisotopicMass': '46.0055', 'Charge': 0, 'SMILES': 'OC=O'},
            {'MolecularFormula': 'C2H6O', 'MonoisotopicMass': '46.0419', 'Charge': 0, 'SMILES': 'CCO.O'},
            {'MolecularFormula': 'C2H5Si', 'MonoisotopicMass': '46.0419', 'Charge': 0, 'SMILES': 'C[SiH2]C'},
            {'MolecularFormula': 'C2H7O+', 'MonoisotopicMass': '46.0419', 'Charge': 1, 'SMILES': 'CC[OH2+]'},
            {'MolecularFormula': 'C2H5O', 'MonoisotopicMass': '46.0419', 'Charge': 0, 'SMILES': 'C[CH2]O'},
            {'MolecularFormula': 'CH4O', 'MonoisotopicMass': '46.0419', 'Charge': 0, 'SMILES': '[2H]C([2H])([2H])O'}]
        def fake(path, data=None):
            return {'IdentifierList': {'CID': [1, 2, 3, 4, 5, 6, 7, 8]}} if 'monoisotopic_mass' in path else {'PropertyTable': {'Properties': props}}
        with patch.object(pubchem, '_get', side_effect=fake):
            found = pubchem.formulas_by_mass(47.0492, '[M+H]+', ppm=10)
        self.assertEqual([(f['formula'], f['structures']) for f in found], [('C2H6O', 2), ('CH2O2', 1)])
        self.assertLess(abs(found[0]['ppm']), 10)

    def test_reject_html_atlas_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            class FakeResponse:
                def __enter__(self): return self
                def __exit__(self, *args): pass
                def read(self, size): return b'<html>formula absent</html>'
            with patch('msms_structure_elucidation.atlas.urlopen', return_value=FakeResponse()):
                with self.assertRaisesRegex(RuntimeError, 'non-MGF'):
                    download_mgf('C2H6O', '[M+H]+', Path(tmp) / 'atlas.mgf')
            self.assertFalse((Path(tmp) / 'atlas.mgf').exists())

    def test_glacier_atlas_ranks_compatible_spectra_without_local_prediction(self):
        from msms_structure_elucidation import preparation
        mgf = b'BEGIN IONS\nDESCRIPTION=GLACIER prediction\nADDUCT=[M+H]+\nEND IONS\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            args = self._run_args(root, model='glacier', formula='CH4', atlas_only=True, atlas_mgf=None,
                                  prepare_only=True)
            cached_iceberg = root / 'output' / 'atlas' / 'CH4_[M+H]+.mgf'
            cached_iceberg.parent.mkdir(parents=True)
            cached_iceberg.write_bytes(b'BEGIN IONS\nDESCRIPTION=ICEBERG prediction\nEND IONS\n')
            with patch('msms_structure_elucidation.atlas.urlopen', return_value=io.BytesIO(mgf)) as fetch, \
                    patch.object(cli, 'worker', return_value={'library_structures': 2, 'missing_energies_ev': [20]}):
                cli.run(args)
            self.assertIn('model=glacier', fetch.call_args.args[0])
            prepared = root / 'output' / 'prepared.json'
            saved = json.loads(prepared.read_text())
            self.assertEqual(saved['requests'], [])
            self.assertEqual(Path(saved['atlas_requests'][0]['mgf']).read_bytes(), mgf)
            self.assertNotEqual(cached_iceberg.read_bytes(), mgf)
            candidate = {'smiles': 'C', 'formula': 'CH4', 'entropy_similarity': 0.7, 'explained_intensity': 0.7,
                         'matched_peaks': [], 'energy_alignment': [{'atlas_key': '20'}],
                         'predicted_spectra': {'20': [[15.0, 1.0]]}}
            with patch.object(cli, 'worker', return_value={'candidates': [candidate], 'scored_structures': 1}) as rank, \
                    patch('msms_structure_elucidation.visualize.write_structure_cache'):
                result = preparation.score(prepared, 'python')
            self.assertEqual(rank.call_args.args, ('python', 'rank'))
            self.assertIn('GLACIER', result['candidates'][0]['source'])
            self.assertEqual(result['formula_results'][0]['missing_energies_ev'], [20])
            self.assertEqual(result['scored_structures'], 1)

    def test_glacier_download_rejects_an_iceberg_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'atlas.mgf'
            response = io.BytesIO(b'BEGIN IONS\nDESCRIPTION=ICEBERG prediction\nEND IONS\n')
            with patch('msms_structure_elucidation.atlas.urlopen', return_value=response):
                with self.assertRaisesRegex(RuntimeError, 'Unexpected MGF model marker for GLACIER'):
                    download_mgf('C2H6O', '[M+H]+', target, model='glacier')
            self.assertFalse(target.exists())

    def test_glacier_formula_search_prefers_atlas_and_falls_back_at_missing_energy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = self._run_args(root, model=None, formula='CH4', atlas_mgf=None)
            mgf = root / 'glacier.mgf'
            mgf.write_text('BEGIN IONS\nDESCRIPTION=GLACIER prediction\nADDUCT=[M+H]+\nEND IONS\n')
            for missing in ([], [20]):
                with self.subTest(missing=missing):
                    coverage = {'library_structures': 1, 'missing_energies_ev': missing, 'smiles': ['C']}
                    candidate = {'smiles': 'C', 'formula': 'CH4', 'entropy_similarity': 0.9, 'explained_intensity': 0.8,
                                 'matched_peaks': [], 'energy_alignment': [{'atlas_key': '20'}],
                                 'predicted_spectra': {'20': [[15.0, 1.0]]}}
                    ranked = {'candidates': [candidate], 'scored_structures': 1}
                    with patch.object(cli, 'download_mgf', return_value=mgf) as download, \
                            patch.object(cli, 'worker', side_effect=[coverage, ranked] if not missing else [coverage]), \
                            patch.object(cli, '_simulate_shards', return_value=([candidate], 1)) as simulate:
                        cli.run(args)
                    self.assertEqual(download.call_args.kwargs['model'], 'glacier')
                    row = json.loads((root / 'output/retrieval.json').read_text())['formula_results'][0]
                    if missing:
                        self.assertEqual(simulate.call_args.args[6]['model'], 'glacier')
                        self.assertEqual(row['prediction_source'], 'local GLACIER')
                    else:
                        simulate.assert_not_called()
                        self.assertEqual(row['prediction_source'], 'public GLACIER PubChem atlas (beta)')

    def test_reject_invalid_peak(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bad.ms'
            path.write_text('>parentmass 100\n>collision 20 eV\n50 nan\n')
            with self.assertRaisesRegex(ValueError, 'invalid peak'):
                inspect_ms(path, 'eV')

    def test_packaged_default_config_matches_checkout(self):
        from msms_structure_elucidation.config import settings
        import msms_structure_elucidation.config as config_module
        checkout = settings(str(config_module.REPO_CONFIG))
        bundled = settings(str(Path(config_module.__file__).with_name('default.yaml')))
        for loaded in (checkout, bundled):
            loaded.pop('_config_path'); loaded.pop('_config_digest')
        self.assertEqual(checkout, bundled)

    def test_user_confirmed_nce_overrides_incorrect_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'query.ms'
            path.write_text('>parentmass 260.1715\n>collision 20 eV\n50 10\n')
            data = inspect_ms(path, 'NCE')
            self.assertEqual(data['header_units'], ['eV'])
            self.assertAlmostEqual(data['energy_mapping'][0]['collision_energy_ev'], 10.40686)
            self.assertIn('10.40686', data['spectra'])

    def test_all_nce_energies_align_to_atlas(self):
        from msms_structure_elucidation.worker import align_energies
        precursor = 260.1715
        experimental = {str(nce*precursor/500): None for nce in (10, 20, 30, 40, 50)}
        source = {str(nce*precursor/500): float(nce) for nce in (10, 20, 30, 40, 50)}
        predicted = {str(ev): None for ev in (3, 5, 8, 10, 13, 16, 18, 21, 23, 26)}
        pairs = align_energies(experimental, predicted, source, 'NCE')
        self.assertEqual([p['atlas_ev'] for p in pairs], [5, 10, 16, 21, 26])
        self.assertEqual(len(pairs), 5)
        self.assertEqual(align_energies({'20.1': None}, {'22': None}, {'20.1': 20.1}, 'eV'), [])

    def test_model_uses_integer_ev_for_both_simulators(self):
        from msms_structure_elucidation import worker
        precursor = 260.1715
        converted = {str(round(nce*precursor/500, 8)): None
                     for nce in (10, 20, 30, 40, 50)}
        source = {key: float(nce) for key, nce in zip(converted, (10, 20, 30, 40, 50))}
        self.assertEqual(worker.model_collision_energies_ev(converted), [5, 10, 16, 21, 26])
        self.assertEqual(worker.model_collision_energies_ev({'20.2': None, '20.4': None,
                                                             '21.6': None}), [20, 22])
        duplicate_pairs = worker.align_energies({'20.2': None, '20.4': None},
            {'20': None}, {'20.2': 20.2, '20.4': 20.4}, 'eV')
        self.assertEqual(len(duplicate_pairs), 2)
        captured = []
        modules = {}
        for name in ('ms_pred', 'ms_pred.common', 'ms_pred.glacier', 'ms_pred.iceberg'):
            module = types.ModuleType(name)
            module.__path__ = []
            modules[name] = module
        class EmptyPredDB:
            def __init__(self, *_): pass
            def get_all_specs(self): return []
            def close(self): pass
        modules['ms_pred.common'].PredSpecDB = EmptyPredDB
        for model in ('glacier', 'iceberg'):
            module = types.ModuleType(f'ms_pred.{model}.{model}_elucidation')
            def predict(**kwargs):
                captured.append(kwargs)
                model_name = 'glacier' if 'ckpt' in kwargs else 'iceberg'
                (Path(tmp) / f'{model_name}_run_successful').touch()
                (Path(tmp) / 'preds.hdf5').touch()
                return (tmp, None)
            setattr(module, f'{model}_prediction', predict)
            modules[module.__name__] = module
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / 'weights.ckpt'
            checkpoint.touch()
            def native_glacier(smiles, energies, nce, adduct, instrument, checkpoint, devices, *runtime):
                captured.append({'collision_energies':energies,'nce':nce,'instrument':instrument,'cuda_devices':devices})
                return Path(tmp)
            with patch.dict(sys.modules, modules), patch('msms_structure_elucidation.glacier.run', side_effect=native_glacier), patch.object(worker, '_check_glacier_features'), patch.object(worker, '_require_cuda'), patch.object(worker, '_experimental_spectra',
                    return_value=({'parentmass': str(precursor), 'ionization': '[M+H]+'},
                                  converted, source)):
                for model in ('glacier', 'iceberg'):
                    self.assertEqual(worker.simulate('unused.ms', [], 'CH4', model,
                        str(checkpoint), str(checkpoint), str(checkpoint), tmp, 'NCE',
                        instrument='QTOF', cuda_devices='0'), [])
        self.assertEqual(len(captured), 2)
        for call in captured:
            self.assertEqual(call['collision_energies'], [5, 10, 16, 21, 26])
            self.assertIs(call['nce'], False)
            self.assertEqual(call['instrument'], 'QTOF')
            self.assertEqual(call['cuda_devices'], '0')
            self.assertTrue(all(type(value) is int for value in call['collision_energies']))

    def test_viewer_stops_cleanly_on_interrupt(self):
        args = SimpleNamespace(result='results/query/retrieval.json', atlas_mgf=None,
                               ms_pred_python='/path/to/model/python', port=0)
        with (patch.object(cli, 'model_python', return_value='/path/to/model/python'),
              patch.object(cli.subprocess, 'run', side_effect=KeyboardInterrupt)):
            self.assertEqual(cli.visualize(args), 0)

    def test_three_formula_hypotheses_are_all_scored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / 'query.ms'
            spec.write_text('>parentmass 100\n>ionization [M+H]+\n>collision 20 eV\n50 10\n')
            mgf = root / 'atlas.mgf'; mgf.write_text('BEGIN IONS\nEND IONS\n')
            ranked = []
            def fake_worker(_, action, **kw):
                if action == 'formula':
                    return [{'formula': f'F{i}'} for i in range(3)]
                if action == 'atlas-info':
                    return {'library_structures': 1, 'missing_energies_ev': [], 'smiles': ['C']}
                if action == 'rank':
                    ranked.append(kw['formula'])
                    i = int(kw['formula'][1])
                    return {'library_structures': 1, 'scored_structures': 1,
                        'missing_energies_ev': [], 'candidates': [{'smiles': f'C{i}',
                        'formula': kw['formula'], 'source': 'public ICEBERG 2.1 PubChem atlas',
                        'entropy_similarity': [0.1, 0.63, 0.2][i], 'explained_intensity': 0.5,
                        'matched_peaks': [], 'energy_alignment': [], 'predicted_spectra': {}}]}
                raise AssertionError(action)
            args = SimpleNamespace(input=str(spec), collision_unit='eV', output_dir=str(root / 'out'),
                formula=None, formulas_file=None, ms_pred_python='python', atlas_mgf=None,
                atlas_url=None, top_k=10, no_report=True, model='iceberg')
            with patch.object(cli, 'worker', side_effect=fake_worker), patch.object(cli, 'download_mgf', return_value=mgf):
                self.assertEqual(cli.run(args), 0)
            result = json.loads((root / 'out/retrieval.json').read_text())
            self.assertEqual(ranked, ['F0', 'F1', 'F2'])
            self.assertEqual(result['formula'], 'F1')
            self.assertEqual(len(result['formula_results']), 3)

    def test_adduct_missing_from_atlas_predicts_every_structure_with_that_adduct(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / 'query.ms'
            spec.write_text('>parentmass 527.3156\n>ionization [M+Na]+\n>collision 30 eV\n50 10\n')
            mgf = root / 'atlas.mgf'; mgf.write_text('BEGIN IONS\nADDUCT=[M+H]+\nEND IONS\n')
            def fake_worker(_, action, **kw):
                if action == 'formula':
                    return [{'formula': 'C26H48O9'}]
                if action == 'atlas-info':
                    return {'library_structures': 2, 'missing_energies_ev': [], 'smiles': ['C', 'CC']}
                raise AssertionError(f'{action} must not rank [M+H]+ atlas spectra against [M+Na]+')
            simulated = [{'smiles': 'C', 'formula': 'C26H48O9', 'source': 'ICEBERG', 'entropy_similarity': 0.7,
                          'explained_intensity': 0.7, 'matched_peaks': [], 'energy_alignment': [], 'predicted_spectra': {}}]
            args = SimpleNamespace(input=str(spec), collision_unit='eV', output_dir=str(root / 'out'),
                formula=None, formulas_file=None, ms_pred_python='python', atlas_mgf=None,
                atlas_url=None, top_k=10, no_report=True, model='iceberg')
            with patch.object(cli, 'worker', side_effect=fake_worker), patch.object(cli, 'download_mgf', return_value=mgf), \
                    patch.object(cli, '_simulate_shards', return_value=(simulated, 2)) as shards:
                self.assertEqual(cli.run(args), 0)
            self.assertEqual(shards.call_args.args[10], ['C', 'CC'])
            self.assertFalse(shards.call_args.args[11])  # Run inference, not preparation only.
            record = json.loads((root / 'out/retrieval.json').read_text())['formula_results'][0]
            self.assertEqual((record['reason'], record['atlas_adduct'], record['status']),
                             ('atlas_lacks_adduct', '[M+H]+', 'ranked'))

    def test_model_asset_block_is_fatal_and_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / 'query.ms'; spec.write_text('>parentmass 100\n>ionization [M+H]+\n>collision 20 eV\n50 10\n')
            mgf = root / 'atlas.mgf'; mgf.write_text('BEGIN IONS\nEND IONS\n')
            args = SimpleNamespace(input=str(spec), collision_unit='eV', output_dir=str(root / 'out'),
                formula='C2H4', formulas_file=None, ms_pred_python='python', atlas_mgf=str(mgf),
                atlas_url=None, top_k=10, no_report=True, model='iceberg')
            with patch.object(cli, 'worker', return_value={'library_structures': 1,
                    'missing_energies_ev': [20], 'smiles': ['C']}):
                with self.assertRaisesRegex(RuntimeError, 'ms-pred checkout'):
                    cli.run(args)
            result = json.loads((root / 'out/retrieval.json').read_text())
            self.assertEqual(result['formula_results'][0]['status'], 'blocked_model_assets')
            self.assertEqual(result['status'], 'blocked_model_assets')

    def test_absent_atlas_is_valid_empty_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / 'query.ms'; spec.write_text('>parentmass 100\n>ionization [M+H]+\n>collision 20 eV\n50 10\n')
            args = SimpleNamespace(input=str(spec), collision_unit='eV', output_dir=str(root / 'out'),
                formula='C2H4', formulas_file=None, ms_pred_python='python', atlas_mgf=None,
                atlas_url=None, top_k=10, no_report=True, model='iceberg')
            with patch.object(cli, 'download_mgf', side_effect=AtlasNoEntry('no public entry')):
                self.assertEqual(cli.run(args), 0)
            result = json.loads((root / 'out/retrieval.json').read_text())
            self.assertEqual(result['status'], 'no_atlas_coverage')

    def test_mgf_uses_ms2_scan_not_ms1_apex(self):
        from msms_structure_elucidation.mgf import convert_mgf
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgf = root / 'features.mgf'
            mgf.write_text('BEGIN IONS\nFEATURE_ID=1\nMSLEVEL=1\nSCANS=919\nPEPMASS=100\n50 1\nEND IONS\n'
                'BEGIN IONS\nFEATURE_ID=1\nMSLEVEL=2\nSCANS=919\nMERGED_SCANS=1280\nPEPMASS=100\n50 10\nEND IONS\n')
            raw = root / 'raw.mzXML'
            raw.write_text('<mzXML><msRun><scan num="919" msLevel="1"/><scan num="1280" msLevel="2" collisionEnergy="35"/></msRun></mzXML>')
            rows = convert_mgf(mgf, root / 'converted', 'eV', raw_mzxml=raw)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['collision_energy'], 35)
            self.assertEqual(rows[0]['source_scan'], '919')
            self.assertEqual(rows[0]['ms2_scans'], '1280')
            self.assertIn('>collision 35.0 eV', Path(rows[0]['ms_path']).read_text())

    def test_batch_ends_with_one_review_page_for_all_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in ('a', 'b'):
                (out / name).mkdir(); (out / name / 'retrieval.json').write_text('{}')
            summary = [{'feature_id': 'a', 'status': 'ranked', 'output_dir': str(out / 'a')},
                       {'feature_id': 'b', 'status': 'ranked', 'output_dir': str(out / 'b')},
                       {'feature_id': 'c', 'status': 'error', 'output_dir': ''}]
            args = SimpleNamespace(ms_pred_python='python', no_review_page=False)
            def fake_visualize(view):
                Path(view.export).write_text('<html>')
                return 0
            with patch.object(cli, 'visualize', side_effect=fake_visualize) as called:
                info = cli._batch_review_page(args, summary, out)
            view = called.call_args.args[0]
            self.assertEqual(view.result, [str(out / 'a/retrieval.json'), str(out / 'b/retrieval.json')])
            self.assertEqual(info['review_page'], str(out / 'review_report.html'))
            self.assertIn('visualize --result', info['review_viewer_command'])
            with patch.object(cli, 'visualize', return_value=2), patch('builtins.print'):
                (out / 'review_report.html').unlink()
                self.assertIn('review_page_error', cli._batch_review_page(args, summary, out))
            with patch.object(cli, 'visualize') as skipped:
                info = cli._batch_review_page(SimpleNamespace(ms_pred_python=None, no_review_page=True), summary, out)
            skipped.assert_not_called()
            self.assertNotIn('review_page', info)

    def test_gnps_mgf_energy_from_precursor_matched_ms2_scans_in_source_file(self):
        from msms_structure_elucidation.mgf import convert_mgf, _seconds
        self.assertEqual((_seconds('PT298.725S'), _seconds('PT4.5M'), _seconds('PT1M3S'), _seconds('')), (298.725, 270.0, 63.0, None))
        def scan(num, level, rt, precursor=None, ce=None):
            if level == '1':
                return f'<scan num="{num}" msLevel="1" retentionTime="PT{rt}S"/>'
            return (f'<scan num="{num}" msLevel="2" retentionTime="PT{rt}S" collisionEnergy="{ce}">'
                    f'<precursorMz precursorIntensity="10">{precursor}</precursorMz></scan>')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / 'raw'; raw.mkdir()
            (raw / 'a.mzXML').write_text('<mzXML><msRun>' + scan(10, '1', 100) + scan(11, '2', 101, 300.1001, 28)
                + scan(12, '2', 104, 300.1003, 28) + scan(13, '2', 102, 450.2, 33) + '</msRun></mzXML>')
            (raw / 'b.mzXML').write_text('<mzXML><msRun>' + scan(11, '2', 99, 300.1002, 40)
                + scan(20, '2', 200, 500.0, 35) + scan(40, '2', 230, 500.0, 30) + '</msRun></mzXML>')
            (raw / 'notes.txt').write_text('ignored')
            entry = 'BEGIN IONS\nFEATURE_ID={}\nSOURCE_FILE={}\nSOURCE_SCAN=10\nPEPMASS={}\nRTINSECONDS={}\nMSLEVEL=2\n50 10\nEND IONS\n'
            mgf = root / 'features.mgf'
            mgf.write_text(entry.format(1, 'a.mzXML', 300.1, 110) + entry.format(2, 'b.mzXML', 500.0, 205)
                           + entry.format(3, 'missing.mzXML', 300.1, 110))
            rows = {r['feature_id']: r for r in convert_mgf(mgf, root / 'converted', 'eV', raw_mzxml=[raw])}
            # MS1 apex scan 10 is ignored; scans 11 and 12 of a.mzXML match precursor and RT, not b.mzXML's scan 11
            self.assertEqual((rows['1']['collision_energy'], rows['1']['energy_source'], rows['1']['ms2_scans']),
                             (28.0, 'mzXML:MS2_precursor_match', '11,12'))
            self.assertEqual(rows['1']['status'], 'ready')
            self.assertEqual((rows['2']['status'], rows['2']['energy_source']), ('needs_energy', 'ambiguous_MS2_scans'))
            self.assertEqual(rows['3']['status'], 'needs_energy')
            narrow = {r['feature_id']: r for r in convert_mgf(mgf, root / 'narrow', 'eV', raw_mzxml=[raw], rt_window=10)}
            self.assertEqual(narrow['2']['collision_energy'], 35.0)

    def test_mgf_missing_energy_is_manifest_status(self):
        from msms_structure_elucidation.mgf import convert_mgf
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgf = root / 'features.mgf'
            mgf.write_text('BEGIN IONS\nFEATURE_ID=188\nMSLEVEL=2\nSOURCE_SCAN=919\nPEPMASS=300\n50 10\nEND IONS\n')
            rows = convert_mgf(mgf, root / 'converted', 'eV')
            self.assertEqual(rows[0]['status'], 'needs_energy')
            self.assertFalse(list((root / 'converted').glob('*.ms')))

    def test_review_model_failure_leaves_result_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result_path = root / 'retrieval.json'
            original = {'input': str(root / 'query.ms'), 'formula': 'CH4', 'collision_unit': 'eV',
                'candidates': [], 'spectra': {'20.0': [[10, 1]]}}
            result_path.write_text(json.dumps(original))
            proposals = root / 'proposals.json'; proposals.write_text('["C"]')
            checkout = root / 'ms-pred'; (checkout / 'src/ms_pred').mkdir(parents=True)
            def fake_worker(_, action, **kw):
                if action == 'validate':
                    return [{'smiles': 'C', 'formula_match': True}]
                raise RuntimeError('model subprocess crashed: incompatible features')
            args = SimpleNamespace(result=str(result_path), smiles_json=str(proposals),
                ms_pred_python='python', ms_pred_dir=str(checkout), model='glacier',
                checkpoint=None, gen_checkpoint=None, inten_checkpoint=None,
                instrument=None, cuda_devices=None, model_batch_size=None, model_cpu_workers=None,
                model_gpu_workers=None, formula=None, config=None)
            with patch.object(cli, 'worker', side_effect=fake_worker):
                with self.assertRaisesRegex(RuntimeError, 'incompatible features'):
                    cli.review(args)
            self.assertEqual(json.loads(result_path.read_text()), original)

    def test_energy_gap_simulates_every_structure_in_resumable_shards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / 'query.ms'; spec.write_text('>parentmass 700\n>collision 20 eV\n50 1\n')
            mgf = root / 'atlas.mgf'; mgf.write_text('BEGIN IONS\nEND IONS\n')
            checkout = root / 'ms-pred'; (checkout / 'src/ms_pred').mkdir(parents=True)
            gen = root / 'gen.ckpt'; gen.touch()
            inten = root / 'inten.ckpt'; inten.touch()
            options = {'model': 'iceberg', 'ms_pred_dir': str(checkout), 'checkpoint': None,
                'gen_checkpoint': str(gen), 'inten_checkpoint': str(inten),
                'cuda_devices': None, 'batch_size': 1}
            calls = []
            def fake_worker(_, action, **kwargs):
                if action == 'atlas-smiles':
                    return ['C', 'CC', 'CCC']
                self.assertEqual(action, 'simulate')
                chunk = json.loads(Path(kwargs['smiles_json']).read_text())
                calls.extend(chunk)
                self.assertEqual(kwargs['instrument'], 'QTOF')
                self.assertEqual((kwargs['top_k'], kwargs['limit_images']), (2, True))
                return [{'smiles': s, 'formula': 'C3H8', 'entropy_similarity': 0.1 * len(s),
                    'explained_intensity': 0.5, 'matched_peaks': []} for s in chunk]
            with patch.object(cli, 'worker', side_effect=fake_worker):
                first, count = cli._simulate_shards('python', spec, mgf, 'C3H8', 'eV', root,
                    options, 'QTOF', 2, 2)
                retuned = {**options, 'cuda_devices': '1', 'batch_size': 128, 'num_cpu_workers': 16, 'num_gpu_workers': 2}
                second, count2 = cli._simulate_shards('python', spec, mgf, 'C3H8', 'eV', root,
                    retuned, 'QTOF', 2, 2)
            self.assertEqual(calls, ['C', 'CC', 'CCC'])
            self.assertEqual((count, count2), (3, 3))
            self.assertEqual([x['smiles'] for x in first], [x['smiles'] for x in second])
            self.assertEqual(len(list((root / 'model_shards/C3H8').glob('*.json'))), 4)

    def test_yaml_device_lists_and_switch_arguments(self):
        args = SimpleNamespace(cuda_devices=None, model_cpu_workers=None, model_gpu_workers=None)
        with patch.dict('os.environ', {}, clear=True):
            options = cli._model_options(args, {'models': {'simulator': {'cuda_devices': [1], 'batch_size': 128}}})
        self.assertEqual((options['cuda_devices'], options['batch_size']), ('1', 128))
        self.assertEqual(cli._devices([0, 1]), '0,1')
        run = SimpleNamespace(returncode=0, stdout='RESULT_JSON=[]', stderr='')
        with patch.object(cli.subprocess, 'run', return_value=run) as called:
            cli.worker('python', 'simulate', limit_images=True, top_k=5, cuda_devices=None, skip=False)
        self.assertEqual(called.call_args.args[0][-3:], ['--limit-images', '--top-k', '5'])

    def test_shard_image_floor_covers_every_merged_leader(self):
        import random
        from msms_structure_elucidation.worker import image_floor, sort_candidates
        # Scores packed within a few tie bands, where a shard's own top_k can miss a merged leader.
        rng = random.Random(1)
        for _ in range(3000):
            shards = [[{'smiles': f'{s}-{i}', 'formula': 'X', 'entropy_similarity': round(rng.uniform(0.5, 0.58), 3),
                        'explained_intensity': rng.random(), 'matched_peaks': []} for i in range(rng.randint(1, 6))]
                      for s in range(rng.randint(2, 4))]
            top_k = rng.randint(1, 3)
            drawn = set()
            for shard in shards:
                floor = image_floor([c['entropy_similarity'] for c in shard], top_k)
                drawn.update(c['smiles'] for c in shard if c['entropy_similarity'] >= floor)
            leaders = []
            for shard in shards:
                leaders = sort_candidates(leaders + [dict(c) for c in shard])[:top_k]
            self.assertTrue({c['smiles'] for c in leaders} <= drawn)

    def test_fragment_ids_are_peak_aligned_and_preserve_large_values(self):
        from msms_structure_elucidation.worker import _serial_fragment_ids
        spec = SimpleNamespace(masses=[31.0, 45.0], intens=[0.5, 1.0])
        record = {'10': ([[31.0, 0.5], [45.0, 1.0]],
                         ['9007199254740993', '3'])}
        self.assertEqual(_serial_fragment_ids({'10': spec}, record)['10'][0],
                         '9007199254740993')
        wrong = {'10': ([[31.0, 0.5], [46.0, 1.0]], ['1', '3'])}
        self.assertEqual(_serial_fragment_ids({'10': spec}, wrong), {})


if __name__ == '__main__':
    unittest.main()
